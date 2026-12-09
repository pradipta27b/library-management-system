"""
Automated backend verification suite for Athena LMS.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Ensure project root is importable
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import database  # noqa: E402


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_library.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_file))

    import app as lms_app  # noqa: E402

    database.init_db(str(db_file), seed=True)
    lms_app.app.config["TESTING"] = True
    with lms_app.app.test_client() as test_client:
        yield test_client


def test_health_and_seeded_catalog(client):
    res = client.get("/api/health")
    assert res.status_code == 200
    assert res.get_json()["status"] == "ok"

    books_res = client.get("/api/books?per_page=50")
    assert books_res.status_code == 200
    data = books_res.get_json()
    assert data["pagination"]["total"] == 20


def test_rbac_protection(client):
    assert client.get("/api/analytics").status_code == 401
    res = client.post("/api/auth/demo", json={"role": "member"})
    assert res.status_code == 200
    assert client.get("/api/analytics").status_code == 403
    assert client.get("/api/export/books.csv").status_code == 403


def test_member_borrow_renew_hold_and_overdue_fine(client):
    # Login as student demo
    res = client.post("/api/auth/demo", json={"role": "member"})
    assert res.status_code == 200

    # Check member dashboard: 2 initial loans (1 active, 1 overdue), 1 waiting hold
    dash = client.get("/api/member/dashboard").get_json()
    assert len(dash["active_loans"]) == 2

    # Renew the active on-time loan
    active_loan = next(l for l in dash["active_loans"] if l["status"] == "active")
    renew_res = client.post(f"/api/loans/{active_loan['id']}/renew")
    assert renew_res.status_code == 200

    # Second renewal must be blocked
    renew_again = client.post(f"/api/loans/{active_loan['id']}/renew")
    assert renew_again.status_code == 409

    # Borrow an available book (e.g. 1984) -> reaches 3/3 limit
    books = client.get("/api/books?q=1984").get_json()["books"]
    book_1984 = books[0]
    issue_res = client.post("/api/loans/issue", json={"book_id": book_1984["id"]})
    assert issue_res.status_code == 201

    # Borrowing a 4th book must be blocked
    books2 = client.get("/api/books?q=Neuromancer").get_json()["books"]
    blocked_res = client.post("/api/loans/issue", json={"book_id": books2[0]["id"]})
    assert blocked_res.status_code == 409

    # Return the overdue book -> automatic fine calculation
    overdue_loan = next(l for l in dash["active_loans"] if l["status"] == "overdue")
    ret_res = client.post(f"/api/loans/{overdue_loan['id']}/return")
    assert ret_res.status_code == 200
    ret_data = ret_res.get_json()
    assert ret_data["overdue_days"] >= 5
    assert ret_data["fine_created"]["amount"] >= 50.0

    # Place a hold on out-of-stock Database Internals
    db_int = client.get("/api/books?q=Database Internals").get_json()["books"][0]
    assert db_int["effective_available"] == 0
    hold_res = client.post("/api/reservations", json={"book_id": db_int["id"]})
    assert hold_res.status_code == 201
    assert hold_res.get_json()["queue_position"] == 2


def test_admin_crud_hold_promotion_and_csv_export(client):
    client.post("/api/auth/demo", json={"role": "admin"})

    # Add a new book
    create_res = client.post(
        "/api/books",
        json={
            "title": "Site Reliability Engineering",
            "author": "Betsy Beyer et al.",
            "isbn": "978-1491929124",
            "category": "Systems & Architecture",
            "shelf_code": "SYS-A199",
            "total_copies": 2,
            "publication_year": 2016,
        },
    )
    assert create_res.status_code == 201
    new_book_id = create_res.get_json()["id"]

    # Deleting a book with an active loan must fail
    loans = client.get("/api/loans?status=open").get_json()["loans"]
    loaned_book_id = loans[0]["book_id"]
    del_blocked = client.delete(f"/api/books/{loaned_book_id}")
    assert del_blocked.status_code == 409

    # Deleting the newly created book (no loans) succeeds
    del_ok = client.delete(f"/api/books/{new_book_id}")
    assert del_ok.status_code == 200

    # Returning Deep Learning triggers FIFO hold promotion for Alex Mercer
    dl_loan = next(l for l in loans if l["book_title"] == "Deep Learning")
    ret_dl = client.post(f"/api/loans/{dl_loan['id']}/return").get_json()
    assert ret_dl["assigned_hold"] is not None
    assert ret_dl["assigned_hold"]["user_email"] == "student@library.edu"

    # CSV exports work
    for endpoint in ("/api/export/books.csv", "/api/export/loans.csv", "/api/export/overdue.csv"):
        csv_res = client.get(endpoint)
        assert csv_res.status_code == 200
        assert "text/csv" in csv_res.content_type
