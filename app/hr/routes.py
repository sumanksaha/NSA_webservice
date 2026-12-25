from datetime import date, datetime

from flask import render_template, request, redirect, url_for, flash

from app.extensions import db
from app.hr import hr_bp
from app.models import FSO, HREntry


CL_ANNUAL = 14
EL_ANNUAL = 30


@hr_bp.route("/")
def index():
    year = int(request.args.get("year", date.today().year))
    fso_name = request.args.get("fso_name")
    fsos = [f.fso_name for f in FSO.query.order_by(FSO.fso_name).all()]
    entries_q = HREntry.query.filter(db.extract("year", HREntry.entry_date) == year)
    if fso_name:
        entries_q = entries_q.filter(HREntry.fso_name == fso_name)
    entries = entries_q.order_by(HREntry.entry_date.desc()).all()

    summary = {}
    for fso in fsos:
        if fso_name and fso != fso_name:
            continue
        credited = HREntry.query.filter(
            HREntry.fso_name == fso,
            db.extract("year", HREntry.entry_date) == year,
            HREntry.entry_type.in_(["work", "vvip"]),
            db.or_(HREntry.is_holiday.is_(True), HREntry.is_sunday.is_(True)),
        ).count()
        cl_used = db.session.query(db.func.coalesce(db.func.sum(HREntry.days), 0)).filter(
            HREntry.fso_name == fso,
            db.extract("year", HREntry.entry_date) == year,
            HREntry.entry_type == "leave",
            HREntry.leave_type == "CL",
        ).scalar()
        el_used = db.session.query(db.func.coalesce(db.func.sum(HREntry.days), 0)).filter(
            HREntry.fso_name == fso,
            db.extract("year", HREntry.entry_date) == year,
            HREntry.entry_type == "leave",
            HREntry.leave_type == "EL",
        ).scalar()
        summary[fso] = {
            "credited_cl": credited,
            "cl_total": CL_ANNUAL + credited,
            "cl_used": float(cl_used or 0),
            "el_total": EL_ANNUAL,
            "el_used": float(el_used or 0),
        }

    return render_template("hr/index.html", year=year, fsos=fsos, fso_name=fso_name,
                           entries=entries, summary=summary)


@hr_bp.route("/add", methods=["POST"])
def add():
    fso_name = request.form.get("fso_name")
    entry_date = datetime.strptime(request.form.get("entry_date"), "%Y-%m-%d").date()
    entry_type = request.form.get("entry_type")
    is_holiday = request.form.get("is_holiday") == "on"
    is_sunday = entry_date.weekday() == 6
    leave_type = request.form.get("leave_type") or None
    days = float(request.form.get("days") or 1)
    notes = request.form.get("notes")
    e = HREntry(fso_name=fso_name, entry_date=entry_date, entry_type=entry_type,
                is_holiday=is_holiday, is_sunday=is_sunday, leave_type=leave_type,
                days=days, notes=notes)
    db.session.add(e)
    db.session.commit()
    flash("Entry added", "success")
    return redirect(url_for("hr.index", year=entry_date.year, fso_name=fso_name))
