"""The ADMIN_EMAILS pre-removal report is read-only and never prints addresses."""
import hashlib
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools"))
import check_admin_email_grants as tool  # noqa: E402


def _database(tmp_path, rows):
    path = tmp_path / "users.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, role TEXT, is_active BOOLEAN, email TEXT)")
        conn.executemany("INSERT INTO users VALUES (?,?,?,?)", rows)
    return path


def _env(path, admins, advisors=""):
    return {"DATABASE_URL": f"sqlite:///{path}", "ADMIN_EMAILS": admins,
            "FISCAL_ADVISOR_EMAILS": advisors}


def test_reports_email_only_admins_without_leaking_addresses(tmp_path, capsys):
    path = _database(tmp_path, [
        (1, "admin", True, "owner@example.invalid"),
        (2, "user", True, "legacy@example.invalid"),
        (3, "fiscal_advisor", True, "advisor@example.invalid"),
        (4, "user", True, "unrelated@example.invalid"),
    ])
    env = _env(path, "owner@example.invalid, LEGACY@example.invalid,advisor@example.invalid,ghost@example.invalid")
    report = tool.build_report(env)
    assert report["active_role_admins"] == [1]
    assert [(r["user_id"], r["loses"]) for r in report["affected"]] == [
        (2, "admin+fiscal_advisor"), (3, "admin"),
    ]
    assert report["without_account"] == ["g***@e***"]

    assert tool.main(env) == 1
    output = capsys.readouterr().out
    for secret in ("legacy@", "advisor@example", "ghost@", "owner@", str(path)):
        assert secret not in output


def test_advisor_list_preserves_advisor_access(tmp_path):
    path = _database(tmp_path, [(1, "user", True, "both@example.invalid")])
    report = tool.build_report(_env(path, "both@example.invalid", "both@example.invalid"))
    assert report["affected"][0]["loses"] == "admin"


def test_clean_result(tmp_path):
    path = _database(tmp_path, [(1, "admin", True, "owner@example.invalid")])
    assert tool.main(_env(path, "owner@example.invalid")) == 0


@pytest.mark.parametrize("rows", [[], [(1, "admin", False, "owner@example.invalid")]])
def test_no_active_role_admin_requires_review(tmp_path, rows):
    assert tool.main(_env(_database(tmp_path, rows), "")) == 1


def test_database_is_not_modified(tmp_path):
    path = _database(tmp_path, [(1, "user", True, "legacy@example.invalid")])
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    tool.main(_env(path, "legacy@example.invalid"))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_errors_do_not_echo_the_connection_string(capsys):
    assert tool.main({"DATABASE_URL": "nonsense://user:hunter2@host/db"}) == 2
    assert "hunter2" not in "".join(capsys.readouterr())
