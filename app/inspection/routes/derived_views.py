"""Derived-state views: open issues, pending action, history, dismissal, and daily report."""

from datetime import UTC, date, datetime

from flask import jsonify, redirect, render_template, request, url_for

from app.extensions import db
from app.inspection import inspection_bp
from app.inspection.routes.inspection_routes import _apply_inspection_sorting
from app.models import Adjudication, Inspection, Sample
from app.shared.config import cfg
from app.utils.fso_data import get_all_fso_names
from app.utils.filters import parse_date
import json

# Shared checklist labels to avoid duplication between daily_report and detail template
CHECKLIST_LABELS = {
    'clean_premise': 'Clean Premises',
    'refrigerator_clean': 'Refrigerator Clean',
    'proper_attire': 'Proper Attire',
    'proper_covered_utensil': 'Covered Utensils',
    'date_tag': 'Date Tagging',
    'veg_nonveg_separation': 'Veg/Non-Veg Separation',
    'food_segregation': 'Food Segregation',
    'license_display': 'License Display',
    'artificial_colour': 'Artificial Colours',
    'Expired_item': 'Expired Items',
    'Pest_report': 'Pest Control Report',
    'Water_report': 'Water Test Report',
}


@inspection_bp.route("/open")
def open_issues():
    """Open Issues view: every inspection that is neither corrective-implemented
    (internal flag: is_dismissed) nor adjudication-linked — no deadline filter.
    Stays listed until the FSO asserts corrective measures or an adjudication closes it.
    """
    from app.models import FSO

    sort_by = request.args.get("sort_by", "compliance_deadline")
    sort_order = request.args.get("sort_order", "asc")
    filter_fso = request.args.get("fso_name")

    query = Inspection.query.join(FSO, Inspection.fso_name == FSO.fso_name).filter(
        ~Inspection.is_dismissed,
        Inspection.adjudication_id.is_(None),
    )

    if filter_fso:
        query = query.filter(Inspection.fso_name == filter_fso)

    inspections = _apply_inspection_sorting(query, sort_by, sort_order).all()

    return render_template(
        "inspection/open_issues.html",
        inspections=inspections,
        fso_names=get_all_fso_names(),
        sort_by=sort_by,
        sort_order=sort_order,
        filter_fso=filter_fso,
        view_type="open",
    )


@inspection_bp.route("/pending")
def pending_action():
    """Pending Action view: inspections where compliance_deadline < today AND is_dismissed = false AND adjudication_id IS NULL."""
    from app.models import FSO

    today = date.today().isoformat()
    sort_by = request.args.get("sort_by", "compliance_deadline")
    sort_order = request.args.get("sort_order", "asc")
    filter_fso = request.args.get("fso_name")

    query = Inspection.query.join(FSO, Inspection.fso_name == FSO.fso_name).filter(
        Inspection.compliance_deadline < today,
        ~Inspection.is_dismissed,
        Inspection.adjudication_id.is_(None),
    )

    if filter_fso:
        query = query.filter(Inspection.fso_name == filter_fso)

    inspections = _apply_inspection_sorting(query, sort_by, sort_order).all()

    today_date = datetime.now(UTC)
    for inspection in inspections:
        if inspection.compliance_deadline:
            # SQLite/Postgres return naive datetimes for these columns; normalise
            # before subtracting or the comparison raises TypeError.
            deadline = inspection.compliance_deadline
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
            inspection.days_overdue = (today_date - deadline).days
        else:
            inspection.days_overdue = 0

    return render_template(
        "inspection/pending_action.html",
        inspections=inspections,
        fso_names=get_all_fso_names(),
        sort_by=sort_by,
        sort_order=sort_order,
        filter_fso=filter_fso,
        view_type="pending",
    )


@inspection_bp.route("/history")
def history():
    """History view: inspections that are dismissed or have adjudication_id set."""
    from app.models import FSO

    sort_by = request.args.get("sort_by", "dismissed_at")
    sort_order = request.args.get("sort_order", "desc")
    filter_fso = request.args.get("fso_name")
    filter_type = request.args.get("type", "all")

    query = Inspection.query.join(FSO, Inspection.fso_name == FSO.fso_name).filter(
        (Inspection.is_dismissed) | (Inspection.adjudication_id.isnot(None)),
    )

    if filter_type == "dismissed":
        query = query.filter(Inspection.is_dismissed)
    elif filter_type == "adjudicated":
        query = query.filter(Inspection.adjudication_id.isnot(None))

    if filter_fso:
        query = query.filter(Inspection.fso_name == filter_fso)

    inspections = _apply_inspection_sorting(query, sort_by, sort_order).all()

    return render_template(
        "inspection/history.html",
        inspections=inspections,
        fso_names=get_all_fso_names(),
        sort_by=sort_by,
        sort_order=sort_order,
        filter_fso=filter_fso,
        filter_type=filter_type,
        view_type="history",
    )


@inspection_bp.route("/daily-report")
def daily_report():
    """Daily Report view: inspections for a specific date with violations and actions."""
    from app.models import FSO

    report_date = request.args.get("report_date")
    if not report_date:
        # Default to today
        report_date = date.today().isoformat()

    sort_by = request.args.get("sort_by", "fso_name")
    sort_order = request.args.get("sort_order", "asc")
    filter_fso = request.args.get("fso_name")
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 50, type=int)

    # Parse the date
    parsed_date = parse_date(report_date)
    if not parsed_date:
        parsed_date = date.today()

    # Calculate end of day for the date range query
    from datetime import timedelta
    end_date = parsed_date + timedelta(days=1)

    # Query inspections for the specific date
    query = Inspection.query.join(FSO, Inspection.fso_name == FSO.fso_name).filter(
        Inspection.inspection_date >= parsed_date,
        Inspection.inspection_date < end_date,
    )

    if filter_fso:
        query = query.filter(Inspection.fso_name == filter_fso)

    ordered_query = _apply_inspection_sorting(query, sort_by, sort_order)
    paginated = ordered_query.paginate(page=page, per_page=per_page, error_out=False)
    inspections = paginated.items

    # Build report data with violations and actions
    report_data = []
    for inspection in inspections:
        violations = _checklist_violations(inspection.checklist_json)
        action_taken = _daily_action_items(inspection) or ["No action taken yet"]
        license_no = inspection.fssai_license or inspection.ce_license_no or "N/A"

        report_data.append({
            "fso_name": inspection.fso_name,
            "fbo_name": inspection.fbo_name or "N/A",
            "license_no": license_no,
            "address": inspection.fbo_address or "N/A",
            "violations": ", ".join(violations) if violations else "No violations",
            "action_taken": "; ".join(action_taken),
            "inspection_code": inspection.inspection_code,
            "inspection_date": inspection.inspection_date.strftime('%d %b %Y') if inspection.inspection_date else "N/A",
        })

    whatsapp_markdown = None
    if paginated.total and cfg.whatsapp_report_enabled:
        whatsapp_markdown = build_daily_whatsapp_report(ordered_query.all(), parsed_date)

    return render_template(
        "inspection/daily_report.html",
        report_data=report_data,
        report_date=report_date,
        fso_names=get_all_fso_names(),
        filter_fso=filter_fso,
        sort_by=sort_by,
        sort_order=sort_order,
        pagination=paginated,
        whatsapp_markdown=whatsapp_markdown,
    )


# ---------------------------------------------------------------------------
# WhatsApp-style markdown inspection report helpers
# ---------------------------------------------------------------------------

_ORDINAL_SUFFIXES = {1: "st", 2: "nd", 3: "rd"}


def _ordinal_day(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = _ORDINAL_SUFFIXES.get(day % 10, "th")
    return f"{day}{suffix}"


def _format_date_long(dt) -> str:
    if dt is None:
        return "N/A"
    return f"{_ordinal_day(dt.day)} {dt.strftime('%B %Y')}"


def _format_date_range(dates) -> str:
    if not dates:
        return "N/A"
    unique = sorted({d.date() if hasattr(d, "date") else d for d in dates})
    if len(unique) == 1:
        return _format_date_long(unique[0])
    first = unique[0]
    last = unique[-1]
    if first.month == last.month and first.year == last.year:
        return f"{_ordinal_day(first.day)} and {_ordinal_day(last.day)} {first.strftime('%B %Y')}"
    return f"{_format_date_long(first)} to {_format_date_long(last)}"


def _escape_whatsapp(text: str) -> str:
    if text is None:
        return ""
    return str(text).replace("*", "\\*").replace("_", "\\_")


def _checklist_violations(checklist_json: str | None):
    if not checklist_json:
        return []
    try:
        checklist = json.loads(checklist_json)
    except (ValueError, TypeError):
        return []
    violations = []
    for field, value in checklist.items():
        if str(value).strip().lower() == "no" and field in CHECKLIST_LABELS:
            violations.append(CHECKLIST_LABELS[field])
    return violations


def _checklist_fully_compliant(checklist_json: str | None) -> bool:
    """True only when every checklist item was explicitly marked compliant."""
    if not checklist_json:
        return False
    try:
        checklist = json.loads(checklist_json)
    except (ValueError, TypeError):
        return False
    if not isinstance(checklist, dict):
        return False
    return all(
        str(checklist.get(field, "")).strip().lower() == "yes" for field in CHECKLIST_LABELS
    )


def _daily_action_items(inspection) -> list[str]:
    """Human-readable action items recorded for an inspection."""
    actions = []
    if inspection.notice_issued_at:
        actions.append(f"Improvement Notice issued on {inspection.notice_issued_at.strftime('%d %b %Y')}")
    if inspection.is_dismissed:
        dismissed_on = inspection.dismissed_at.strftime("%d %b %Y") if inspection.dismissed_at else "N/A"
        actions.append(f"Corrective measures implemented on {dismissed_on}")
    if inspection.adjudication_id:
        actions.append(f"Adjudication linked (ID: {inspection.adjudication_id})")
    if inspection.sample_collected:
        actions.append(f"Sample collected ({inspection.sample_code or 'N/A'})")
    return actions


def build_daily_whatsapp_report(inspections, report_date) -> str:
    """Build a WhatsApp-ready markdown daily inspection report.

    Uses WhatsApp-compatible formatting only (``*bold*``, ``_italic_``,
    bullets, divider lines). No markdown tables or ``#`` headings because
    WhatsApp does not render them.
    """
    total = len(inspections)
    officers = sorted({i.fso_name for i in inspections if i.fso_name})
    notice_count = sum(1 for i in inspections if i.notice_issued_at)
    sample_count = sum(1 for i in inspections if i.sample_collected)
    adjudication_count = sum(1 for i in inspections if i.adjudication_id)
    with_violations = 0
    fully_compliant = 0
    violation_counts: dict[str, int] = {}
    sample_lines: list[str] = []
    remark_lines: list[str] = []

    inspection_violations: dict[int, list[str]] = {}
    for insp in inspections:
        violations = _checklist_violations(insp.checklist_json)
        inspection_violations[insp.id] = violations
        if violations:
            with_violations += 1
            for label in violations:
                violation_counts[label] = violation_counts.get(label, 0) + 1
        if _checklist_fully_compliant(insp.checklist_json):
            fully_compliant += 1
        if insp.sample_collected:
            fbo = _escape_whatsapp(insp.fbo_name or "Unnamed Premises")
            sample_lines.append(f"{_escape_whatsapp(insp.sample_code or 'N/A')} — {fbo}")
        if insp.notes:
            fbo = _escape_whatsapp(insp.fbo_name or "Unnamed Premises")
            remark_lines.append(f"{fbo}: {_escape_whatsapp(insp.notes)}")

    unassessed = total - with_violations - fully_compliant

    lines = [
        "*FOOD SAFETY INSPECTION REPORT*",
        "*Kolkata Municipal Corporation | Food Safety Department*",
        "_Official Daily Report_",
        "",
        f"*Report Date:* {_format_date_long(report_date)}",
        f"*Inspecting Officers:* {_escape_whatsapp(', '.join(officers)) if officers else 'N/A'}",
        f"*Total Premises:* {total}",
        "",
        "━━━━━━━━━━━━━━━━",
        "*SUMMARY*",
        f"• Inspections conducted: {total}",
        f"• Premises with violations: {with_violations}",
        f"• Fully compliant premises: {fully_compliant}",
        f"• Improvement notices issued: {notice_count}",
        f"• Samples collected: {sample_count}",
    ]
    if unassessed:
        lines.append(f"• Compliance not assessed / incomplete: {unassessed}")
    if adjudication_count:
        lines.append(f"• Cases referred for adjudication: {adjudication_count}")
    lines.extend([
        "━━━━━━━━━━━━━━━━",
        "",
        "*INSPECTION DETAILS*",
        "",
    ])

    for idx, insp in enumerate(inspections, start=1):
        fbo = _escape_whatsapp(insp.fbo_name or "Unnamed Premises")
        license_no = _escape_whatsapp(insp.fssai_license or insp.ce_license_no or "N/A")
        address = _escape_whatsapp(insp.fbo_address or "N/A")
        violations = inspection_violations.get(insp.id, [])
        actions = _daily_action_items(insp)

        lines.append(f"*{idx}. {fbo}*")
        lines.append(f"• FSO: {_escape_whatsapp(insp.fso_name or 'N/A')}")
        lines.append(f"• Licence: {license_no}")
        lines.append(f"• Address: {address}")
        if insp.visit_purpose:
            lines.append(f"• Purpose: {_escape_whatsapp(insp.visit_purpose.title())}")
        if insp.is_reinspection:
            lines.append("• Reinspection: Yes")
        lines.append(f"• Violations: {'; '.join(_escape_whatsapp(v) for v in violations) if violations else 'None'}")
        lines.append(
            f"• Action: {'; '.join(_escape_whatsapp(a) for a in actions) if actions else 'No action taken yet'}"
        )
        lines.append("")

    lines.append("━━━━━━━━━━━━━━━━")
    lines.append("*VIOLATION SUMMARY*")
    if violation_counts:
        for label, count in sorted(violation_counts.items(), key=lambda item: (-item[1], item[0])):
            lines.append(f"• {_escape_whatsapp(label)}: {count}")
    else:
        lines.append("• No violations observed")
    lines.append("")

    if sample_lines:
        lines.append("━━━━━━━━━━━━━━━━")
        lines.append("*SAMPLES COLLECTED*")
        for sample in sample_lines:
            lines.append(f"• {sample}")
        lines.append("")

    lines.append("━━━━━━━━━━━━━━━━")
    lines.append("*REMARKS*")
    if remark_lines:
        for remark in remark_lines:
            lines.append(f"• {remark}")
    else:
        lines.append("• No additional remarks.")
    lines.append("• Follow-up inspection to be scheduled after the compliance deadline.")
    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━")
    lines.append("*Prepared By:* Food Safety Officer, KMC")
    lines.append("_Generated from KMC Food Safety Inspection System_")

    return "\n".join(lines)


def _premises_location(fbo_address: str | None) -> str:
    if not fbo_address:
        return "KMC Area"
    addr = str(fbo_address).strip()
    return addr if len(addr) <= 60 else addr[:57] + "…"


def build_whatsapp_report(grouped, officer_names, date_range_str):
    part_letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    lines = []
    lines.append("*FOOD SAFETY INSPECTION REPORT*")
    lines.append("*Kolkata Municipal Corporation | Regulatory Enforcement*")
    lines.append("")
    lines.append(
        f"*Inspecting Officer:* {_escape_whatsapp(', '.join(officer_names))}, Food Safety Officer, KMC."
    )
    lines.append(
        f"As per the direction of the Designated officer, a joint inspection drive was organized on {date_range_str}."
    )
    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━")
    lines.append("")

    for idx, (report_date, inspections) in enumerate(grouped):
        letter = part_letters[idx % len(part_letters)]
        date_label = _format_date_long(report_date)
        premises_count = len(inspections)

        valid_lic = 0
        missing_lic = 0
        for insp in inspections:
            lic = insp.fssai_license or insp.ce_license_no
            if lic and str(lic).strip() not in ("", "N/A", "None"):
                valid_lic += 1
            else:
                missing_lic += 1

        locations = ", ".join(_escape_whatsapp(_premises_location(i.fbo_address)) for i in inspections[:3])
        more = f" and {premises_count - 3} more" if premises_count > 3 else ""
        lines.append(f"*PART {letter}: {date_label}*")
        lines.append("")
        lines.append(f"Inspected: {premises_count} active licensed premises ({locations}{more}).")
        lines.append("")
        if missing_lic == 0:
            lines.append(f"*Result:* All {premises_count} licences valid.")
        else:
            lines.append(f"*Result:* {valid_lic} of {premises_count} licences valid; {missing_lic} missing.")
        lines.append("")

        all_violations = []
        for insp in inspections:
            all_violations.extend(_checklist_violations(insp.checklist_json))
        unique_violations = list(dict.fromkeys(all_violations))
        if unique_violations:
            lines.append(f"*Only non-compliance:* {', '.join(_escape_whatsapp(v) for v in unique_violations)}.")
        else:
            lines.append("*Only non-compliance:* None observed.")
        lines.append("")

        lines.append("*Premises:*")
        for i, insp in enumerate(inspections, start=1):
            name = _escape_whatsapp(insp.fbo_name or "Unnamed Premises")
            lic = insp.fssai_license or insp.ce_license_no or "N/A"
            location = _premises_location(insp.fbo_address)
            lines.append(f"{i}. *{name}*   (Lic: {lic}) — {location}")
        lines.append("")

        actions = []
        for insp in inspections:
            if insp.notice_issued_at:
                actions.append(f"Improvement Notice issued on {insp.notice_issued_at.strftime('%d %b %Y')}")
            if insp.sample_collected:
                actions.append(f"Sample collected ({insp.sample_code})")
        if actions:
            unique_actions = list(dict.fromkeys(actions))
            lines.append(f"*Action:* {'; '.join(_escape_whatsapp(a) for a in unique_actions)}.")
        else:
            lines.append("*Action:* No major action required; routine follow-up at next inspection.")
        lines.append("")
        lines.append("━━━━━━━━━━━━━━━━")
        lines.append("")

    lines.append("*Notes:*")
    lines.append("• Follow-up inspection to be scheduled where licence or registration is missing.")
    lines.append("")
    lines.append("*Regards*")
    lines.append("_Food Safety team, KMC_")
    lines.append(f"*Date:* {date_range_str}")

    return "\n".join(lines)


@inspection_bp.route("/whatsapp-report")
def whatsapp_report():
    """WhatsApp-style markdown inspection report for a date range.

    Query params:
      report_from, report_to — inclusive date bounds (YYYY-MM-DD). Defaults to today.
      fso_name               — optional FSO filter.
    Renders the report form and, when dates are supplied, the generated markdown.
    """
    if not cfg.whatsapp_report_enabled:
        return jsonify({"error": "WhatsApp report feature is disabled"}), 404

    report_from = request.args.get("report_from")
    report_to = request.args.get("report_to")
    filter_fso = request.args.get("fso_name")

    today = date.today()
    from_date = parse_date(report_from) if report_from else today
    to_date = parse_date(report_to) if report_to else today
    if not from_date:
        from_date = today
    if not to_date:
        to_date = today
    to_date_end = datetime(to_date.year, to_date.month, to_date.day, 23, 59, 59)

    markdown = None
    grouped = []
    officer_names = []
    date_range_str = ""

    if report_from or report_to:
        from app.models import FSO

        query = Inspection.query.join(FSO, Inspection.fso_name == FSO.fso_name).filter(
            Inspection.inspection_date >= from_date,
            Inspection.inspection_date <= to_date_end,
        )
        if filter_fso:
            query = query.filter(Inspection.fso_name == filter_fso)

        inspections = _apply_inspection_sorting(query, "inspection_date", "asc").all()

        by_date: dict = {}
        for insp in inspections:
            key = insp.inspection_date.date()
            by_date.setdefault(key, []).append(insp)

        grouped = sorted(by_date.items())
        officer_names = sorted({i.fso_name for _, insps in grouped for i in insps})
        all_dates = [d for d, _ in grouped]
        date_range_str = _format_date_range(all_dates)
        # Only build a report when there are inspections to report on.
        if grouped:
            markdown = build_whatsapp_report(grouped, officer_names, date_range_str)

    return render_template(
        "inspection/whatsapp_report.html",
        markdown=markdown,
        report_from=report_from or from_date.isoformat(),
        report_to=report_to or to_date.isoformat(),
        fso_names=get_all_fso_names(),
        filter_fso=filter_fso,
        grouped=grouped,
        officer_names=officer_names,
        date_range_str=date_range_str,
    )


@inspection_bp.route("/<int:inspection_id>/implement_corrective_measures", methods=["POST"])
def implement_corrective_measures(inspection_id):
    """FSO asserts corrective measures implemented (replaces dismissal).

    No deadline precondition — any inspection can be closed out at any time;
    audited with who/when. Internal storage reuses the legacy dismissed_*
    columns to avoid a Postgres column rename migration.
    """
    inspection = db.session.get(Inspection, inspection_id)
    if not inspection:
        return jsonify({"error": f"Inspection with id {inspection_id} not found"}), 404

    if inspection.is_dismissed:
        return jsonify({"error": "Corrective measures already implemented for this inspection"}), 400

    if inspection.adjudication_id:
        return jsonify({"error": "Inspection already linked to adjudication"}), 400

    implemented_by = request.form.get("implemented_by", inspection.fso_name)

    inspection.is_dismissed = True
    inspection.dismissed_by = implemented_by
    inspection.dismissed_at = datetime.now(UTC)

    try:
        db.session.commit()
        return (
            jsonify({
                "message": "Corrective measures implemented successfully",
                "inspection_id": inspection.id,
                "inspection_code": inspection.inspection_code,
            }),
            200,
        )
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": f"Failed to record corrective measures: {e!s}"}), 500


@inspection_bp.route("/<int:inspection_id>/create_adjudication", methods=["GET"])
def create_adjudication_from_inspection(inspection_id):
    """Redirect to Adjudication form with prefill data from inspection."""
    inspection = db.session.get(Inspection, inspection_id)
    if not inspection:
        return jsonify({"error": f"Inspection with id {inspection_id} not found"}), 404

    today = date.today().isoformat()
    if inspection.compliance_deadline >= today:
        return jsonify({"error": "Only Pending Action inspections (past deadline) can create adjudication"}), 400

    if inspection.is_dismissed:
        return jsonify({"error": "Dismissed inspections cannot create adjudication"}), 400

    if inspection.adjudication_id:
        return jsonify({"error": "Inspection already linked to adjudication"}), 400

    prefill = {
        "from_inspection": inspection_id,
        "food_safety_officer_name": inspection.fso_name,
        "fbo_name": inspection.fbo_name or "",
        "fbo_address": inspection.fbo_address or "",
        "fssai_license": inspection.fssai_license or "",
        "ce_license_no": inspection.ce_license_no or "",
        "first_inspection_date": inspection.inspection_date,
        "compliance_deadline": inspection.compliance_deadline,
        "concerned_food": inspection.concerned_food or "",
        "problem": inspection.problem or "",
        "notes": inspection.notes or "",
        "is_reinspection": inspection.is_reinspection,
        "days_allowed_for_errors": inspection.days_allowed_for_errors,
        "errors_in_second_inspection": inspection.errors_in_second_inspection,
    }

    return redirect(url_for("adjudication.index", **prefill))


@inspection_bp.route("/<int:inspection_id>/link_adjudication/<int:adjudication_id>", methods=["POST"])
def link_adjudication(inspection_id, adjudication_id):
    """Link an inspection to an adjudication after successful save."""
    inspection = db.session.get(Inspection, inspection_id)
    if not inspection:
        return jsonify({"error": f"Inspection with id {inspection_id} not found"}), 404

    adjudication = db.session.get(Adjudication, adjudication_id)
    if not adjudication:
        return jsonify({"error": f"Adjudication with id {adjudication_id} not found"}), 404

    if inspection.is_dismissed:
        return jsonify({"error": "Dismissed inspections cannot be linked to adjudication"}), 400

    if inspection.adjudication_id:
        return jsonify({"error": "Inspection already linked to adjudication"}), 400

    inspection.adjudication_id = adjudication_id

    try:
        db.session.commit()
        return (
            jsonify({
                "message": "Inspection linked to adjudication successfully",
                "inspection_id": inspection.id,
                "adjudication_id": adjudication.id,
            }),
            200,
        )
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": f"Failed to link inspection to adjudication: {e!s}"}), 500


@inspection_bp.route("/<int:inspection_id>/detail")
def inspection_detail(inspection_id):
    """Render the inspection detail page with photo upload UI."""
    import json

    from app.models import Evidence, EvidenceAssessment

    inspection = db.session.get(Inspection, inspection_id)
    if not inspection:
        return jsonify({"error": f"Inspection with id {inspection_id} not found"}), 404

    photos = (
        Evidence.query
        .filter_by(inspection_id=inspection_id, evidence_type="photo")
        .order_by(Evidence.uploaded_at.desc())
        .all()
    )
    fso_names = get_all_fso_names()

    # Parse checklist JSON for template rendering
    checklist = None
    if inspection.checklist_json:
        try:
            checklist = json.loads(inspection.checklist_json)
        except (ValueError, TypeError):
            checklist = None

    # Load the latest assessment per photo (append-only history -> newest first)
    assessments = {}
    if photos:
        photo_ids = [p.id for p in photos]
        rows = (
            EvidenceAssessment.query
            .filter(EvidenceAssessment.evidence_id.in_(photo_ids))
            .order_by(
                EvidenceAssessment.evidence_id, EvidenceAssessment.created_at.desc(), EvidenceAssessment.id.desc()
            )
            .all()
        )
        seen = set()
        for row in rows:
            if row.evidence_id in seen:
                continue
            seen.add(row.evidence_id)
            try:
                payload = json.loads(row.payload) if row.payload else {}
            except (ValueError, TypeError):
                payload = {}
            try:
                suggested = json.loads(row.suggested_fields) if row.suggested_fields else []
            except (ValueError, TypeError):
                suggested = []
            assessments[row.evidence_id] = {
                "id": row.id,
                "gate_passed": bool(payload.get("gate_passed")),
                "overall_observable": bool(row.overall_observable),
                "suggested_fields": suggested,
                "items": [
                    {
                        "field": it.get("field"),
                        "observable": bool(it.get("observable")),
                        "p_violation": it.get("p_violation"),
                    }
                    for it in (payload.get("items") or [])
                ],
                "error": row.error,
                "provider_model": row.provider_model,
                "latency_ms": row.latency_ms,
            }

    from app.shared.config import cfg

    # Linked sample (if any) for this inspection
    linked_sample = inspection.sample  # via relationship on Inspection (backref from Sample.inspection_id)

    # Samples for the same FBO (for the sample-adjudication picker)
    fbo_samples = []
    if inspection.fbo_name:
        fbo_samples = Sample.query.filter_by(fso_name=inspection.fso_name).order_by(Sample.collection_date.desc()).all()

    return render_template(
        "inspection/detail.html",
        inspection=inspection,
        photos=photos,
        fso_names=fso_names,
        # Templates call checklist.get(...) unconditionally; an inspection with no
        # saved checklist (checklist_json NULL) must not 500 the detail page.
        checklist=checklist or {},
        assessments=assessments,
        photo_scoring_enabled=bool(cfg.photo_scoring_enabled),
        photo_scoring_threshold=float(cfg.photo_scoring_threshold),
        sample=linked_sample,
        fbo_samples=fbo_samples,
    )
