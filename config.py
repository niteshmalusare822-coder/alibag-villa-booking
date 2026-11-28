import os
from dotenv import load_dotenv

load_dotenv()
PRODUCTION = os.getenv("PRODUCTION") == "1"


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY") or ("" if PRODUCTION else "dev-only-secret")
    SQLALCHEMY_DATABASE_URI = os.getenv("DATABASE_URL") or "sqlite:///villa.db"
    SQLALCHEMY_DATABASE_URI = SQLALCHEMY_DATABASE_URI.replace("postgres://", "postgresql://", 1)
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = PRODUCTION

    ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

    VILLA_NAME = "Spring Field Villa"
    CONTACTS = [
        {"name": os.getenv("CONTACT_1_NAME", "Rupesh"), "phone": os.getenv("CONTACT_1_PHONE", "919167870303")},
        {"name": os.getenv("CONTACT_2_NAME", "Shivali"), "phone": os.getenv("CONTACT_2_PHONE", "919082462036")},
        {"name": os.getenv("CONTACT_3_NAME", "Savli"), "phone": os.getenv("CONTACT_3_PHONE", "918454037731")},
    ]

    # Meta WhatsApp Cloud API - configure only in Render Environment, never commit tokens.
    WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
    WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    WHATSAPP_TEMPLATE_NAME = os.getenv("WHATSAPP_TEMPLATE_NAME", "new_booking_alert")
    WHATSAPP_TEMPLATE_LANGUAGE = os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en")
       # WhatsApp notifications to all three admin contacts by default.
    _wa_recipients = os.getenv("WHATSAPP_ADMIN_RECIPIENTS", "").strip()

    WHATSAPP_ADMIN_RECIPIENTS = (
        [
            "".join(ch for ch in number if ch.isdigit())
            for number in _wa_recipients.split(",")
            if number.strip()
        ]
        if _wa_recipients
        else [
            "".join(ch for ch in contact["phone"] if ch.isdigit())
            for contact in CONTACTS
        ]
    )

    # Cloudinary - persistent image storage; configure CLOUDINARY_URL in Render.
    CLOUDINARY_URL = os.getenv("CLOUDINARY_URL", "")
