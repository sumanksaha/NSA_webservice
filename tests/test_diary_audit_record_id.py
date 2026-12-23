"""Regression: diary saves must not 500 on an unmigrated ``record_audit``.

Production had ``record_audit.record_id`` as ``VARCHAR(50)`` while a
``WorkDiaryEntry`` audit identifier (``fso_name=...|work_date=...|duty_seq=...``)
routinely exceeds 50 chars. The audit insert shared the diary save's
transaction, so PostgreSQL raised ``StringDataRightTruncation`` and rolled the
save back (observed 2026-10-13; fixed by widening the column and, defensively,
by capping at the live column width).

This test simulates the unmigrated shape with a hard length check and a long
officer name, then saves a split-duty day. Before the fix the request 500ed
and wrote no diary rows; after it the save succeeds and the audit identifier
is truncated to the live width.
"""

from __future__ import annotations

import pytest

MONTH = "2026-03"


def _build_narrow_app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + (tmp_path / "narrow.db").as_posix())

    from app import create_app
    from app.extensions import db
    from app.models import FSO, Role, User

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    ctx = app.app_context()
    ctx.push()
    db.drop_all()
    db.create_all()

    # Replace the migrated VARCHAR(255) column with an unmigrated VARCHAR(50)
    # that enforces the limit, mimicking PostgreSQL's StringDataRightTruncation.
    db.session.execute(db.text("""
            CREATE TABLE record_audit_narrow (
                id INTEGER NOT NULL PRIMARY KEY,
                user_id INTEGER,
                action VARCHAR(20) NOT NULL,
                record_type VARCHAR(50) NOT NULL,
                record_id VARCHAR(50) NOT NULL CHECK (length(record_id) <= 50),
                changes TEXT,
                timestamp DATETIME NOT NULL,
                ip_address VARCHAR(45),
                user_agent VARCHAR(500),
                FOREIGN KEY(user_id) REFERENCES user (id) ON DELETE SET NULL
            )
            """))
    db.session.execute(db.text("DROP TABLE record_audit"))
    db.session.execute(db.text("ALTER TABLE record_audit_narrow RENAME TO record_audit"))
    db.session.commit()

    long_name = "Officer " + "X" * 60
    db.session.add_all([FSO(fso_name=long_name), Role(name="fso")])
    db.session.commit()
    fso_role = Role.query.filter_by(name="fso").one()
    user = User(
        username="officerA",
        password_hash="pbkdf2:sha256$test$dummy",
        is_admin=False,
        fso_name=long_name,
    )
    user.roles.append(fso_role)
    db.session.add(user)
    db.session.commit()
    user_id = user.id
    db.session.remove()
    ctx.pop()
    return app, user_id


def test_diary_save_survives_narrow_record_audit(monkeypatch, tmp_path):
    from app.extensions import db
    from app.models import RecordAudit, WorkDiaryEntry

    app, user_id = _build_narrow_app(tmp_path, monkeypatch)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)

    form = {}
    for day in range(1, 32):
        for base in ("activity", "premises", "samples", "notes", "place"):
            form[f"{base}_{day}"] = ""
            form[f"{base}2_{day}"] = ""
    form.update(
        {
            "activity_5": "field",
            "premises_5": "3",
            "samples_5": "2",
            "place_5": "Market",
            "notes_5": "morning",
            "activity2_5": "vvip",
            "premises2_5": "1",
            "place2_5": "Town Hall",
        }
    )

    resp = client.post(f"/diary/bulk?m={MONTH}", data=form, follow_redirects=False)
    assert resp.status_code == 302

    with app.app_context():
        rows = (
            db.session.execute(db.select(WorkDiaryEntry).order_by(WorkDiaryEntry.work_date, WorkDiaryEntry.duty_seq))
            .scalars()
            .all()
        )
        assert [(r.work_date, r.duty_seq, r.activity) for r in rows] == [
            ("2026-03-05", 1, "field"),
            ("2026-03-05", 2, "vvip"),
        ]
        audit_ids = db.session.execute(db.select(RecordAudit.record_id)).scalars().all()
        assert audit_ids
        assert all(len(audit_id) <= 50 for audit_id in audit_ids)
