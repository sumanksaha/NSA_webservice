"""WhatsApp-style markdown inspection report tests.

Covers the /inspection/whatsapp-report endpoint: form rendering, markdown
generation from real inspections, empty-state handling, and FSO filtering.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def _setup_test_env():
    from app import create_app
    from app.extensions import db
    from app.models import FSO, User

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    ctx = app.app_context()
    ctx.push()

    db.drop_all()
    db.create_all()

    user = User(username="testfso", password_hash="pbkdf2:sha256$test$dummy")
    db.session.add(user)
    db.session.add(FSO(fso_name="Kingshuk Patra"))
    db.session.add(FSO(fso_name="Suman Kumar Saha"))
    db.session.commit()

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)

    return app, client, ctx


def _teardown_test_env(ctx):
    from app.extensions import db

    db.session.remove()
    db.drop_all()
    ctx.pop()


def _make_inspection(
    inspection_date, fso_name, fbo_name, fbo_address, license_no, checklist_json=None, notice=False, sample=False
):
    from app.extensions import db
    from app.models.inspection import Inspection

    insp = Inspection(
        inspection_code=f"INSP-WA-{fbo_name.replace(' ', '')}-{inspection_date.strftime('%d%m')}",
        fso_name=fso_name,
        fssai_license=license_no,
        fbo_name=fbo_name,
        fbo_address=fbo_address,
        concerned_food="Milk",
        problem="Unclean premises",
        inspection_date=inspection_date,
        compliance_deadline=inspection_date + timedelta(days=7),
        checklist_json=checklist_json,
        notice_issued_at=inspection_date if notice else None,
        sample_collected=sample,
        sample_code="SMP-001" if sample else None,
    )
    db.session.add(insp)
    db.session.commit()
    return insp.id


class TestWhatsAppReport:
    def test_form_renders_when_no_dates(self):
        app, client, ctx = _setup_test_env()
        try:
            resp = client.get("/inspection/whatsapp-report")
            assert resp.status_code == 200, resp.data
            html = resp.get_data(as_text=True)
            assert "WhatsApp Inspection Report" in html
            assert "Generate Report" in html
        finally:
            _teardown_test_env(ctx)

    def test_report_generated_with_inspections(self):
        app, client, ctx = _setup_test_env()
        try:
            with app.app_context():
                d1 = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
                d2 = datetime(2026, 12, 24, 11, 0, tzinfo=UTC)
                _make_inspection(
                    d1,
                    "Kingshuk Patra",
                    "Instakart Services Pvt Ltd",
                    "Ward 97, NSC Bose Road",
                    "12825019001707",
                    checklist_json='{"license_display": "no"}',
                )
                _make_inspection(d1, "Suman Kumar Saha", "Zepto Ltd", "Ward 97, Jadavpur", "12816019000027")
                _make_inspection(d2, "Kingshuk Patra", "Monarkus India Pvt Ltd", "Mominpur", None)

            resp = client.get("/inspection/whatsapp-report?report_from=2026-12-23&report_to=2026-12-24")
            assert resp.status_code == 200, resp.data
            html = resp.get_data(as_text=True)

            # Header blocks present
            assert "*FOOD SAFETY INSPECTION REPORT*" in html
            assert "*Kolkata Municipal Corporation | Regulatory Enforcement*" in html
            assert "Kingshuk Patra" in html
            assert "Suman Kumar Saha" in html
            assert "23rd December 2026" in html
            assert "24th December 2026" in html
            assert "PART A" in html
            assert "PART B" in html
            assert "*Premises:*" in html
            assert "Instakart Services Pvt Ltd" in html
            assert "Monarkus India Pvt Ltd" in html
        finally:
            _teardown_test_env(ctx)

    def test_report_marks_missing_licence(self):
        app, client, ctx = _setup_test_env()
        try:
            with app.app_context():
                d = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
                _make_inspection(d, "Kingshuk Patra", "No Licence FBO", "Hide Road", None)

            resp = client.get("/inspection/whatsapp-report?report_from=2026-12-23&report_to=2026-12-23")
            assert resp.status_code == 200, resp.data
            html = resp.get_data(as_text=True)
            assert "missing" in html.lower() or "Missing" in html
        finally:
            _teardown_test_env(ctx)

    def test_empty_date_range_shows_empty_state(self):
        app, client, ctx = _setup_test_env()
        try:
            resp = client.get("/inspection/whatsapp-report?report_from=2026-01-01&report_to=2026-01-02")
            assert resp.status_code == 200, resp.data
            html = resp.get_data(as_text=True)
            assert "No inspections found" in html or "empty-state" in html or "Select a date range" in html
        finally:
            _teardown_test_env(ctx)

    def test_fso_filter_applies(self):
        app, client, ctx = _setup_test_env()
        try:
            with app.app_context():
                d = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
                _make_inspection(d, "Kingshuk Patra", "FSO A FBO", "Addr A", "111")
                _make_inspection(d, "Suman Kumar Saha", "FSO B FBO", "Addr B", "222")

            resp = client.get(
                "/inspection/whatsapp-report?report_from=2026-12-23&report_to=2026-12-23&fso_name=Kingshuk+Patra"
            )
            assert resp.status_code == 200, resp.data
            html = resp.get_data(as_text=True)
            assert "FSO A FBO" in html
            assert "FSO B FBO" not in html
        finally:
            _teardown_test_env(ctx)


class TestDailyReportWhatsApp:
    def test_daily_report_includes_whatsapp_markdown(self):
        app, client, ctx = _setup_test_env()
        try:
            import json

            from app.inspection.routes.derived_views import CHECKLIST_LABELS

            with app.app_context():
                full_compliant_checklist = json.dumps({field: "yes" for field in CHECKLIST_LABELS})
                d = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
                _make_inspection(
                    d,
                    "Kingshuk Patra",
                    "Instakart Services Pvt Ltd",
                    "Ward 97, NSC Bose Road",
                    "12825019001707",
                    checklist_json='{"license_display": "no", "clean_premise": "no"}',
                    notice=True,
                    sample=True,
                )
                _make_inspection(
                    d,
                    "Suman Kumar Saha",
                    "Zepto Ltd",
                    "Ward 97, Jadavpur",
                    "12816019000027",
                    checklist_json=full_compliant_checklist,
                )
                _make_inspection(
                    d,
                    "Suman Kumar Saha",
                    "Partial Checklist FBO",
                    "Ward 97, Salt Lake",
                    "12816019000028",
                    checklist_json='{"clean_premise": "yes"}',
                )

            resp = client.get("/inspection/daily-report?report_date=2026-12-23")
            assert resp.status_code == 200, resp.data
            html = resp.get_data(as_text=True)

            assert "WhatsApp-Ready Report" in html
            assert "Copy to WhatsApp" in html
            assert "*FOOD SAFETY INSPECTION REPORT*" in html
            assert "*Report Date:* 23rd December 2026" in html
            assert "• Inspections conducted: 3" in html
            assert "• Premises with violations: 1" in html
            assert "• Fully compliant premises: 1" in html
            assert "• Compliance not assessed / incomplete: 1" in html
            assert "• Improvement notices issued: 1" in html
            assert "• Samples collected: 1" in html
            assert "• License Display: 1" in html
            assert "• Clean Premises: 1" in html
            assert "*INSPECTION DETAILS*" in html
            assert "Instakart Services Pvt Ltd" in html
            assert "Zepto Ltd" in html
        finally:
            _teardown_test_env(ctx)

    def test_daily_report_without_inspections_has_no_markdown_block(self):
        app, client, ctx = _setup_test_env()
        try:
            resp = client.get("/inspection/daily-report?report_date=2026-01-01")
            assert resp.status_code == 200, resp.data
            html = resp.get_data(as_text=True)
            assert "No inspections found" in html
            assert "WhatsApp-Ready Report" not in html
            assert "Copy to WhatsApp" not in html
        finally:
            _teardown_test_env(ctx)
