import hmac
import math
import re
import secrets
import threading
import time
import logging
import requests
import cloudinary
import cloudinary.uploader
from datetime import date, datetime, timedelta, time as dtime
from functools import wraps
from urllib.parse import quote

from flask import Flask, render_template, request, flash, redirect, url_for, session, jsonify, abort
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text

from config import Config

app = Flask(__name__)
app.config.from_object(Config)
if not app.config["SECRET_KEY"]:
    raise RuntimeError("SECRET_KEY must be set when PRODUCTION=1")
db = SQLAlchemy(app)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8 MB per upload

if app.config.get("CLOUDINARY_URL"):
    cloudinary.config(cloudinary_url=app.config["CLOUDINARY_URL"], secure=True)

logger = logging.getLogger(__name__)

# ================= BUSINESS CONFIG =================
ROOM_CAPACITY = 8        # 1 room = max 8 persons
HOLD_HOURS = 24          # a Pending booking blocks rooms only this long, unless the owner confirms it
MAX_NIGHTS = 30
PHONE_RE = re.compile(r"^\+?\d{10,13}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
BOOK_LOCK = threading.Lock()


def fmt12(hhmm):
    return datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p").lstrip("0")


app.jinja_env.filters["fmt12"] = fmt12


def now_ist():
    return datetime.utcnow() + timedelta(hours=5, minutes=30)


def _pretty(p):
    return f"+{p[:2]} {p[2:7]} {p[7:]}"


CONTACTS = [{"name": c["name"], "wa": c["phone"], "tel": "+" + c["phone"], "phone": _pretty(c["phone"])}
            for c in app.config["CONTACTS"]]

MEAL_PLAN = [
    {"time": "08:00 AM", "meal": "Morning Tea + Nashta", "icon": "☕"},
    {"time": "01:00 PM", "meal": "Lunch (Thali)", "icon": "🍛"},
    {"time": "05:00 PM", "meal": "Evening Tea + Snacks", "icon": "🫖"},
    {"time": "08:30 PM", "meal": "Dinner", "icon": "🍲"},
    {"time": "07:30 AM", "meal": "Check-out Morning Nashta", "icon": "🥞"},
]

VILLA_INFO = {
    "name": "Spring Field Villa",
    "tagline": "Escape the City... Feel the Vacation Vibes!",
    "address": "Gut No. 214, Plot No. 854, Chondhi, Alibaug, Maharashtra 402208",
    "hero_image": "https://images.unsplash.com/photo-1566073771259-6a8506099945?w=1600&q=85",
    "banner_image": "",
    "highlights_heading": "Villa Highlights",
    "room_capacity": ROOM_CAPACITY,
    "meal_plan": MEAL_PLAN,
    "highlights": ["Spacious & Beautiful Villa", "Private Swimming Pool", "Lush Green Lawn",
                   "Relaxing Sit-out Area", "Perfect for Family & Friends", "Peaceful & Serene Location"],
    "nearby": [
        {"place": "Mandwa Jetty", "dist": "12 km", "time": "25-30 Min"},
        {"place": "Vegetable & Fish Market (Chondhi)", "dist": "0.5 km", "time": "2 Min"},
        {"place": "Alibaug City / Local Market", "dist": "9 km", "time": "20 Min"},
        {"place": "Alibaug Bus Stand", "dist": "9 km", "time": "20 Min"},
        {"place": "Kihim Beach", "dist": "2.2 km", "time": "5-7 Min"},
        {"place": "Baigarch Beach", "dist": "5.5 km", "time": "12-15 Min"},
    ],
    "route": {"distance": "100 - 115 km", "time": "2.5 - 3.5 Hours",
              "path": "Mumbai -> Atal Setu -> Chirle -> Pen -> Chondhi -> Villa"},
    "contacts": CONTACTS,
}


# ================= DATABASE MODELS =================
class Room(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    capacity = db.Column(db.Integer, default=ROOM_CAPACITY)
    is_active = db.Column(db.Boolean, default=True)


class Package(db.Model):
    """A bookable plan with its own timing and price. Editable from Admin > Packages."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False)
    overnight = db.Column(db.Boolean, default=True)   # True: check-in date -> check-out date. False: same-day visit.
    start_time = db.Column(db.String(5), nullable=False)
    end_time = db.Column(db.String(5), nullable=False)
    price = db.Column(db.Integer, nullable=False)     # rupees per person (per day / per stay-night)
    description = db.Column(db.String(200))
    is_active = db.Column(db.Boolean, default=True)

    @property
    def time_text(self):
        if self.overnight:
            return f"Check-in {fmt12(self.start_time)}, check-out {fmt12(self.end_time)}"
        return f"{fmt12(self.start_time)} to {fmt12(self.end_time)}, same day"


class Booking(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey('room.id'), nullable=True)  # old bookings only
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(100))
    check_in = db.Column(db.String(20), nullable=False)
    check_out = db.Column(db.String(20), nullable=False)
    guests = db.Column(db.Integer, nullable=False)
    nights = db.Column(db.Integer, nullable=False)
    total_price = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), default='Pending')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    package_id = db.Column(db.Integer, db.ForeignKey('package.id'), nullable=True)
    package = db.relationship("Package")
    start_at = db.Column(db.DateTime)
    end_at = db.Column(db.DateTime)
    rooms_needed = db.Column(db.Integer, default=1)
    token = db.Column(db.String(24))
    custom_price_per_person = db.Column(db.Integer, default=0)

    @property
    def duration_hours(self):
        if self.start_at and self.end_at:
            return round((self.end_at - self.start_at).total_seconds() / 3600, 2)
        return 0

    @property
    def expired(self):
        return (self.status == "Pending" and self.created_at is not None
                and self.created_at < datetime.utcnow() - timedelta(hours=HOLD_HOURS))

    @property
    def when(self):
        s, e = self.start_at, self.end_at
        if not s or not e:
            return f"{self.check_in} to {self.check_out}"
        if s.date() == e.date():
            return f"{s:%d %b %Y}, {s:%H:%M}-{e:%H:%M}"
        return f"{s:%d %b %H:%M} → {e:%d %b %Y %H:%M}"


class GalleryImage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    image_url = db.Column(db.String(1000), nullable=False)
    public_id = db.Column(db.String(255), nullable=False, unique=True)
    caption = db.Column(db.String(120), default="")
    category = db.Column(db.String(40), default="Villa")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ================= SETUP / MIGRATION =================
def migrate_and_seed():
    db.create_all()
    cols = {c["name"] for c in inspect(db.engine).get_columns("booking")}
    for col, typ in {"package_id": "INTEGER", "start_at": "TIMESTAMP", "end_at": "TIMESTAMP",
                     "rooms_needed": "INTEGER DEFAULT 1", "token": "VARCHAR(24)",
                     "custom_price_per_person": "INTEGER DEFAULT 0"}.items():
        if col not in cols:
            db.session.execute(text(f"ALTER TABLE booking ADD COLUMN {col} {typ}"))
    db.session.commit()
    if Room.query.count() == 0:
        for i in range(1, 7):
            db.session.add(Room(name=f"Room {i}", capacity=ROOM_CAPACITY, is_active=True))
    # One fixed public tariff only. All other durations are custom owner-priced requests.
    fixed = Package.query.filter_by(name="24 Hours Stay").first()
    if fixed is None:
        fixed = Package(name="24 Hours Stay", overnight=True, start_time="00:00", end_time="00:00",
                        price=3000, description="24 hours from selected check-in time. Breakfast and meals included.",
                        is_active=True)
        db.session.add(fixed)
    for old_package in Package.query.filter(Package.name.in_(["Day Visit", "Full Day Stay", "Overnight Stay"])).all():
        old_package.is_active = False
    fixed.price = 3000
    fixed.description = "24 hours from selected check-in time. Breakfast and meals included."
    fixed.is_active = True
    db.session.commit()
    # Old bookings (made before packages existed) become Overnight Stay 12:00 -> 11:00
    default_pkg = Package.query.filter_by(name="Overnight Stay").first()
    for b in Booking.query.filter(db.or_(Booking.start_at.is_(None), Booking.token.is_(None))).all():
        if not b.token:
            b.token = secrets.token_urlsafe(9)
        if not b.start_at:
            try:
                b.start_at = datetime.combine(date.fromisoformat(b.check_in), dtime(12, 0))
                b.end_at = datetime.combine(date.fromisoformat(b.check_out), dtime(11, 0))
                b.rooms_needed = max(1, math.ceil((b.guests or 1) / ROOM_CAPACITY))
                b.package_id = default_pkg.id if default_pkg else None
            except ValueError:
                pass
    db.session.commit()


# ================= AVAILABILITY (time-based, counts rooms) =================
def active_rooms():
    return Room.query.filter_by(is_active=True).count()


def active_packages():
    return Package.query.filter_by(is_active=True).order_by(Package.id).all()


def villa():
    v = dict(VILLA_INFO)
    v["total_rooms"] = active_rooms()
    return v


def hm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def window(pkg, ci, co):
    """(start, end) datetimes of a stay. Day packages use the same date for both."""
    return datetime.combine(ci, hm(pkg.start_time)), datetime.combine(co if pkg.overnight else ci, hm(pkg.end_time))


def blocking_bookings(s, e, exclude_id=None):
    cutoff = datetime.utcnow() - timedelta(hours=HOLD_HOURS)
    rows = Booking.query.filter(Booking.start_at < e, Booking.end_at > s, Booking.status != "Cancelled").all()
    return [b for b in rows if b.id != exclude_id and (b.status == "Confirmed" or (b.created_at and b.created_at > cutoff))]


def peak_used(s, e, exclude_id=None):
    """Most rooms in use at the same moment anywhere inside [s, e)."""
    bs = blocking_bookings(s, e, exclude_id)
    points = [s] + [b.start_at for b in bs if b.start_at > s]
    return max(sum(b.rooms_needed or 1 for b in bs if b.start_at <= p < b.end_at) for p in points)


def free_rooms(s, e, exclude_id=None):
    return max(active_rooms() - peak_used(s, e, exclude_id), 0)


def calendar(days):
    total, out, today = active_rooms(), [], now_ist().date()
    for i in range(days):
        d = today + timedelta(days=i)
        s = datetime.combine(d, dtime.min)
        free = free_rooms(s, s + timedelta(days=1))
        out.append({"date": d.isoformat(), "label": d.strftime("%d %b"), "available": free,
                    "status": "free" if free == total else ("tight" if free > 0 else "full")})
    return out


def monthly_calendar(year, month):
    total = active_rooms()
    first_day = date(year, month, 1)
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    today = now_ist().date()
    out = []

    for day_num in range(1, (next_month - first_day).days + 1):
        day = date(year, month, day_num)
        start = datetime.combine(day, dtime.min)
        end = start + timedelta(days=1)
        free = free_rooms(start, end)
        out.append({
            "date": day.isoformat(),
            "label": day.strftime("%d"),
            "day": day.strftime("%a"),
            "available": free,
            "status": "free" if free == total else ("tight" if free > 0 else "full"),
            "past": day < today,
        })

    return out, first_day.strftime("%B %Y"), first_day.weekday()


def parse_date(s):
    try:
        return date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def send_booking_whatsapp_notification(booking):
    """Send an approved WhatsApp template to configured villa admins.
    Uses Meta Cloud API. Notification failure must not undo a saved booking.
    """
    token = app.config.get("WHATSAPP_ACCESS_TOKEN", "")
    phone_number_id = app.config.get("WHATSAPP_PHONE_NUMBER_ID", "")
    template_name = app.config.get("WHATSAPP_TEMPLATE_NAME", "")
    language = app.config.get("WHATSAPP_TEMPLATE_LANGUAGE", "en")
    recipients = app.config.get("WHATSAPP_ADMIN_RECIPIENTS", [])

    if not all([token, phone_number_id, template_name, recipients]):
        logger.info("WhatsApp notification not configured; booking #%s saved without notification.", booking.id)
        return False

    package_name = booking.package.name if booking.package else "Villa booking"
    values = [
        str(booking.id),
        booking.name or "-",
        booking.phone or "-",
        package_name,
        booking.when,
        str(booking.guests),
        str(booking.rooms_needed or 1),
        str(booking.total_price),
    ]

    url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
    success = True
    for recipient in recipients:
        payload = {
            "messaging_product": "whatsapp",
            "to": recipient,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language},
                "components": [{
                    "type": "body",
                    "parameters": [{"type": "text", "text": value[:1000]} for value in values]
                }]
            }
        }
        try:
            response = requests.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=payload,
                timeout=12,
            )
            if not response.ok:
                success = False
                logger.error("WhatsApp API failed for booking #%s: HTTP %s", booking.id, response.status_code)
        except requests.RequestException:
            success = False
            logger.exception("WhatsApp API request failed for booking #%s", booking.id)
    return success


def upload_image_to_cloudinary(file_storage):
    if not app.config.get("CLOUDINARY_URL"):
        raise RuntimeError("Cloudinary is not configured. Set CLOUDINARY_URL on Render.")
    result = cloudinary.uploader.upload(
        file_storage,
        folder="spring-field-villa/gallery",
        resource_type="image",
        allowed_formats=["jpg", "jpeg", "png", "webp"],
        transformation=[{"quality": "auto", "fetch_format": "auto"}],
    )
    return result


# ================= PUBLIC ROUTES =================
@app.route('/')
def index():
    v = villa()
    banner = GalleryImage.query.filter_by(category="Banner").order_by(GalleryImage.created_at.desc()).first()
    if banner:
        v["hero_image"] = banner.image_url
    return render_template('index.html', villa=v, preview=calendar(14), packages=active_packages(),
                           today=now_ist().date().isoformat())


def render_booking(form):
    return render_template('booking.html', villa=villa(), calendar=calendar(30), packages=active_packages(),
                           form=form, today=now_ist().date().isoformat())


@app.route('/booking', methods=['GET', 'POST'])
def booking():
    if request.method == 'GET':
        return render_booking(request.args)
    f = request.form

    def fail(msg):
        flash(msg, "error")
        return render_booking(f)

    name = f.get("name", "").strip()[:100]
    phone = re.sub(r"[ -]", "", f.get("phone", ""))
    guests = f.get("guests", type=int)
    email = f.get("email", "").strip()[:100]
    try:
        start_at = datetime.fromisoformat(f.get("check_in_datetime", "").strip())
        end_at = datetime.fromisoformat(f.get("check_out_datetime", "").strip())
    except (TypeError, ValueError):
        return fail("Select valid check-in and check-out date and time.")

    cap = active_rooms() * ROOM_CAPACITY
    if not name or not PHONE_RE.match(phone):
        return fail("Enter your name and a valid mobile number (10 digits).")
    if not guests or guests < 1 or guests > cap:
        return fail(f"Guests must be between 1 and {cap}.")
    if start_at <= now_ist() or end_at <= start_at:
        return fail("Choose a future check-in time and a check-out time after check-in.")
    duration_hours = (end_at - start_at).total_seconds() / 3600
    if duration_hours > MAX_NIGHTS * 24:
        return fail(f"Maximum booking duration is {MAX_NIGHTS * 24} hours.")

    is_24h = abs(duration_hours - 24.0) < 0.001
    fixed_pkg = Package.query.filter_by(name="24 Hours Stay", is_active=True).first()
    if not fixed_pkg:
        return fail("24-hour tariff is not configured. Please contact the owner.")

    need = math.ceil(guests / ROOM_CAPACITY)
    with BOOK_LOCK:
        free = free_rooms(start_at, end_at)
        if free < need:
            return fail(f"Sorry, only {free} room(s) are available for these exact timings. You need {need}.")
        nights = max(1, math.ceil(duration_hours / 24))
        total = guests * 3000 if is_24h else 0
        b = Booking(
            name=name, phone=phone, email=email,
            check_in=start_at.date().isoformat(), check_out=end_at.date().isoformat(),
            guests=guests, nights=nights, total_price=total,
            package_id=fixed_pkg.id if is_24h else None,
            start_at=start_at, end_at=end_at, rooms_needed=need,
            token=secrets.token_urlsafe(9),
            custom_price_per_person=3000 if is_24h else 0,
        )
        db.session.add(b)
        db.session.commit()
    send_booking_whatsapp_notification(b)
    return redirect(url_for('booking_done', token=b.token))


@app.route('/booking/done/<token>')
def booking_done(token):
    b = Booking.query.filter_by(token=token).first_or_404()
    amount_text = f"Rs {b.total_price}" if b.total_price > 0 else "price to be quoted by owner"
    text_msg = (f"Hello, booking request #{b.id}: {b.when}, {b.duration_hours:g} hours, "
                f"{b.guests} guests, {amount_text}. Name: {b.name}. Please confirm.")
    return render_template('booking_done.html', b=b, villa=villa(), wa_text=quote(text_msg), hold=HOLD_HOURS)


@app.route('/api/availability')
def api_availability():
    try:
        start_at = datetime.fromisoformat(request.args.get("check_in_datetime", ""))
        end_at = datetime.fromisoformat(request.args.get("check_out_datetime", ""))
        guests = int(request.args.get("guests", "0"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="incomplete")
    if guests < 1 or start_at <= now_ist() or end_at <= start_at:
        return jsonify(ok=False, error="incomplete")
    duration = (end_at - start_at).total_seconds() / 3600
    if duration > MAX_NIGHTS * 24:
        return jsonify(ok=False, error="duration")
    need = math.ceil(guests / ROOM_CAPACITY)
    free = free_rooms(start_at, end_at)
    fixed_total = guests * 3000 if abs(duration - 24.0) < 0.001 else None
    return jsonify(ok=free >= need, free=free, need=need, duration_hours=round(duration, 2),
                   total=fixed_total, custom_price=fixed_total is None)


# ================= ADMIN =================
_fails = {}


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    return decorated


def same(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if request.method == 'POST':
        ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[-1].strip()
        now = time.time()
        _fails[ip] = [t for t in _fails.get(ip, []) if now - t < 600]
        if len(_fails[ip]) >= 5:
            flash("Too many failed attempts. Try again in 10 minutes.")
            return render_template('admin/login.html')
        pw = app.config['ADMIN_PASSWORD']
        if not pw:
            flash("Admin password is not set on the server (ADMIN_PASSWORD).")
            return render_template('admin/login.html')
        if same(request.form.get('username', ''), app.config['ADMIN_USERNAME']) and same(request.form.get('password', ''), pw):
            session.clear()
            session['admin_logged_in'] = True
            return redirect(url_for('admin_dashboard'))
        _fails[ip].append(now)
        flash('Wrong username or password.')
    return render_template('admin/login.html')


@app.route('/admin/logout')
def admin_logout():
    session.clear()
    return redirect(url_for('admin_login'))


@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    bookings = Booking.query.order_by(Booking.id.desc()).all()
    now = now_ist()
    monthly_data, month_title, month_offset = monthly_calendar(now.year, now.month)
    return render_template(
        'admin/dashboard.html',
        bookings=bookings,
        villa=villa(),
        calendar=monthly_data,
        month_title=month_title,
        month_offset=month_offset,
        used_now=peak_used(now, now + timedelta(minutes=1)),
        total_revenue=sum(b.total_price for b in bookings if b.status == 'Confirmed'),
        pending=sum(1 for b in bookings if b.status == 'Pending' and not b.expired),
        total_bookings=len(bookings),
        hold=HOLD_HOURS,
        villa_info=VILLA_INFO,
    )


@app.route('/admin/booking/<int:bid>/price', methods=['POST'])
@admin_required
def set_booking_price(bid):
    b = Booking.query.get_or_404(bid)
    amount = request.form.get("price_per_person", type=int)
    if not amount or amount < 1:
        flash("Enter a valid per-person price before confirming this custom booking.")
        return redirect(url_for('admin_dashboard'))
    if b.package_id:
        flash("The 24-hour tariff is fixed at ₹3,000 per person.")
        return redirect(url_for('admin_dashboard'))
    b.custom_price_per_person = amount
    b.total_price = amount * b.guests
    db.session.commit()
    flash(f"Custom price saved for booking #{bid}: ₹{amount} per person (total ₹{b.total_price}).")
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/booking/<int:bid>/status', methods=['POST'])
@admin_required
def update_status(bid):
    b = Booking.query.get_or_404(bid)
    s = request.form.get('status', 'Pending')
    if s not in ('Pending', 'Confirmed', 'Cancelled'):
        return redirect(url_for('admin_dashboard'))
    if s == 'Confirmed' and b.total_price <= 0:
        flash(f'Booking #{bid} needs an owner-approved price before confirmation.')
        return redirect(url_for('admin_dashboard'))
    if s == 'Confirmed' and b.start_at and free_rooms(b.start_at, b.end_at, exclude_id=b.id) < (b.rooms_needed or 1):
        flash(f'Booking #{bid} clashes with other bookings for the same time. Not confirmed.')
        return redirect(url_for('admin_dashboard'))
    b.status = s
    db.session.commit()
    flash(f'Booking #{bid} → {s}')
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/rooms')
@admin_required
def admin_rooms():
    return render_template('admin/rooms.html', rooms=Room.query.all(), villa=villa())


@app.route('/admin/room/<int:rid>/toggle', methods=['POST'])
@admin_required
def toggle_room(rid):
    r = Room.query.get_or_404(rid)
    r.is_active = not r.is_active
    db.session.commit()
    return redirect(url_for('admin_rooms'))


def read_package(f, overnight):
    name, st, en = f.get("name", "").strip()[:60], f.get("start_time", ""), f.get("end_time", "")
    price = f.get("price", type=int)
    if not name or not TIME_RE.match(st) or not TIME_RE.match(en) or not price or price < 1:
        return None, "Enter a name, valid times and a price above 0."
    if not overnight and en <= st:
        return None, "For a same-day package the end time must be after the start time."
    return dict(name=name, start_time=st, end_time=en, price=price, overnight=overnight,
                description=f.get("description", "").strip()[:200]), None


@app.route('/admin/packages')
@admin_required
def admin_packages():
    return render_template('admin/packages.html', packages=Package.query.order_by(Package.id).all())


@app.route('/admin/package/<int:pid>', methods=['POST'])
@admin_required
def update_package(pid):
    p = Package.query.get_or_404(pid)
    vals, err = read_package(request.form, p.overnight)
    if err:
        flash(err)
    else:
        for k, v in vals.items():
            setattr(p, k, v)
        p.is_active = request.form.get("is_active") == "on"
        db.session.commit()
        flash(f"{p.name} updated. Existing bookings keep their old timing and price.")
    return redirect(url_for('admin_packages'))


@app.route('/admin/package/new', methods=['POST'])
@admin_required
def new_package():
    vals, err = read_package(request.form, request.form.get("kind") == "stay")
    if err:
        flash(err)
    else:
        db.session.add(Package(**vals))
        db.session.commit()
        flash(f"{vals['name']} added.")
    return redirect(url_for('admin_packages'))


# ================= GALLERY =================
ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}


@app.route("/gallery")
def public_gallery():
    images = GalleryImage.query.order_by(GalleryImage.created_at.desc()).all()
    return render_template("gallery.html", images=images, villa=villa())


@app.route("/admin/gallery", methods=["GET", "POST"])
@admin_required
def admin_gallery():
    if request.method == "POST":
        uploaded = request.files.get("image")
        caption = request.form.get("caption", "").strip()[:120]
        category = request.form.get("category", "Villa").strip()[:40] or "Villa"

        if not uploaded or not uploaded.filename:
            flash("Please select an image.")
            return redirect(url_for("admin_gallery"))

        ext = uploaded.filename.rsplit(".", 1)[-1].lower() if "." in uploaded.filename else ""
        if ext not in ALLOWED_IMAGE_EXTENSIONS or uploaded.mimetype not in {
            "image/jpeg", "image/png", "image/webp"
        }:
            flash("Only JPG, PNG and WEBP images are allowed.")
            return redirect(url_for("admin_gallery"))

        try:
            result = upload_image_to_cloudinary(uploaded)
            image = GalleryImage(
                image_url=result["secure_url"],
                public_id=result["public_id"],
                caption=caption,
                category=category,
            )
            db.session.add(image)
            db.session.commit()
            flash("Image uploaded successfully.")
        except Exception:
            db.session.rollback()
            logger.exception("Gallery image upload failed")
            flash("Image upload failed. Check Cloudinary configuration and try again.")
        return redirect(url_for("admin_gallery"))

    images = GalleryImage.query.order_by(GalleryImage.created_at.desc()).all()
    return render_template("admin/gallery.html", images=images)


@app.route("/admin/gallery/<int:image_id>/delete", methods=["POST"])
@admin_required
def delete_gallery_image(image_id):
    image = GalleryImage.query.get_or_404(image_id)
    try:
        if app.config.get("CLOUDINARY_URL"):
            cloudinary.uploader.destroy(image.public_id, resource_type="image")
        db.session.delete(image)
        db.session.commit()
        flash("Image deleted.")
    except Exception:
        db.session.rollback()
        logger.exception("Gallery image delete failed")
        flash("Could not delete image. Please try again.")
    return redirect(url_for("admin_gallery"))


# ================= INIT =================
with app.app_context():
    migrate_and_seed()

if __name__ == "__main__":
    app.run(debug=True)
