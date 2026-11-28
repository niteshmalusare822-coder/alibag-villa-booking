import hmac
import math
import re
import secrets
import threading
import time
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
    "hero_image": "https://images.unsplash.com/photo-1566073771259-6a8506099945?w=1200&q=80",
    "room_capacity": ROOM_CAPACITY,
    "meal_plan": MEAL_PLAN,
    "highlights": ["Spacious & Beautiful Villa", "Private Swimming Pool", "Lush Green Lawn",
                   "Relaxing Sit-out Area", "Perfect for Family & Friends", "Peaceful & Serene Location"],
    "nearby": [
        {"place": "Mandwa Jetty", "dist": "12 km", "time": "25-30 Min"},
        {"place": "Fish Market (Chondhi)", "dist": "0.5 km", "time": "2 Min"},
        {"place": "Alibaug City", "dist": "9 km", "time": "20 Min"},
        {"place": "Kihim Beach", "dist": "2.2 km", "time": "5-7 Min"},
        {"place": "Baigarh Beach", "dist": "5.5 km", "time": "12-15 Min"},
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


# ================= SETUP / MIGRATION =================
def migrate_and_seed():
    db.create_all()
    cols = {c["name"] for c in inspect(db.engine).get_columns("booking")}
    for col, typ in {"package_id": "INTEGER", "start_at": "TIMESTAMP", "end_at": "TIMESTAMP",
                     "rooms_needed": "INTEGER DEFAULT 1", "token": "VARCHAR(24)"}.items():
        if col not in cols:
            db.session.execute(text(f"ALTER TABLE booking ADD COLUMN {col} {typ}"))
    db.session.commit()
    if Room.query.count() == 0:
        for i in range(1, 7):
            db.session.add(Room(name=f"Room {i}", capacity=ROOM_CAPACITY, is_active=True))
    if Package.query.count() == 0:
        db.session.add_all([
            Package(name="Day Visit", overnight=False, start_time="09:00", end_time="18:00", price=1500,
                    description="A few hours at the villa, same day. No overnight stay."),
            Package(name="Full Day Stay", overnight=True, start_time="08:00", end_time="08:00", price=3000,
                    description="Arrive in the morning and stay 24 hours. All meals included."),
            Package(name="Overnight Stay", overnight=True, start_time="12:00", end_time="11:00", price=3000,
                    description="Arrive after 12 noon, check-out 11 AM next day. All meals included."),
        ])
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


def monthly_calendar(year, month):
    total = active_rooms()
    out = []

    first_day = date(year, month, 1)

    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)

    days_in_month = (next_month - first_day).days
    today = now_ist().date()

    for day_num in range(1, days_in_month + 1):
        d = date(year, month, day_num)

        s = datetime.combine(d, dtime.min)
        e = s + timedelta(days=1)

        free = free_rooms(s, e)

        out.append({
            "date": d.isoformat(),
            "label": d.strftime("%d"),
            "day": d.strftime("%a"),
            "available": free,
            "status": (
                "free" if free == total
                else "tight" if free > 0
                else "full"
            ),
            "past": d < today
        })

    return out, first_day.strftime("%B %Y")

def parse_date(s):
    try:
        return date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


# ================= PUBLIC ROUTES =================
@app.route('/')
def index():
    return render_template('index.html', villa=villa(), preview=calendar(14), packages=active_packages(),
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

    pkg = db.session.get(Package, f.get("package_id", type=int) or 0)
    name = f.get("name", "").strip()[:100]
    phone = re.sub(r"[ -]", "", f.get("phone", ""))
    guests = f.get("guests", type=int)
    ci, co = parse_date(f.get("check_in")), parse_date(f.get("check_out"))
    cap = active_rooms() * ROOM_CAPACITY
    if not pkg or not pkg.is_active:
        return fail("Please choose a package.")
    if not name or not PHONE_RE.match(phone):
        return fail("Enter your name and a valid mobile number (10 digits).")
    if not guests or guests < 1 or guests > cap:
        return fail(f"Guests must be between 1 and {cap}.")
    if not pkg.overnight:
        co = ci
    if not ci or not co or ci < now_ist().date():
        return fail("Choose valid dates. Past dates are not allowed.")
    nights = (co - ci).days if pkg.overnight else 1
    if nights < 1 or nights > MAX_NIGHTS:
        return fail(f"Check-out must be after check-in, and the stay at most {MAX_NIGHTS} nights.")
    s, e = window(pkg, ci, co)
    need = math.ceil(guests / ROOM_CAPACITY)
    with BOOK_LOCK:
        free = free_rooms(s, e)
        if free < need:
            return fail(f"Sorry, only {free} room(s) are free for these dates and timing, and {guests} guests need {need}. "
                        "Please try other dates or another package.")
        b = Booking(name=name, phone=phone, email=f.get("email", "").strip()[:100], check_in=ci.isoformat(),
                    check_out=co.isoformat(), guests=guests, nights=nights, total_price=guests * pkg.price * nights,
                    package_id=pkg.id, start_at=s, end_at=e, rooms_needed=need, token=secrets.token_urlsafe(9))
        db.session.add(b)
        db.session.commit()
    return redirect(url_for('booking_done', token=b.token))


@app.route('/booking/done/<token>')
def booking_done(token):
    b = Booking.query.filter_by(token=token).first_or_404()
    text_msg = (f"Hello, booking request #{b.id} for {b.package.name if b.package else 'stay'}: {b.when}, "
                f"{b.guests} guests, Rs {b.total_price}. Name: {b.name}. Please confirm.")
    return render_template('booking_done.html', b=b, villa=villa(), wa_text=quote(text_msg), hold=HOLD_HOURS)


@app.route('/api/availability')
def api_availability():
    pkg = db.session.get(Package, request.args.get("package_id", type=int) or 0)
    guests = request.args.get("guests", type=int) or 0
    ci, co = parse_date(request.args.get("check_in")), parse_date(request.args.get("check_out"))
    if not pkg or guests < 1 or not ci or (pkg.overnight and (not co or co <= ci)):
        return jsonify(ok=False, error="incomplete")
    nights = (co - ci).days if pkg.overnight else 1
    s, e = window(pkg, ci, co if pkg.overnight else ci)
    need, free = math.ceil(guests / ROOM_CAPACITY), free_rooms(s, e)
    return jsonify(ok=free >= need, free=free, need=need, nights=nights, total=guests * pkg.price * nights)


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

    monthly_data, month_title = monthly_calendar(
        now.year, now.month
    )

    return render_template(
        'admin/dashboard.html',
        bookings=bookings,
        villa=villa(),
        calendar=monthly_data,
        month_title=month_title,
        used_now=peak_used(now, now + timedelta(minutes=1)),
        total_revenue=sum(
            b.total_price for b in bookings
            if b.status == 'Confirmed'
        ),
        pending=sum(
            1 for b in bookings
            if b.status == 'Pending' and not b.expired
        ),
        total_bookings=len(bookings),
        hold=HOLD_HOURS
    )


@app.route('/admin/booking/<int:bid>/status', methods=['POST'])
@admin_required
def update_status(bid):
    b = Booking.query.get_or_404(bid)
    s = request.form.get('status', 'Pending')
    if s not in ('Pending', 'Confirmed', 'Cancelled'):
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


# ================= INIT =================
with app.app_context():
    migrate_and_seed()

if __name__ == "__main__":
    app.run(debug=True)
