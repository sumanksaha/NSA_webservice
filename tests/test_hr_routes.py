"""Tests for the HR leave and duty tracker routes."""

from __future__ import annotations

from datetime import date


def _setup_test_env():
    from app import create_app
    from app.extensions import db
    from app.models import FSO, HREntry, User

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    ctx = app.app_context()
    ctx.push()

    db.drop_all()
    db.create_all()

    user = User(username="hr_admin", password_hash="pbkdf2:sha256$test$dummy", is_admin=True)
    db.session.add(user)
    db.session.add(FSO(fso_name="HR Test Officer"))
    db.session.add(
        HREntry(
            fso_name="HR Test Officer",
            entry_date=date(2026, 12, 25),
            entry_type="leave",
            leave_type="CL",
            days=1.0,
        )
    )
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


def test_hr_index_renders_and_shows_entries():
    app, client, ctx = _setup_test_env()
    try:
        resp = client.get("/hr/?year=2026")
        assert resp.status_code == 200, resp.data
        html = resp.get_data(as_text=True)
        assert "HR - Leave & Duty Tracker" in html
        assert "HR Test Officer" in html
        assert 'name="csrf_token"' in html
    finally:
        _teardown_test_env(ctx)


def test_hr_add_entry_persists_and_redirects():
    app, client, ctx = _setup_test_env()
    try:
        resp = client.post(
            "/hr/add",
            data={
                "fso_name": "HR Test Officer",
                "entry_date": "2026-12-26",
                "entry_type": "work",
                "days": "1",
            },
        )
        assert resp.status_code == 302, resp.data

        from app.models import HREntry

        with app.app_context():
            entry = HREntry.query.filter_by(entry_date=date(2026, 12, 26)).first()
            assert entry is not None
            assert entry.fso_name == "HR Test Officer"
    finally:
        _teardown_test_env(ctx)
