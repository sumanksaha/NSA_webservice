"""HR models: leave/credit ledger per FSO."""

from datetime import datetime

from app.extensions import db


class HREntry(db.Model):
    __tablename__ = "hr_entry"

    id = db.Column(db.Integer, primary_key=True)
    fso_name = db.Column(db.String(120), nullable=False, index=True)
    entry_date = db.Column(db.Date, nullable=False, index=True)
    entry_type = db.Column(db.String(20), nullable=False)  # work, vvip, leave, holiday
    is_holiday = db.Column(db.Boolean, default=False)
    is_sunday = db.Column(db.Boolean, default=False)
    leave_type = db.Column(db.String(10))  # CL, EL
    days = db.Column(db.Float, default=1.0)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
