"""
Athena LMS - Flask Application Entry Point, REST APIs, Auth & Circulation Engine.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import timedelta
from functools import wraps
from typing import Any, Callable

from flask import (
    Flask,
    Response,
    g,
    jsonify,
    render_template,
    request,
    session,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database import (
    CURRENCY_SYMBOL,
    FINE_PER_DAY,
    HOLD_PICKUP_HOURS,
    LOAN_PERIOD_DAYS,
    MAX_ACTIVE_LOANS,
    MAX_RENEWALS,
    SUSPENSION_THRESHOLD,
    get_connection,
    init_db,
    iso_str,
    log_audit,
    parse_iso,
    recalculate_user_suspension,
    transaction,
    utc_now,
)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "athena-lms-dev-secret-change-in-prod")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


# Ensure database is initialized & seeded even under Gunicorn (`gunicorn app:app`)
init_db()


def sync_overdue_loans(conn: Any) -> None:
    """Mark active loans whose due_at has passed as 'overdue'."""
    now_iso = iso_str(utc_now())
    conn.execute(
        """
        UPDATE loans
        SET status = 'overdue'
        WHERE status = 'active' AND due_at < ?
        """,
        (now_iso,),
    )


def get_user_unpaid_fines(conn: Any, user_id: int) -> float:
    """Return total unpaid fine balance for a user."""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(amount - paid_amount), 0.0) AS unpaid
        FROM fines
        WHERE user_id = ? AND status IN ('unpaid', 'partial')
        """,
        (user_id,),
    ).fetchone()
    return round(float(row["unpaid"]), 2)


def serialize_user(conn: Any, user_row: Any) -> dict[str, Any]:
    """Serialize a user row with live lending stats."""
    uid = int(user_row["id"])
    unpaid_fines = get_user_unpaid_fines(conn, uid)
    active_loans = conn.execute(
        "SELECT COUNT(*) FROM loans WHERE user_id = ? AND status IN ('active', 'overdue')",
        (uid,),
    ).fetchone()[0]
    ready_holds = conn.execute(
        "SELECT COUNT(*) FROM reservations WHERE user_id = ? AND status = 'ready'",
        (uid,),
    ).fetchone()[0]
    waiting_holds = conn.execute(
        "SELECT COUNT(*) FROM reservations WHERE user_id = ? AND status = 'waiting'",
        (uid,),
    ).fetchone()[0]
    return {
        "id": uid,
        "name": user_row["name"],
        "email": user_row["email"],
        "role": user_row["role"],
        "member_code": user_row["member_code"],
        "department": user_row["department"],
        "is_suspended": bool(user_row["is_suspended"]) or unpaid_fines > SUSPENSION_THRESHOLD,
        "unpaid_fines": unpaid_fines,
        "active_loans_count": int(active_loans),
        "ready_holds_count": int(ready_holds),
        "waiting_holds_count": int(waiting_holds),
        "created_at": user_row["created_at"],
    }


def get_lending_rules() -> dict[str, Any]:
    """Expose configurable lending rules to the client."""
    return {
        "max_active_loans": MAX_ACTIVE_LOANS,
        "loan_period_days": LOAN_PERIOD_DAYS,
        "max_renewals": MAX_RENEWALS,
        "fine_per_day": FINE_PER_DAY,
        "suspension_threshold": SUSPENSION_THRESHOLD,
        "hold_pickup_hours": HOLD_PICKUP_HOURS,
        "currency_symbol": CURRENCY_SYMBOL,
    }


def load_current_user() -> Any:
    """Load the logged-in user row for the current request session."""
    user_id = session.get("user_id")
    if not user_id:
        return None
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()


@app.before_request
def attach_user() -> None:
    """Attach g.current_user before every request."""
    g.current_user = load_current_user()


def login_required(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Require an authenticated session."""
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not g.current_user:
            return jsonify({"error": "Authentication required."}), 401
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Require an authenticated admin/librarian session."""
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not g.current_user:
            return jsonify({"error": "Authentication required."}), 401
        if g.current_user["role"] != "admin":
            return jsonify({"error": "Librarian/Admin privileges required."}), 403
        return fn(*args, **kwargs)
    return wrapper


def compute_overdue_days(due_at_str: str, reference_dt: Any = None) -> int:
    """Compute whole calendar days overdue relative to reference_dt (UTC)."""
    ref = reference_dt or utc_now()
    due_dt = parse_iso(due_at_str)
    if not due_dt:
        return 0
    delta_days = (ref.date() - due_dt.date()).days
    return max(0, delta_days)


def promote_next_hold(conn: Any, book_id: int, actor_id: int | None, actor_name: str) -> dict[str, Any] | None:
    """Promote the oldest 'waiting' reservation for book_id to 'ready' if available."""
    book = conn.execute("SELECT id, title, available_copies FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book or int(book["available_copies"]) <= 0:
        return None

    ready_count = conn.execute(
        "SELECT COUNT(*) FROM reservations WHERE book_id = ? AND status = 'ready'",
        (book_id,),
    ).fetchone()[0]
    if int(ready_count) >= int(book["available_copies"]):
        return None

    next_res = conn.execute(
        """
        SELECT r.*, u.name AS user_name, u.email AS user_email
        FROM reservations r
        JOIN users u ON u.id = r.user_id
        WHERE r.book_id = ? AND r.status = 'waiting'
        ORDER BY r.created_at ASC, r.id ASC
        LIMIT 1
        """,
        (book_id,),
    ).fetchone()
    if not next_res:
        return None

    now = utc_now()
    expires = now + timedelta(hours=HOLD_PICKUP_HOURS)
    conn.execute(
        """
        UPDATE reservations
        SET status = 'ready', notified_at = ?, expires_at = ?
        WHERE id = ?
        """,
        (iso_str(now), iso_str(expires), next_res["id"]),
    )
    log_audit(
        conn,
        actor_id,
        actor_name,
        "RESERVATION_READY",
        "reservation",
        int(next_res["id"]),
        f"Copy of '{book['title']}' assigned to {next_res['user_name']} ({next_res['user_email']}) from FIFO hold queue",
    )
    return {
        "reservation_id": int(next_res["id"]),
        "user_id": int(next_res["user_id"]),
        "user_name": next_res["user_name"],
        "user_email": next_res["user_email"],
        "book_title": book["title"],
        "expires_at": iso_str(expires),
    }


# ---------------------------------------------------------------------------
# Entry & Health Routes
# ---------------------------------------------------------------------------


@app.route("/")
def index() -> str:
    """Serve the Athena LMS single-page application."""
    return render_template("index.html", rules=get_lending_rules())


@app.route("/api/health")
def health() -> Any:
    """Health check endpoint for cloud deployment readiness."""
    conn = get_connection()
    try:
        conn.execute("SELECT 1").fetchone()
        return jsonify({"status": "ok", "service": "Athena LMS"})
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Authentication Routes
# ---------------------------------------------------------------------------


@app.route("/api/auth/me")
def auth_me() -> Any:
    """Return current session user and lending rules."""
    if not g.current_user:
        return jsonify({"authenticated": False, "user": None, "rules": get_lending_rules()})
    conn = get_connection()
    try:
        sync_overdue_loans(conn)
        conn.commit()
        user_row = conn.execute("SELECT * FROM users WHERE id = ?", (g.current_user["id"],)).fetchone()
        if not user_row:
            session.clear()
            return jsonify({"authenticated": False, "user": None, "rules": get_lending_rules()})
        return jsonify({"authenticated": True, "user": serialize_user(conn, user_row), "rules": get_lending_rules()})
    finally:
        conn.close()


@app.route("/api/auth/login", methods=["POST"])
def auth_login() -> Any:
    """Authenticate user with email and password."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    conn = get_connection()
    try:
        user = conn.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
        if not user or not check_password_hash(user["password_hash"], password):
            return jsonify({"error": "Invalid email or password."}), 401

        session["user_id"] = int(user["id"])
        log_audit(conn, int(user["id"]), user["name"], "USER_LOGIN", "user", int(user["id"]), f"{user['email']} signed in")
        conn.commit()
        return jsonify({"user": serialize_user(conn, user), "rules": get_lending_rules()})
    finally:
        conn.close()


@app.route("/api/auth/demo", methods=["POST"])
def auth_demo_login() -> Any:
    """One-Click Demo Login for Admin or Student Member accounts."""
    data = request.get_json(silent=True) or {}
    role = (data.get("role") or "").strip().lower()
    target_email = "admin@library.edu" if role == "admin" else "student@library.edu" if role == "member" else None
    if not target_email:
        return jsonify({"error": "Demo role must be 'admin' or 'member'."}), 400

    conn = get_connection()
    try:
        user = conn.execute("SELECT * FROM users WHERE email = ?", (target_email,)).fetchone()
        if not user:
            return jsonify({"error": "Demo account not found."}), 404
        session["user_id"] = int(user["id"])
        log_audit(conn, int(user["id"]), user["name"], "DEMO_LOGIN", "user", int(user["id"]), f"One-click demo login as {user['role']}")
        conn.commit()
        return jsonify({"user": serialize_user(conn, user), "rules": get_lending_rules()})
    finally:
        conn.close()


@app.route("/api/auth/register", methods=["POST"])
def auth_register() -> Any:
    """Register a new student/member account with hashed password."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    department = (data.get("department") or "General").strip() or "General"

    if len(name) < 2:
        return jsonify({"error": "Full name must be at least 2 characters."}), 400
    if "@" not in email or "." not in email:
        return jsonify({"error": "Please provide a valid email address."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400

    with transaction() as conn:
        existing = conn.execute("SELECT id FROM users WHERE lower(email) = ?", (email,)).fetchone()
        if existing:
            return jsonify({"error": "An account with this email already exists."}), 409

        next_num = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM users").fetchone()[0]
        member_code = f"STU-{utc_now().year}-{int(next_num):02d}"
        cur = conn.execute(
            """
            INSERT INTO users (name, email, password_hash, role, member_code, department, is_suspended, created_at)
            VALUES (?, ?, ?, 'member', ?, ?, 0, ?)
            """,
            (name, email, generate_password_hash(password), member_code, department, iso_str(utc_now())),
        )
        new_id = int(cur.lastrowid)
        log_audit(conn, new_id, name, "MEMBER_REGISTERED", "user", new_id, f"Registered new member {email} ({member_code})")
        user = conn.execute("SELECT * FROM users WHERE id = ?", (new_id,)).fetchone()
        session["user_id"] = new_id
        return jsonify({"user": serialize_user(conn, user), "rules": get_lending_rules()}), 201


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout() -> Any:
    """Clear current user session."""
    session.clear()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Catalog & Inventory Routes
# ---------------------------------------------------------------------------


@app.route("/api/books", methods=["GET"])
def list_books() -> Any:
    """Search, filter, and paginate the book catalog."""
    q = (request.args.get("q") or "").strip()
    category = (request.args.get("category") or "").strip()
    shelf = (request.args.get("shelf") or "").strip()
    availability = (request.args.get("availability") or "all").strip().lower()
    sort = (request.args.get("sort") or "title_asc").strip().lower()
    include_archived = request.args.get("include_archived") == "1" and bool(g.current_user and g.current_user["role"] == "admin")
    page = max(1, request.args.get("page", default=1, type=int))
    per_page = min(50, max(1, request.args.get("per_page", default=9, type=int)))

    where_clauses = []
    params: list[Any] = []

    if not include_archived:
        where_clauses.append("b.is_archived = 0")
    if q:
        like = f"%{q}%"
        where_clauses.append("(b.title LIKE ? OR b.author LIKE ? OR b.isbn LIKE ? OR b.shelf_code LIKE ? OR b.publisher LIKE ?)")
        params.extend([like, like, like, like, like])
    if category and category != "all":
        where_clauses.append("b.category = ?")
        params.append(category)
    if shelf and shelf != "all":
        where_clauses.append("b.shelf_code LIKE ?")
        params.append(f"{shelf}%")

    ready_sub = "(SELECT COUNT(*) FROM reservations r WHERE r.book_id = b.id AND r.status = 'ready')"
    waiting_sub = "(SELECT COUNT(*) FROM reservations r WHERE r.book_id = b.id AND r.status = 'waiting')"

    if availability == "available":
        where_clauses.append(f"(b.available_copies - {ready_sub}) > 0")
    elif availability == "unavailable":
        where_clauses.append(f"(b.available_copies - {ready_sub}) <= 0")

    where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

    order_map = {
        "title_asc": "b.title ASC",
        "title_desc": "b.title DESC",
        "newest": "b.publication_year DESC, b.id DESC",
        "available": f"(b.available_copies - {ready_sub}) DESC, b.title ASC",
    }
    order_sql = order_map.get(sort, "b.title ASC")

    conn = get_connection()
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM books b {where_sql}", params).fetchone()[0]
        total_pages = max(1, (int(total) + per_page - 1) // per_page)
        page = min(page, total_pages)
        offset = (page - 1) * per_page

        rows = conn.execute(
            f"""
            SELECT b.*,
                   {ready_sub} AS ready_holds_count,
                   {waiting_sub} AS waiting_holds_count,
                   (SELECT COUNT(*) FROM loans l WHERE l.book_id = b.id AND l.status IN ('active', 'overdue')) AS active_loans_count
            FROM books b
            {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, per_page, offset],
        ).fetchall()

        current_uid = int(g.current_user["id"]) if g.current_user else None
        user_loan_books: set[int] = set()
        user_holds: dict[int, dict[str, Any]] = {}

        if current_uid:
            loan_rows = conn.execute(
                "SELECT book_id FROM loans WHERE user_id = ? AND status IN ('active', 'overdue')",
                (current_uid,),
            ).fetchall()
            user_loan_books = {int(r["book_id"]) for r in loan_rows}

            hold_rows = conn.execute(
                "SELECT id, book_id, status, created_at FROM reservations WHERE user_id = ? AND status IN ('waiting', 'ready')",
                (current_uid,),
            ).fetchall()
            for hr in hold_rows:
                pos = None
                if hr["status"] == "waiting":
                    pos = conn.execute(
                        """
                        SELECT COUNT(*) FROM reservations
                        WHERE book_id = ? AND status = 'waiting'
                          AND (created_at < ? OR (created_at = ? AND id <= ?))
                        """,
                        (hr["book_id"], hr["created_at"], hr["created_at"], hr["id"]),
                    ).fetchone()[0]
                user_holds[int(hr["book_id"])] = {
                    "reservation_id": int(hr["id"]),
                    "status": hr["status"],
                    "position": int(pos) if pos is not None else None,
                }

        items = []
        for r in rows:
            bid = int(r["id"])
            avail = int(r["available_copies"])
            ready_cnt = int(r["ready_holds_count"])
            effective_avail = max(0, avail - ready_cnt)
            hold_info = user_holds.get(bid)
            items.append(
                {
                    "id": bid,
                    "title": r["title"],
                    "author": r["author"],
                    "isbn": r["isbn"],
                    "category": r["category"],
                    "shelf_code": r["shelf_code"],
                    "publication_year": r["publication_year"],
                    "publisher": r["publisher"],
                    "description": r["description"],
                    "total_copies": int(r["total_copies"]),
                    "available_copies": avail,
                    "effective_available": effective_avail,
                    "ready_holds_count": ready_cnt,
                    "waiting_holds_count": int(r["waiting_holds_count"]),
                    "active_loans_count": int(r["active_loans_count"]),
                    "is_archived": bool(r["is_archived"]),
                    "user_has_loan": bid in user_loan_books,
                    "user_hold": hold_info,
                }
            )

        cat_rows = conn.execute("SELECT DISTINCT category FROM books WHERE is_archived = 0 ORDER BY category ASC").fetchall()
        shelf_rows = conn.execute("SELECT DISTINCT shelf_code FROM books WHERE is_archived = 0 ORDER BY shelf_code ASC").fetchall()
        shelf_prefixes = sorted({row["shelf_code"].split("-")[0] for row in shelf_rows if row["shelf_code"]})

        return jsonify(
            {
                "books": items,
                "pagination": {
                    "page": page,
                    "per_page": per_page,
                    "total": int(total),
                    "total_pages": total_pages,
                },
                "filters": {
                    "categories": [r["category"] for r in cat_rows],
                    "shelf_prefixes": shelf_prefixes,
                    "shelves": [r["shelf_code"] for r in shelf_rows],
                },
            }
        )
    finally:
        conn.close()


@app.route("/api/books", methods=["POST"])
@admin_required
def create_book() -> Any:
    """Create a new book in the catalog."""
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    author = (data.get("author") or "").strip()
    isbn = (data.get("isbn") or "").strip()
    category = (data.get("category") or "").strip()
    shelf_code = (data.get("shelf_code") or "").strip().upper()
    publisher = (data.get("publisher") or "").strip()
    description = (data.get("description") or "").strip()

    try:
        total_copies = int(data.get("total_copies", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "Total copies must be a valid integer."}), 400

    pub_year_raw = data.get("publication_year")
    pub_year = None
    if pub_year_raw not in (None, ""):
        try:
            pub_year = int(pub_year_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "Publication year must be a valid integer."}), 400

    if not all([title, author, isbn, category, shelf_code]):
        return jsonify({"error": "Title, Author, ISBN, Category, and Shelf Code are required."}), 400
    if total_copies < 1:
        return jsonify({"error": "Total copies must be at least 1."}), 400

    with transaction() as conn:
        existing = conn.execute("SELECT id FROM books WHERE isbn = ?", (isbn,)).fetchone()
        if existing:
            return jsonify({"error": f"A book with ISBN {isbn} already exists."}), 409

        cur = conn.execute(
            """
            INSERT INTO books (title, author, isbn, category, shelf_code, publication_year, publisher, description, total_copies, available_copies, is_archived, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (title, author, isbn, category, shelf_code, pub_year, publisher, description, total_copies, total_copies, iso_str(utc_now())),
        )
        book_id = int(cur.lastrowid)
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "BOOK_CREATED",
            "book",
            book_id,
            f"Added '{title}' (ISBN {isbn}, {total_copies} copies, Shelf {shelf_code})",
        )
        return jsonify({"id": book_id, "message": "Book added to catalog."}), 201


@app.route("/api/books/<int:book_id>", methods=["PUT"])
@admin_required
def update_book(book_id: int) -> Any:
    """Update a book's metadata and inventory copy counts safely."""
    data = request.get_json(silent=True) or {}
    with transaction() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            return jsonify({"error": "Book not found."}), 404

        title = (data.get("title") if data.get("title") is not None else book["title"]).strip()
        author = (data.get("author") if data.get("author") is not None else book["author"]).strip()
        isbn = (data.get("isbn") if data.get("isbn") is not None else book["isbn"]).strip()
        category = (data.get("category") if data.get("category") is not None else book["category"]).strip()
        shelf_code = (data.get("shelf_code") if data.get("shelf_code") is not None else book["shelf_code"]).strip().upper()
        publisher = (data.get("publisher") if data.get("publisher") is not None else book["publisher"]).strip()
        description = (data.get("description") if data.get("description") is not None else book["description"]).strip()

        if not all([title, author, isbn, category, shelf_code]):
            return jsonify({"error": "Title, Author, ISBN, Category, and Shelf Code cannot be empty."}), 400

        dup = conn.execute("SELECT id FROM books WHERE isbn = ? AND id != ?", (isbn, book_id)).fetchone()
        if dup:
            return jsonify({"error": f"Another book already uses ISBN {isbn}."}), 409

        try:
            new_total = int(data.get("total_copies", book["total_copies"]))
        except (TypeError, ValueError):
            return jsonify({"error": "Total copies must be an integer."}), 400

        active_out = int(book["total_copies"]) - int(book["available_copies"])
        if new_total < active_out:
            return jsonify(
                {"error": f"Cannot reduce total copies to {new_total}; {active_out} copy/copies are currently loaned out."}
            ), 409

        new_available = new_total - active_out

        pub_year = book["publication_year"]
        if "publication_year" in data:
            raw_year = data.get("publication_year")
            if raw_year in (None, ""):
                pub_year = None
            else:
                try:
                    pub_year = int(raw_year)
                except (TypeError, ValueError):
                    return jsonify({"error": "Publication year must be an integer."}), 400

        is_archived = int(bool(data.get("is_archived", book["is_archived"])))
        if is_archived and active_out > 0:
            return jsonify({"error": f"Cannot archive book while {active_out} active loan(s) exist."}), 409

        conn.execute(
            """
            UPDATE books
            SET title = ?, author = ?, isbn = ?, category = ?, shelf_code = ?,
                publication_year = ?, publisher = ?, description = ?,
                total_copies = ?, available_copies = ?, is_archived = ?
            WHERE id = ?
            """,
            (title, author, isbn, category, shelf_code, pub_year, publisher, description, new_total, new_available, is_archived, book_id),
        )
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "BOOK_UPDATED",
            "book",
            book_id,
            f"Updated '{title}' (Total: {new_total}, Available: {new_available}, Shelf: {shelf_code})",
        )
        promote_next_hold(conn, book_id, int(g.current_user["id"]), g.current_user["name"])
        return jsonify({"ok": True, "message": "Book updated successfully."})


@app.route("/api/books/<int:book_id>", methods=["DELETE"])
@admin_required
def delete_or_archive_book(book_id: int) -> Any:
    """Delete or archive a book; strictly blocked if active loans exist."""
    mode = (request.args.get("mode") or "auto").strip().lower()
    with transaction() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            return jsonify({"error": "Book not found."}), 404

        active_loans = conn.execute(
            "SELECT COUNT(*) FROM loans WHERE book_id = ? AND status IN ('active', 'overdue')",
            (book_id,),
        ).fetchone()[0]
        if int(active_loans) > 0:
            return jsonify(
                {"error": f"Cannot delete or archive '{book['title']}' while {active_loans} active/overdue loan(s) exist."}
            ), 409

        total_loans = conn.execute("SELECT COUNT(*) FROM loans WHERE book_id = ?", (book_id,)).fetchone()[0]

        if mode == "archive" or int(total_loans) > 0:
            conn.execute("UPDATE books SET is_archived = 1 WHERE id = ?", (book_id,))
            conn.execute(
                "UPDATE reservations SET status = 'cancelled' WHERE book_id = ? AND status IN ('waiting', 'ready')",
                (book_id,),
            )
            log_audit(
                conn,
                int(g.current_user["id"]),
                g.current_user["name"],
                "BOOK_ARCHIVED",
                "book",
                book_id,
                f"Archived '{book['title']}' (preserved historical circulation records)",
            )
            return jsonify({"ok": True, "action": "archived", "message": f"'{book['title']}' archived."})

        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "BOOK_DELETED",
            "book",
            book_id,
            f"Deleted '{book['title']}' (ISBN {book['isbn']})",
        )
        return jsonify({"ok": True, "action": "deleted", "message": f"'{book['title']}' permanently deleted."})


# ---------------------------------------------------------------------------
# Circulation Routes (Issue, Return, Renew, List)
# ---------------------------------------------------------------------------


@app.route("/api/loans", methods=["GET"])
@login_required
def list_loans() -> Any:
    """List loans (all for Admin, own loans for Member)."""
    status_filter = (request.args.get("status") or "all").strip().lower()
    q = (request.args.get("q") or "").strip()
    user_id_param = request.args.get("user_id", type=int)

    with transaction() as conn:
        sync_overdue_loans(conn)

        where_clauses = []
        params: list[Any] = []

        if g.current_user["role"] != "admin":
            where_clauses.append("l.user_id = ?")
            params.append(int(g.current_user["id"]))
        elif user_id_param:
            where_clauses.append("l.user_id = ?")
            params.append(user_id_param)

        if status_filter in ("active", "overdue", "returned"):
            where_clauses.append("l.status = ?")
            params.append(status_filter)
        elif status_filter == "open":
            where_clauses.append("l.status IN ('active', 'overdue')")

        if q:
            like = f"%{q}%"
            where_clauses.append("(b.title LIKE ? OR b.isbn LIKE ? OR u.name LIKE ? OR u.member_code LIKE ?)")
            params.extend([like, like, like, like])

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        rows = conn.execute(
            f"""
            SELECT l.*,
                   b.title AS book_title, b.author AS book_author, b.isbn AS book_isbn, b.shelf_code AS book_shelf,
                   u.name AS member_name, u.email AS member_email, u.member_code AS member_code,
                   f.id AS fine_id, f.amount AS fine_amount, f.paid_amount AS fine_paid, f.status AS fine_status,
                   (SELECT COUNT(*) FROM reservations r WHERE r.book_id = l.book_id AND r.status IN ('waiting', 'ready')) AS book_hold_count
            FROM loans l
            JOIN books b ON b.id = l.book_id
            JOIN users u ON u.id = l.user_id
            LEFT JOIN fines f ON f.loan_id = l.id
            {where_sql}
            ORDER BY CASE l.status WHEN 'overdue' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, l.due_at ASC, l.id DESC
            """,
            params,
        ).fetchall()

        now = utc_now()
        loans_out = []
        for r in rows:
            overdue_days = 0
            days_remaining = 0
            accrued_fine = 0.0
            if r["status"] in ("active", "overdue"):
                overdue_days = compute_overdue_days(r["due_at"], now)
                due_dt = parse_iso(r["due_at"])
                if due_dt:
                    days_remaining = (due_dt.date() - now.date()).days
                accrued_fine = round(overdue_days * FINE_PER_DAY, 2)
            loans_out.append(
                {
                    "id": int(r["id"]),
                    "user_id": int(r["user_id"]),
                    "member_name": r["member_name"],
                    "member_email": r["member_email"],
                    "member_code": r["member_code"],
                    "book_id": int(r["book_id"]),
                    "book_title": r["book_title"],
                    "book_author": r["book_author"],
                    "book_isbn": r["book_isbn"],
                    "book_shelf": r["book_shelf"],
                    "issued_at": r["issued_at"],
                    "due_at": r["due_at"],
                    "returned_at": r["returned_at"],
                    "renew_count": int(r["renew_count"]),
                    "max_renewals": MAX_RENEWALS,
                    "status": r["status"],
                    "overdue_days": overdue_days,
                    "days_remaining": days_remaining,
                    "accrued_fine": accrued_fine,
                    "fine_id": int(r["fine_id"]) if r["fine_id"] else None,
                    "fine_amount": float(r["fine_amount"]) if r["fine_amount"] is not None else 0.0,
                    "fine_paid": float(r["fine_paid"]) if r["fine_paid"] is not None else 0.0,
                    "fine_status": r["fine_status"],
                    "has_holds_blocking_renew": int(r["book_hold_count"]) > 0,
                    "notes": r["notes"],
                }
            )
        return jsonify({"loans": loans_out})


@app.route("/api/loans/issue", methods=["POST"])
@login_required
def issue_loan() -> Any:
    """Issue a book to a member (Admin can issue to any member; Member can self-checkout)."""
    data = request.get_json(silent=True) or {}
    book_id = data.get("book_id")
    target_user_id = data.get("user_id") or int(g.current_user["id"])
    notes = (data.get("notes") or "").strip()

    if not book_id:
        return jsonify({"error": "Book ID is required."}), 400
    try:
        book_id = int(book_id)
        target_user_id = int(target_user_id)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid book or user ID."}), 400

    if g.current_user["role"] != "admin" and target_user_id != int(g.current_user["id"]):
        return jsonify({"error": "Members can only borrow books for their own account."}), 403

    with transaction() as conn:
        sync_overdue_loans(conn)
        member = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
        if not member:
            return jsonify({"error": "Member not found."}), 404

        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book or int(book["is_archived"]) == 1:
            return jsonify({"error": "Book not found or archived."}), 404

        unpaid_fines, suspended = recalculate_user_suspension(
            conn, target_user_id, int(g.current_user["id"]), g.current_user["name"]
        )
        if suspended or bool(member["is_suspended"]):
            return jsonify(
                {
                    "error": f"Borrowing suspended for {member['name']}: unpaid fines ({CURRENCY_SYMBOL}{unpaid_fines:.2f}) exceed {CURRENCY_SYMBOL}{SUSPENSION_THRESHOLD:.2f}."
                }
            ), 403

        existing_loan = conn.execute(
            "SELECT id FROM loans WHERE user_id = ? AND book_id = ? AND status IN ('active', 'overdue')",
            (target_user_id, book_id),
        ).fetchone()
        if existing_loan:
            return jsonify({"error": f"{member['name']} already has an active loan for '{book['title']}'."}), 409

        open_loans_count = conn.execute(
            "SELECT COUNT(*) FROM loans WHERE user_id = ? AND status IN ('active', 'overdue')",
            (target_user_id,),
        ).fetchone()[0]
        if int(open_loans_count) >= MAX_ACTIVE_LOANS:
            return jsonify(
                {"error": f"Lending limit reached: {member['name']} already has {open_loans_count}/{MAX_ACTIVE_LOANS} active loans."}
            ), 409

        ready_res = conn.execute(
            """
            SELECT id FROM reservations
            WHERE user_id = ? AND book_id = ? AND status = 'ready'
            ORDER BY created_at ASC LIMIT 1
            """,
            (target_user_id, book_id),
        ).fetchone()

        ready_count = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE book_id = ? AND status = 'ready'",
            (book_id,),
        ).fetchone()[0]
        avail = int(book["available_copies"])

        if ready_res:
            if avail <= 0:
                return jsonify({"error": "Copy inventory mismatch; no physical copies available."}), 409
            conn.execute(
                "UPDATE reservations SET status = 'fulfilled', fulfilled_at = ? WHERE id = ?",
                (iso_str(utc_now()), ready_res["id"]),
            )
        else:
            effective_avail = avail - int(ready_count)
            if effective_avail <= 0:
                return jsonify(
                    {"error": f"No freely available copies of '{book['title']}'. Place a hold in the reservation queue instead."}
                ), 409

        now = utc_now()
        due = now + timedelta(days=LOAN_PERIOD_DAYS)

        conn.execute(
            "UPDATE books SET available_copies = available_copies - 1 WHERE id = ?",
            (book_id,),
        )
        cur = conn.execute(
            """
            INSERT INTO loans (user_id, book_id, issued_by, issued_at, due_at, renew_count, status, notes)
            VALUES (?, ?, ?, ?, ?, 0, 'active', ?)
            """,
            (target_user_id, book_id, int(g.current_user["id"]), iso_str(now), iso_str(due), notes),
        )
        loan_id = int(cur.lastrowid)
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "LOAN_ISSUED",
            "loan",
            loan_id,
            f"Issued '{book['title']}' to {member['name']} ({member['member_code']}), due {due.strftime('%Y-%m-%d')}",
        )
        return (
            jsonify(
                {
                    "id": loan_id,
                    "due_at": iso_str(due),
                    "message": f"Issued '{book['title']}' to {member['name']}. Due {due.strftime('%b %d, %Y')}.",
                }
            ),
            201,
        )


@app.route("/api/loans/<int:loan_id>/return", methods=["POST"])
@login_required
def return_loan(loan_id: int) -> Any:
    """Return a borrowed book, compute overdue fines automatically, and promote FIFO holds."""
    with transaction() as conn:
        loan = conn.execute(
            """
            SELECT l.*, b.title AS book_title, u.name AS member_name, u.member_code
            FROM loans l
            JOIN books b ON b.id = l.book_id
            JOIN users u ON u.id = l.user_id
            WHERE l.id = ?
            """,
            (loan_id,),
        ).fetchone()
        if not loan:
            return jsonify({"error": "Loan record not found."}), 404

        if g.current_user["role"] != "admin" and int(loan["user_id"]) != int(g.current_user["id"]):
            return jsonify({"error": "You can only return your own loans."}), 403

        if loan["status"] == "returned":
            return jsonify({"error": "This loan has already been returned."}), 409

        now = utc_now()
        overdue_days = compute_overdue_days(loan["due_at"], now)
        fine_created = None

        conn.execute(
            "UPDATE loans SET status = 'returned', returned_at = ? WHERE id = ?",
            (iso_str(now), loan_id),
        )
        conn.execute(
            "UPDATE books SET available_copies = MIN(total_copies, available_copies + 1) WHERE id = ?",
            (loan["book_id"],),
        )

        if overdue_days > 0:
            fine_amount = round(overdue_days * FINE_PER_DAY, 2)
            reason = f"Overdue by {overdue_days} day(s) for '{loan['book_title']}'"
            fcur = conn.execute(
                """
                INSERT INTO fines (loan_id, user_id, amount, paid_amount, status, reason, created_at)
                VALUES (?, ?, ?, 0.0, 'unpaid', ?, ?)
                """,
                (loan_id, loan["user_id"], fine_amount, reason, iso_str(now)),
            )
            fine_id = int(fcur.lastrowid)
            unpaid_total, is_suspended = recalculate_user_suspension(
                conn, int(loan["user_id"]), int(g.current_user["id"]), g.current_user["name"]
            )
            log_audit(
                conn,
                int(g.current_user["id"]),
                g.current_user["name"],
                "FINE_ASSESSED",
                "fine",
                fine_id,
                f"Assessed {CURRENCY_SYMBOL}{fine_amount:.2f} fine on {loan['member_name']} ({overdue_days} overdue day(s))",
            )
            fine_created = {
                "id": fine_id,
                "amount": fine_amount,
                "overdue_days": overdue_days,
                "unpaid_total": unpaid_total,
                "user_suspended": is_suspended,
            }

        assigned_hold = promote_next_hold(conn, int(loan["book_id"]), int(g.current_user["id"]), g.current_user["name"])

        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "LOAN_RETURNED",
            "loan",
            loan_id,
            f"Returned '{loan['book_title']}' from {loan['member_name']}"
            + (f" (Overdue {overdue_days}d, Fine {CURRENCY_SYMBOL}{fine_created['amount']:.2f})" if fine_created else " (On time)"),
        )

        return jsonify(
            {
                "ok": True,
                "loan_id": loan_id,
                "overdue_days": overdue_days,
                "fine_created": fine_created,
                "assigned_hold": assigned_hold,
                "message": (
                    f"Returned '{loan['book_title']}'. Overdue fine of {CURRENCY_SYMBOL}{fine_created['amount']:.2f} assessed."
                    if fine_created
                    else f"Returned '{loan['book_title']}' on time."
                ),
            }
        )


@app.route("/api/loans/<int:loan_id>/renew", methods=["POST"])
@login_required
def renew_loan(loan_id: int) -> Any:
    """Renew an active loan for another 14 days if eligible and no holds exist."""
    with transaction() as conn:
        sync_overdue_loans(conn)
        loan = conn.execute(
            """
            SELECT l.*, b.title AS book_title, u.name AS member_name, u.is_suspended
            FROM loans l
            JOIN books b ON b.id = l.book_id
            JOIN users u ON u.id = l.user_id
            WHERE l.id = ?
            """,
            (loan_id,),
        ).fetchone()
        if not loan:
            return jsonify({"error": "Loan record not found."}), 404

        if g.current_user["role"] != "admin" and int(loan["user_id"]) != int(g.current_user["id"]):
            return jsonify({"error": "You can only renew your own loans."}), 403

        if loan["status"] == "returned":
            return jsonify({"error": "Returned loans cannot be renewed."}), 409

        if loan["status"] == "overdue" or compute_overdue_days(loan["due_at"]) > 0:
            return jsonify({"error": "Overdue loans cannot be renewed. Please return the book and settle any fine."}), 409

        if int(loan["renew_count"]) >= MAX_RENEWALS:
            return jsonify({"error": f"Maximum renewal limit ({MAX_RENEWALS}) already reached for this loan."}), 409

        unpaid_fines, suspended = recalculate_user_suspension(
            conn, int(loan["user_id"]), int(g.current_user["id"]), g.current_user["name"]
        )
        if suspended or bool(loan["is_suspended"]):
            return jsonify(
                {"error": f"Renewal blocked: unpaid fines ({CURRENCY_SYMBOL}{unpaid_fines:.2f}) exceed {CURRENCY_SYMBOL}{SUSPENSION_THRESHOLD:.2f}."}
            ), 403

        blocking_holds = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE book_id = ? AND status IN ('waiting', 'ready') AND user_id != ?",
            (loan["book_id"], loan["user_id"]),
        ).fetchone()[0]
        if int(blocking_holds) > 0:
            return jsonify({"error": "Renewal blocked: another member is waiting in the hold queue for this title."}), 409

        current_due = parse_iso(loan["due_at"]) or utc_now()
        new_due = max(utc_now(), current_due) + timedelta(days=LOAN_PERIOD_DAYS)
        conn.execute(
            "UPDATE loans SET due_at = ?, renew_count = renew_count + 1, status = 'active' WHERE id = ?",
            (iso_str(new_due), loan_id),
        )
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "LOAN_RENEWED",
            "loan",
            loan_id,
            f"Renewed '{loan['book_title']}' for {loan['member_name']}; new due date {new_due.strftime('%Y-%m-%d')}",
        )
        return jsonify(
            {
                "ok": True,
                "new_due_at": iso_str(new_due),
                "message": f"Renewed '{loan['book_title']}'. New due date: {new_due.strftime('%b %d, %Y')}.",
            }
        )


# ---------------------------------------------------------------------------
# Hold / Reservation Queue Routes
# ---------------------------------------------------------------------------


@app.route("/api/reservations", methods=["GET"])
@login_required
def list_reservations() -> Any:
    """List hold queue reservations with live FIFO positions."""
    conn = get_connection()
    try:
        where_sql = "" if g.current_user["role"] == "admin" else "WHERE r.user_id = ?"
        params = [] if g.current_user["role"] == "admin" else [int(g.current_user["id"])]

        rows = conn.execute(
            f"""
            SELECT r.*, b.title AS book_title, b.author AS book_author, b.isbn AS book_isbn, b.shelf_code AS book_shelf,
                   u.name AS member_name, u.email AS member_email, u.member_code
            FROM reservations r
            JOIN books b ON b.id = r.book_id
            JOIN users u ON u.id = r.user_id
            {where_sql}
            ORDER BY CASE r.status WHEN 'ready' THEN 0 WHEN 'waiting' THEN 1 ELSE 2 END, r.created_at ASC, r.id ASC
            """,
            params,
        ).fetchall()

        items = []
        for r in rows:
            queue_pos = None
            if r["status"] == "waiting":
                queue_pos = conn.execute(
                    """
                    SELECT COUNT(*) FROM reservations
                    WHERE book_id = ? AND status = 'waiting'
                      AND (created_at < ? OR (created_at = ? AND id <= ?))
                    """,
                    (r["book_id"], r["created_at"], r["created_at"], r["id"]),
                ).fetchone()[0]
            items.append(
                {
                    "id": int(r["id"]),
                    "user_id": int(r["user_id"]),
                    "member_name": r["member_name"],
                    "member_email": r["member_email"],
                    "member_code": r["member_code"],
                    "book_id": int(r["book_id"]),
                    "book_title": r["book_title"],
                    "book_author": r["book_author"],
                    "book_isbn": r["book_isbn"],
                    "book_shelf": r["book_shelf"],
                    "status": r["status"],
                    "queue_position": int(queue_pos) if queue_pos is not None else None,
                    "created_at": r["created_at"],
                    "notified_at": r["notified_at"],
                    "expires_at": r["expires_at"],
                    "fulfilled_at": r["fulfilled_at"],
                }
            )
        return jsonify({"reservations": items})
    finally:
        conn.close()


@app.route("/api/reservations", methods=["POST"])
@login_required
def create_reservation() -> Any:
    """Place a hold on an unavailable book."""
    data = request.get_json(silent=True) or {}
    book_id = data.get("book_id")
    target_user_id = data.get("user_id") or int(g.current_user["id"])

    if not book_id:
        return jsonify({"error": "Book ID is required."}), 400
    try:
        book_id = int(book_id)
        target_user_id = int(target_user_id)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid book or user ID."}), 400

    if g.current_user["role"] != "admin" and target_user_id != int(g.current_user["id"]):
        return jsonify({"error": "You can only place holds for your own account."}), 403

    with transaction() as conn:
        member = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
        if not member:
            return jsonify({"error": "Member not found."}), 404

        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book or int(book["is_archived"]) == 1:
            return jsonify({"error": "Book not found or archived."}), 404

        unpaid_fines, suspended = recalculate_user_suspension(
            conn, target_user_id, int(g.current_user["id"]), g.current_user["name"]
        )
        if suspended or bool(member["is_suspended"]):
            return jsonify(
                {"error": f"Holds blocked: unpaid fines ({CURRENCY_SYMBOL}{unpaid_fines:.2f}) exceed {CURRENCY_SYMBOL}{SUSPENSION_THRESHOLD:.2f}."}
            ), 403

        ready_count = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE book_id = ? AND status = 'ready'",
            (book_id,),
        ).fetchone()[0]
        effective_avail = int(book["available_copies"]) - int(ready_count)
        if effective_avail > 0:
            return jsonify({"error": "Copies are currently available; please borrow the book directly instead of placing a hold."}), 409

        has_loan = conn.execute(
            "SELECT id FROM loans WHERE user_id = ? AND book_id = ? AND status IN ('active', 'overdue')",
            (target_user_id, book_id),
        ).fetchone()
        if has_loan:
            return jsonify({"error": "You already have an active loan for this title."}), 409

        existing_hold = conn.execute(
            "SELECT id, status FROM reservations WHERE user_id = ? AND book_id = ? AND status IN ('waiting', 'ready')",
            (target_user_id, book_id),
        ).fetchone()
        if existing_hold:
            return jsonify({"error": "You already have an active hold on this title."}), 409

        now_iso = iso_str(utc_now())
        cur = conn.execute(
            "INSERT INTO reservations (user_id, book_id, status, created_at) VALUES (?, ?, 'waiting', ?)",
            (target_user_id, book_id, now_iso),
        )
        res_id = int(cur.lastrowid)
        queue_pos = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE book_id = ? AND status = 'waiting'",
            (book_id,),
        ).fetchone()[0]

        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "HOLD_PLACED",
            "reservation",
            res_id,
            f"{member['name']} joined hold queue (#{queue_pos}) for '{book['title']}'",
        )
        return (
            jsonify(
                {
                    "id": res_id,
                    "queue_position": int(queue_pos),
                    "message": f"Hold placed for '{book['title']}' (Queue position #{queue_pos}).",
                }
            ),
            201,
        )


@app.route("/api/reservations/<int:res_id>", methods=["DELETE"])
@login_required
def cancel_reservation(res_id: int) -> Any:
    """Cancel a hold reservation and promote the next waiting member if needed."""
    with transaction() as conn:
        res = conn.execute(
            """
            SELECT r.*, b.title AS book_title, u.name AS member_name
            FROM reservations r
            JOIN books b ON b.id = r.book_id
            JOIN users u ON u.id = r.user_id
            WHERE r.id = ?
            """,
            (res_id,),
        ).fetchone()
        if not res:
            return jsonify({"error": "Reservation not found."}), 404

        if g.current_user["role"] != "admin" and int(res["user_id"]) != int(g.current_user["id"]):
            return jsonify({"error": "You can only cancel your own holds."}), 403

        if res["status"] not in ("waiting", "ready"):
            return jsonify({"error": f"Cannot cancel a reservation with status '{res['status']}'."}), 409

        was_ready = res["status"] == "ready"
        conn.execute("UPDATE reservations SET status = 'cancelled' WHERE id = ?", (res_id,))
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "HOLD_CANCELLED",
            "reservation",
            res_id,
            f"Cancelled hold for '{res['book_title']}' ({res['member_name']})",
        )

        promoted = None
        if was_ready:
            promoted = promote_next_hold(conn, int(res["book_id"]), int(g.current_user["id"]), g.current_user["name"])

        return jsonify({"ok": True, "promoted_hold": promoted, "message": f"Hold on '{res['book_title']}' cancelled."})


# ---------------------------------------------------------------------------
# Fines & Penalty Ledger Routes
# ---------------------------------------------------------------------------


@app.route("/api/fines", methods=["GET"])
@login_required
def list_fines() -> Any:
    """List fines (all for Admin, own fines for Member)."""
    status_filter = (request.args.get("status") or "all").strip().lower()
    conn = get_connection()
    try:
        where_clauses = []
        params: list[Any] = []

        if g.current_user["role"] != "admin":
            where_clauses.append("f.user_id = ?")
            params.append(int(g.current_user["id"]))
        if status_filter in ("unpaid", "partial", "paid", "waived"):
            where_clauses.append("f.status = ?")
            params.append(status_filter)

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        rows = conn.execute(
            f"""
            SELECT f.*, u.name AS member_name, u.email AS member_email, u.member_code,
                   b.title AS book_title, l.due_at, l.returned_at
            FROM fines f
            JOIN users u ON u.id = f.user_id
            JOIN loans l ON l.id = f.loan_id
            JOIN books b ON b.id = l.book_id
            {where_sql}
            ORDER BY CASE f.status WHEN 'unpaid' THEN 0 WHEN 'partial' THEN 1 ELSE 2 END, f.created_at DESC
            """,
            params,
        ).fetchall()

        items = [
            {
                "id": int(r["id"]),
                "loan_id": int(r["loan_id"]),
                "user_id": int(r["user_id"]),
                "member_name": r["member_name"],
                "member_email": r["member_email"],
                "member_code": r["member_code"],
                "book_title": r["book_title"],
                "amount": float(r["amount"]),
                "paid_amount": float(r["paid_amount"]),
                "remaining_amount": round(float(r["amount"]) - float(r["paid_amount"]), 2),
                "status": r["status"],
                "reason": r["reason"],
                "created_at": r["created_at"],
                "resolved_at": r["resolved_at"],
            }
            for r in rows
        ]
        return jsonify({"fines": items})
    finally:
        conn.close()


@app.route("/api/fines/<int:fine_id>/pay", methods=["POST"])
@admin_required
def pay_fine(fine_id: int) -> Any:
    """Record a full or partial payment against a fine."""
    data = request.get_json(silent=True) or {}
    with transaction() as conn:
        fine = conn.execute(
            """
            SELECT f.*, u.name AS member_name
            FROM fines f
            JOIN users u ON u.id = f.user_id
            WHERE f.id = ?
            """,
            (fine_id,),
        ).fetchone()
        if not fine:
            return jsonify({"error": "Fine record not found."}), 404
        if fine["status"] in ("paid", "waived"):
            return jsonify({"error": f"Fine is already {fine['status']}."}), 409

        remaining = round(float(fine["amount"]) - float(fine["paid_amount"]), 2)
        pay_amount = data.get("amount")
        if pay_amount is None:
            pay_amount = remaining
        else:
            try:
                pay_amount = round(float(pay_amount), 2)
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid payment amount."}), 400

        if pay_amount <= 0 or pay_amount > remaining:
            return jsonify({"error": f"Payment must be between {CURRENCY_SYMBOL}0.01 and {CURRENCY_SYMBOL}{remaining:.2f}."}), 400

        new_paid = round(float(fine["paid_amount"]) + pay_amount, 2)
        is_settled = new_paid >= float(fine["amount"])
        new_status = "paid" if is_settled else "partial"
        now_iso = iso_str(utc_now())

        conn.execute(
            """
            UPDATE fines
            SET paid_amount = ?, status = ?, resolved_at = ?, resolved_by = ?
            WHERE id = ?
            """,
            (new_paid, new_status, now_iso if is_settled else None, int(g.current_user["id"]) if is_settled else None, fine_id),
        )
        unpaid_total, is_suspended = recalculate_user_suspension(
            conn, int(fine["user_id"]), int(g.current_user["id"]), g.current_user["name"]
        )
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "FINE_PAID",
            "fine",
            fine_id,
            f"Recorded {CURRENCY_SYMBOL}{pay_amount:.2f} payment from {fine['member_name']} (status: {new_status})",
        )
        return jsonify(
            {
                "ok": True,
                "status": new_status,
                "unpaid_total": unpaid_total,
                "user_suspended": is_suspended,
                "message": f"Recorded payment of {CURRENCY_SYMBOL}{pay_amount:.2f} ({new_status}).",
            }
        )


@app.route("/api/fines/<int:fine_id>/waive", methods=["POST"])
@admin_required
def waive_fine(fine_id: int) -> Any:
    """Waive an outstanding fine."""
    with transaction() as conn:
        fine = conn.execute(
            """
            SELECT f.*, u.name AS member_name
            FROM fines f
            JOIN users u ON u.id = f.user_id
            WHERE f.id = ?
            """,
            (fine_id,),
        ).fetchone()
        if not fine:
            return jsonify({"error": "Fine record not found."}), 404
        if fine["status"] in ("paid", "waived"):
            return jsonify({"error": f"Fine is already {fine['status']}."}), 409

        now_iso = iso_str(utc_now())
        conn.execute(
            "UPDATE fines SET status = 'waived', resolved_at = ?, resolved_by = ? WHERE id = ?",
            (now_iso, int(g.current_user["id"]), fine_id),
        )
        unpaid_total, is_suspended = recalculate_user_suspension(
            conn, int(fine["user_id"]), int(g.current_user["id"]), g.current_user["name"]
        )
        log_audit(
            conn,
            int(g.current_user["id"]),
            g.current_user["name"],
            "FINE_WAIVED",
            "fine",
            fine_id,
            f"Waived {CURRENCY_SYMBOL}{float(fine['amount']) - float(fine['paid_amount']):.2f} fine for {fine['member_name']}",
        )
        return jsonify(
            {
                "ok": True,
                "unpaid_total": unpaid_total,
                "user_suspended": is_suspended,
                "message": f"Fine waived for {fine['member_name']}.",
            }
        )


# ---------------------------------------------------------------------------
# Members, Analytics, Audit Logs & Member Portal Routes
# ---------------------------------------------------------------------------


@app.route("/api/members", methods=["GET"])
@admin_required
def list_members() -> Any:
    """List library members with active loan and fine summaries."""
    conn = get_connection()
    try:
        sync_overdue_loans(conn)
        conn.commit()
        rows = conn.execute(
            """
            SELECT u.*,
                   (SELECT COUNT(*) FROM loans l WHERE l.user_id = u.id AND l.status IN ('active', 'overdue')) AS active_loans,
                   (SELECT COUNT(*) FROM loans l WHERE l.user_id = u.id AND l.status = 'overdue') AS overdue_loans,
                   (SELECT COALESCE(SUM(f.amount - f.paid_amount), 0.0) FROM fines f WHERE f.user_id = u.id AND f.status IN ('unpaid', 'partial')) AS unpaid_fines
            FROM users u
            ORDER BY CASE u.role WHEN 'admin' THEN 0 ELSE 1 END, u.name ASC
            """
        ).fetchall()
        members = [
            {
                "id": int(r["id"]),
                "name": r["name"],
                "email": r["email"],
                "role": r["role"],
                "member_code": r["member_code"],
                "department": r["department"],
                "is_suspended": bool(r["is_suspended"]),
                "active_loans": int(r["active_loans"]),
                "overdue_loans": int(r["overdue_loans"]),
                "unpaid_fines": round(float(r["unpaid_fines"]), 2),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
        return jsonify({"members": members})
    finally:
        conn.close()


@app.route("/api/member/dashboard", methods=["GET"])
@login_required
def member_dashboard() -> Any:
    """Return personalized self-service data for My Bookshelf."""
    uid = int(g.current_user["id"])
    with transaction() as conn:
        sync_overdue_loans(conn)
        user_row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        profile = serialize_user(conn, user_row)

        loan_rows = conn.execute(
            """
            SELECT l.*, b.title AS book_title, b.author AS book_author, b.isbn AS book_isbn, b.shelf_code AS book_shelf,
                   f.amount AS fine_amount, f.paid_amount AS fine_paid, f.status AS fine_status,
                   (SELECT COUNT(*) FROM reservations r WHERE r.book_id = l.book_id AND r.status IN ('waiting', 'ready') AND r.user_id != l.user_id) AS other_holds
            FROM loans l
            JOIN books b ON b.id = l.book_id
            LEFT JOIN fines f ON f.loan_id = l.id
            WHERE l.user_id = ?
            ORDER BY CASE l.status WHEN 'overdue' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, l.due_at ASC
            """,
            (uid,),
        ).fetchall()

        now = utc_now()
        active_loans = []
        history_loans = []
        for r in loan_rows:
            due_dt = parse_iso(r["due_at"])
            days_remaining = (due_dt.date() - now.date()).days if due_dt else 0
            overdue_days = compute_overdue_days(r["due_at"], now) if r["status"] != "returned" else 0
            entry = {
                "id": int(r["id"]),
                "book_id": int(r["book_id"]),
                "book_title": r["book_title"],
                "book_author": r["book_author"],
                "book_isbn": r["book_isbn"],
                "book_shelf": r["book_shelf"],
                "issued_at": r["issued_at"],
                "due_at": r["due_at"],
                "returned_at": r["returned_at"],
                "renew_count": int(r["renew_count"]),
                "max_renewals": MAX_RENEWALS,
                "status": r["status"],
                "days_remaining": days_remaining,
                "overdue_days": overdue_days,
                "estimated_fine": round(overdue_days * FINE_PER_DAY, 2),
                "fine_amount": float(r["fine_amount"]) if r["fine_amount"] is not None else 0.0,
                "fine_status": r["fine_status"],
                "can_renew": (
                    r["status"] == "active"
                    and overdue_days == 0
                    and int(r["renew_count"]) < MAX_RENEWALS
                    and int(r["other_holds"]) == 0
                    and not profile["is_suspended"]
                ),
                "renew_blocked_reason": (
                    "Overdue loans cannot be renewed"
                    if overdue_days > 0
                    else "Maximum renewals reached"
                    if int(r["renew_count"]) >= MAX_RENEWALS
                    else "Another member is waiting in the hold queue"
                    if int(r["other_holds"]) > 0
                    else "Borrowing suspended due to unpaid fines"
                    if profile["is_suspended"]
                    else None
                ),
            }
            if r["status"] in ("active", "overdue"):
                active_loans.append(entry)
            else:
                history_loans.append(entry)

        hold_rows = conn.execute(
            """
            SELECT r.*, b.title AS book_title, b.author AS book_author, b.isbn AS book_isbn, b.shelf_code AS book_shelf
            FROM reservations r
            JOIN books b ON b.id = r.book_id
            WHERE r.user_id = ? AND r.status IN ('waiting', 'ready')
            ORDER BY CASE r.status WHEN 'ready' THEN 0 ELSE 1 END, r.created_at ASC
            """,
            (uid,),
        ).fetchall()

        holds = []
        for h in hold_rows:
            pos = None
            if h["status"] == "waiting":
                pos = conn.execute(
                    """
                    SELECT COUNT(*) FROM reservations
                    WHERE book_id = ? AND status = 'waiting'
                      AND (created_at < ? OR (created_at = ? AND id <= ?))
                    """,
                    (h["book_id"], h["created_at"], h["created_at"], h["id"]),
                ).fetchone()[0]
            holds.append(
                {
                    "id": int(h["id"]),
                    "book_id": int(h["book_id"]),
                    "book_title": h["book_title"],
                    "book_author": h["book_author"],
                    "book_isbn": h["book_isbn"],
                    "book_shelf": h["book_shelf"],
                    "status": h["status"],
                    "queue_position": int(pos) if pos is not None else None,
                    "created_at": h["created_at"],
                    "notified_at": h["notified_at"],
                    "expires_at": h["expires_at"],
                }
            )

        fine_rows = conn.execute(
            """
            SELECT f.*, b.title AS book_title
            FROM fines f
            JOIN loans l ON l.id = f.loan_id
            JOIN books b ON b.id = l.book_id
            WHERE f.user_id = ?
            ORDER BY f.created_at DESC
            """,
            (uid,),
        ).fetchall()
        fines = [
            {
                "id": int(f["id"]),
                "book_title": f["book_title"],
                "amount": float(f["amount"]),
                "paid_amount": float(f["paid_amount"]),
                "remaining_amount": round(float(f["amount"]) - float(f["paid_amount"]), 2),
                "status": f["status"],
                "reason": f["reason"],
                "created_at": f["created_at"],
            }
            for f in fine_rows
        ]

        return jsonify(
            {
                "profile": profile,
                "active_loans": active_loans,
                "holds": holds,
                "history": history_loans,
                "fines": fines,
                "rules": get_lending_rules(),
            }
        )


@app.route("/api/analytics", methods=["GET"])
@admin_required
def admin_analytics() -> Any:
    """Return KPI metrics, chart datasets, and recent audit logs for Admin Dashboard."""
    with transaction() as conn:
        sync_overdue_loans(conn)

        kpis_book = conn.execute(
            """
            SELECT COUNT(*) AS total_titles,
                   COALESCE(SUM(total_copies), 0) AS total_copies,
                   COALESCE(SUM(available_copies), 0) AS available_copies
            FROM books
            WHERE is_archived = 0
            """
        ).fetchone()

        active_loans = conn.execute("SELECT COUNT(*) FROM loans WHERE status = 'active'").fetchone()[0]
        overdue_loans = conn.execute("SELECT COUNT(*) FROM loans WHERE status = 'overdue'").fetchone()[0]
        active_holds = conn.execute("SELECT COUNT(*) FROM reservations WHERE status IN ('waiting', 'ready')").fetchone()[0]
        total_members = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'member'").fetchone()[0]
        suspended_members = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'member' AND is_suspended = 1").fetchone()[0]

        fine_stats = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN status IN ('paid', 'partial') THEN paid_amount ELSE 0 END), 0.0) AS collected,
                   COALESCE(SUM(CASE WHEN status IN ('unpaid', 'partial') THEN (amount - paid_amount) ELSE 0 END), 0.0) AS pending
            FROM fines
            """
        ).fetchone()

        top_categories = conn.execute(
            """
            SELECT b.category, COUNT(l.id) AS borrow_count
            FROM loans l
            JOIN books b ON b.id = l.book_id
            GROUP BY b.category
            ORDER BY borrow_count DESC, b.category ASC
            LIMIT 6
            """
        ).fetchall()

        # Monthly circulation for the last 6 months (inclusive of current month)
        now = utc_now()
        months_list: list[str] = []
        y, m = now.year, now.month
        for _ in range(6):
            months_list.append(f"{y:04d}-{m:02d}")
            m -= 1
            if m == 0:
                m = 12
                y -= 1
        months_list.reverse()

        issued_by_month = dict(
            conn.execute(
                """
                SELECT substr(issued_at, 1, 7) AS ym, COUNT(*) AS cnt
                FROM loans
                GROUP BY ym
                """
            ).fetchall()
        )
        returned_by_month = dict(
            conn.execute(
                """
                SELECT substr(returned_at, 1, 7) AS ym, COUNT(*) AS cnt
                FROM loans
                WHERE returned_at IS NOT NULL
                GROUP BY ym
                """
            ).fetchall()
        )

        monthly_circulation = [
            {
                "month": ym,
                "issued": int(issued_by_month.get(ym, 0)),
                "returned": int(returned_by_month.get(ym, 0)),
            }
            for ym in months_list
        ]

        audits = conn.execute(
            "SELECT * FROM audit_logs ORDER BY created_at DESC, id DESC LIMIT 25"
        ).fetchall()

        return jsonify(
            {
                "kpis": {
                    "total_titles": int(kpis_book["total_titles"]),
                    "total_copies": int(kpis_book["total_copies"]),
                    "available_copies": int(kpis_book["available_copies"]),
                    "active_loans": int(active_loans),
                    "overdue_loans": int(overdue_loans),
                    "open_loans": int(active_loans) + int(overdue_loans),
                    "active_holds": int(active_holds),
                    "collected_fines": round(float(fine_stats["collected"]), 2),
                    "pending_fines": round(float(fine_stats["pending"]), 2),
                    "total_members": int(total_members),
                    "suspended_members": int(suspended_members),
                },
                "top_categories": [
                    {"category": r["category"], "count": int(r["borrow_count"])} for r in top_categories
                ],
                "monthly_circulation": monthly_circulation,
                "audit_logs": [
                    {
                        "id": int(a["id"]),
                        "actor_name": a["actor_name"],
                        "action": a["action"],
                        "entity_type": a["entity_type"],
                        "entity_id": a["entity_id"],
                        "details": a["details"],
                        "created_at": a["created_at"],
                    }
                    for a in audits
                ],
            }
        )


@app.route("/api/audit-logs", methods=["GET"])
@admin_required
def list_audit_logs() -> Any:
    """List recent system audit logs."""
    limit = min(200, max(10, request.args.get("limit", default=50, type=int)))
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
        return jsonify(
            {
                "audit_logs": [
                    {
                        "id": int(a["id"]),
                        "actor_name": a["actor_name"],
                        "action": a["action"],
                        "entity_type": a["entity_type"],
                        "entity_id": a["entity_id"],
                        "details": a["details"],
                        "created_at": a["created_at"],
                    }
                    for a in rows
                ]
            }
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CSV Export Endpoints (Admin)
# ---------------------------------------------------------------------------


def make_csv_response(filename: str, headers: list[str], rows: list[list[Any]]) -> Response:
    """Build a downloadable UTF-8 CSV Response."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/export/books.csv", methods=["GET"])
@admin_required
def export_books_csv() -> Response:
    """Export the catalog inventory as CSV."""
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM books ORDER BY title ASC").fetchall()
        data = [
            [
                r["id"],
                r["title"],
                r["author"],
                r["isbn"],
                r["category"],
                r["shelf_code"],
                r["publication_year"] or "",
                r["publisher"],
                r["total_copies"],
                r["available_copies"],
                "Archived" if r["is_archived"] else "Active",
            ]
            for r in rows
        ]
        log_audit(conn, int(g.current_user["id"]), g.current_user["name"], "CSV_EXPORT", "export", None, "Exported Books Inventory CSV")
        conn.commit()
        return make_csv_response(
            "athena_books_inventory.csv",
            ["ID", "Title", "Author", "ISBN", "Category", "Shelf Code", "Year", "Publisher", "Total Copies", "Available Copies", "Status"],
            data,
        )
    finally:
        conn.close()


@app.route("/api/export/loans.csv", methods=["GET"])
@admin_required
def export_loans_csv() -> Response:
    """Export all circulation loans as CSV."""
    with transaction() as conn:
        sync_overdue_loans(conn)
        rows = conn.execute(
            """
            SELECT l.id, u.member_code, u.name AS member_name, u.email, b.title, b.isbn, b.shelf_code,
                   l.issued_at, l.due_at, l.returned_at, l.renew_count, l.status
            FROM loans l
            JOIN users u ON u.id = l.user_id
            JOIN books b ON b.id = l.book_id
            ORDER BY l.issued_at DESC, l.id DESC
            """
        ).fetchall()
        data = [
            [
                r["id"],
                r["member_code"],
                r["member_name"],
                r["email"],
                r["title"],
                r["isbn"],
                r["shelf_code"],
                r["issued_at"],
                r["due_at"],
                r["returned_at"] or "",
                r["renew_count"],
                r["status"],
            ]
            for r in rows
        ]
        log_audit(conn, int(g.current_user["id"]), g.current_user["name"], "CSV_EXPORT", "export", None, "Exported Circulation Loans CSV")
        return make_csv_response(
            "athena_circulation_loans.csv",
            ["Loan ID", "Member Code", "Member Name", "Email", "Book Title", "ISBN", "Shelf", "Issued At", "Due At", "Returned At", "Renewals", "Status"],
            data,
        )


@app.route("/api/export/overdue.csv", methods=["GET"])
@admin_required
def export_overdue_csv() -> Response:
    """Export overdue loans and accrued fine estimates as CSV."""
    with transaction() as conn:
        sync_overdue_loans(conn)
        rows = conn.execute(
            """
            SELECT l.id, u.member_code, u.name AS member_name, u.email, b.title, b.isbn, b.shelf_code,
                   l.issued_at, l.due_at
            FROM loans l
            JOIN users u ON u.id = l.user_id
            JOIN books b ON b.id = l.book_id
            WHERE l.status = 'overdue'
            ORDER BY l.due_at ASC
            """
        ).fetchall()
        now = utc_now()
        data = []
        for r in rows:
            days = compute_overdue_days(r["due_at"], now)
            est_fine = round(days * FINE_PER_DAY, 2)
            data.append(
                [
                    r["id"],
                    r["member_code"],
                    r["member_name"],
                    r["email"],
                    r["title"],
                    r["isbn"],
                    r["shelf_code"],
                    r["issued_at"],
                    r["due_at"],
                    days,
                    f"{est_fine:.2f}",
                ]
            )
        log_audit(conn, int(g.current_user["id"]), g.current_user["name"], "CSV_EXPORT", "export", None, "Exported Overdue Report CSV")
        return make_csv_response(
            "athena_overdue_report.csv",
            ["Loan ID", "Member Code", "Member Name", "Email", "Book Title", "ISBN", "Shelf", "Issued At", "Due At", "Overdue Days", f"Accrued Fine ({CURRENCY_SYMBOL})"],
            data,
        )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)
