"""
Athena LMS - SQLite Database Layer, Schema Initialization, Transactions & Seeding.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator

from werkzeug.security import generate_password_hash

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "library.db")

# Configurable Lending & Fine Rules
MAX_ACTIVE_LOANS = int(os.environ.get("ATHENA_MAX_ACTIVE_LOANS", "3"))
LOAN_PERIOD_DAYS = int(os.environ.get("ATHENA_LOAN_DAYS", "14"))
MAX_RENEWALS = int(os.environ.get("ATHENA_MAX_RENEWALS", "1"))
FINE_PER_DAY = float(os.environ.get("ATHENA_FINE_PER_DAY", "10.0"))
SUSPENSION_THRESHOLD = float(os.environ.get("ATHENA_SUSPENSION_THRESHOLD", "100.0"))
HOLD_PICKUP_HOURS = int(os.environ.get("ATHENA_HOLD_PICKUP_HOURS", "48"))
CURRENCY_SYMBOL = os.environ.get("ATHENA_CURRENCY_SYMBOL", "₹")


def get_db_path() -> str:
    """Return the configured SQLite database file path."""
    return os.environ.get("DATABASE_PATH", DEFAULT_DB_PATH)


def utc_now() -> datetime:
    """Return current naive UTC datetime truncated to seconds."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def iso_str(dt: datetime) -> str:
    """Format a datetime as ISO-8601 string."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 string stored in SQLite."""
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value[:19], fmt)
        except ValueError:
            continue
    return datetime.fromisoformat(value)


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection with foreign keys and Row factory enabled."""
    target = db_path or get_db_path()
    conn = sqlite3.connect(target, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


@contextmanager
def transaction(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Provide an atomic IMMEDIATE transaction context for safe concurrent writes."""
    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'member')) DEFAULT 'member',
    member_code TEXT NOT NULL UNIQUE,
    department TEXT NOT NULL DEFAULT 'General',
    is_suspended INTEGER NOT NULL DEFAULT 0 CHECK(is_suspended IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    isbn TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    shelf_code TEXT NOT NULL,
    publication_year INTEGER,
    publisher TEXT DEFAULT '',
    description TEXT DEFAULT '',
    total_copies INTEGER NOT NULL CHECK(total_copies >= 0),
    available_copies INTEGER NOT NULL CHECK(available_copies >= 0 AND available_copies <= total_copies),
    is_archived INTEGER NOT NULL DEFAULT 0 CHECK(is_archived IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE RESTRICT,
    issued_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    issued_at TEXT NOT NULL,
    due_at TEXT NOT NULL,
    returned_at TEXT,
    renew_count INTEGER NOT NULL DEFAULT 0 CHECK(renew_count >= 0),
    status TEXT NOT NULL CHECK(status IN ('active', 'returned', 'overdue')) DEFAULT 'active',
    notes TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK(status IN ('waiting', 'ready', 'fulfilled', 'cancelled', 'expired')) DEFAULT 'waiting',
    created_at TEXT NOT NULL,
    notified_at TEXT,
    expires_at TEXT,
    fulfilled_at TEXT
);

CREATE TABLE IF NOT EXISTS fines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id INTEGER NOT NULL UNIQUE REFERENCES loans(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    amount REAL NOT NULL CHECK(amount >= 0),
    paid_amount REAL NOT NULL DEFAULT 0 CHECK(paid_amount >= 0),
    status TEXT NOT NULL CHECK(status IN ('unpaid', 'partial', 'paid', 'waived')) DEFAULT 'unpaid',
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    actor_name TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER,
    details TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_books_title ON books(title);
CREATE INDEX IF NOT EXISTS idx_books_author ON books(author);
CREATE INDEX IF NOT EXISTS idx_books_category ON books(category);
CREATE INDEX IF NOT EXISTS idx_books_shelf ON books(shelf_code);
CREATE INDEX IF NOT EXISTS idx_books_archived ON books(is_archived);
CREATE INDEX IF NOT EXISTS idx_loans_user_status ON loans(user_id, status);
CREATE INDEX IF NOT EXISTS idx_loans_book_status ON loans(book_id, status);
CREATE INDEX IF NOT EXISTS idx_loans_due_at ON loans(due_at);
CREATE INDEX IF NOT EXISTS idx_reservations_book_status ON reservations(book_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_reservations_user_status ON reservations(user_id, status);
CREATE INDEX IF NOT EXISTS idx_fines_user_status ON fines(user_id, status);
CREATE INDEX IF NOT EXISTS idx_audit_created_at ON audit_logs(created_at DESC);
"""


def log_audit(
    conn: sqlite3.Connection,
    actor_id: int | None,
    actor_name: str,
    action: str,
    entity_type: str,
    entity_id: int | None = None,
    details: str = "",
    created_at: str | None = None,
) -> None:
    """Insert an entry into audit_logs inside the active transaction."""
    conn.execute(
        """
        INSERT INTO audit_logs (actor_id, actor_name, action, entity_type, entity_id, details, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (actor_id, actor_name, action, entity_type, entity_id, details, created_at or iso_str(utc_now())),
    )


def recalculate_user_suspension(conn: sqlite3.Connection, user_id: int, actor_id: int | None = None, actor_name: str = "System") -> tuple[float, bool]:
    """Recalculate unpaid fines for a user and update their suspension status."""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(amount - paid_amount), 0.0) AS unpaid_total
        FROM fines
        WHERE user_id = ? AND status IN ('unpaid', 'partial')
        """,
        (user_id,),
    ).fetchone()
    unpaid_total = round(float(row["unpaid_total"]), 2)
    should_suspend = 1 if unpaid_total > SUSPENSION_THRESHOLD else 0

    user = conn.execute("SELECT id, name, is_suspended FROM users WHERE id = ?", (user_id,)).fetchone()
    if user and int(user["is_suspended"]) != should_suspend:
        conn.execute("UPDATE users SET is_suspended = ? WHERE id = ?", (should_suspend, user_id))
        action = "MEMBER_SUSPENDED" if should_suspend else "MEMBER_UNSUSPENDED"
        detail = (
            f"{user['name']} suspended automatically (unpaid fines {CURRENCY_SYMBOL}{unpaid_total:.2f} > {CURRENCY_SYMBOL}{SUSPENSION_THRESHOLD:.2f})"
            if should_suspend
            else f"{user['name']} suspension lifted (unpaid fines {CURRENCY_SYMBOL}{unpaid_total:.2f})"
        )
        log_audit(conn, actor_id, actor_name, action, "user", user_id, detail)

    return unpaid_total, bool(should_suspend)


def init_db(db_path: str | None = None, seed: bool = True) -> None:
    """Initialize schema and seed sample data on first run if database is empty."""
    target = db_path or get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    conn = get_connection(target)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()

    if seed:
        seed_demo_data(target)


def seed_demo_data(db_path: str | None = None) -> None:
    """Populate realistic books, users, loans, fines, reservations, and audit logs if empty."""
    with transaction(db_path) as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        book_count = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
        if user_count > 0 or book_count > 0:
            return

        now = utc_now()

        # 1. Seed Admin + 5 Sample Members
        users_seed = [
            ("Dr. Eleanor Vance", "admin@library.edu", "Admin@123", "admin", "LIB-0001", "Library Administration", 0, now - timedelta(days=180)),
            ("Alex Mercer", "student@library.edu", "Student@123", "member", "STU-2026-01", "Computer Science", 0, now - timedelta(days=120)),
            ("Maya Patel", "maya.patel@library.edu", "Member@123", "member", "STU-2026-02", "Data Science", 0, now - timedelta(days=110)),
            ("Liam Chen", "liam.chen@library.edu", "Member@123", "member", "STU-2026-03", "Electrical Engineering", 0, now - timedelta(days=95)),
            ("Sofia Rossi", "sofia.rossi@library.edu", "Member@123", "member", "STU-2026-04", "Literature & Arts", 0, now - timedelta(days=80)),
            ("Marcus Reed", "marcus.reed@library.edu", "Member@123", "member", "STU-2026-05", "Systems Engineering", 1, now - timedelta(days=75)),
        ]
        user_ids: dict[str, int] = {}
        for name, email, pw, role, code, dept, suspended, created in users_seed:
            cur = conn.execute(
                """
                INSERT INTO users (name, email, password_hash, role, member_code, department, is_suspended, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (name, email, generate_password_hash(pw), role, code, dept, suspended, iso_str(created)),
            )
            user_ids[email] = int(cur.lastrowid)

        # 2. Seed 20 Realistic Technical & Fiction Books
        # Note: available_copies will reflect active loans seeded below.
        books_seed = [
            ("Designing Data-Intensive Applications", "Martin Kleppmann", "978-1449373320", "Systems & Architecture", "SYS-A101", 2017, "O'Reilly Media", "The big ideas behind reliable, scalable, and maintainable distributed systems.", 4, 3),
            ("Clean Code", "Robert C. Martin", "978-0132350884", "Software Engineering", "SE-A102", 2008, "Prentice Hall", "A handbook of agile software craftsmanship and readable code design.", 3, 2),
            ("Structure and Interpretation of Computer Programs", "Harold Abelson & Gerald Jay Sussman", "978-0262510875", "Computer Science", "CS-A104", 1996, "MIT Press", "Foundational principles of abstraction, recursion, and programming language design.", 2, 2),
            ("The Pragmatic Programmer", "David Thomas & Andrew Hunt", "978-0135957059", "Software Engineering", "SE-A105", 2019, "Addison-Wesley", "20th anniversary edition covering modern engineering habits and career mastery.", 3, 2),
            ("Database Internals", "Alex Petrov", "978-1492040347", "Systems & Architecture", "SYS-A108", 2019, "O'Reilly Media", "Deep dive into how distributed data systems store, index, and replicate bytes.", 1, 0),
            ("Deep Learning", "Ian Goodfellow, Yoshua Bengio & Aaron Courville", "978-0262035613", "Data & AI", "AI-B201", 2016, "MIT Press", "Comprehensive mathematical and conceptual foundation for modern neural networks.", 2, 0),
            ("Hands-On Machine Learning", "Aurélien Géron", "978-1098125974", "Data & AI", "AI-B202", 2022, "O'Reilly Media", "Practical guide to building intelligent systems with Scikit-Learn, Keras, and TensorFlow.", 4, 3),
            ("Operating Systems: Three Easy Pieces", "Remzi H. Arpaci-Dusseau", "978-1985086593", "Systems & Architecture", "SYS-A110", 2018, "Arpaci-Dusseau Books", "Virtualization, concurrency, and persistence explained with clarity.", 3, 3),
            ("Introduction to Algorithms", "Thomas H. Cormen et al.", "978-0262046305", "Computer Science", "CS-A112", 2022, "MIT Press", "Fourth edition of the classic reference on algorithms and data structures.", 3, 2),
            ("Computer Networking: A Top-Down Approach", "James F. Kurose & Keith W. Ross", "978-0136681557", "Systems & Architecture", "SYS-A115", 2021, "Pearson", "Protocol architecture from the application layer down to physical links.", 2, 2),
            ("Dune", "Frank Herbert", "978-0441172719", "Science Fiction", "SF-C301", 1965, "Ace Books", "Epic sci-fi saga of desert ecology, politics, and human destiny on Arrakis.", 3, 2),
            ("Project Hail Mary", "Andy Weir", "978-0593135204", "Science Fiction", "SF-C304", 2021, "Ballantine Books", "A lone astronaut must rely on science and an unlikely alliance to save Earth.", 2, 0),
            ("The Left Hand of Darkness", "Ursula K. Le Guin", "978-0441478125", "Science Fiction", "SF-C308", 1969, "Ace Books", "Groundbreaking anthropological science fiction set on the frozen world of Gethen.", 2, 2),
            ("Neuromancer", "William Gibson", "978-0441569595", "Science Fiction", "SF-C310", 1984, "Ace Books", "The seminal cyberpunk novel that coined cyberspace and shaped digital culture.", 2, 2),
            ("1984", "George Orwell", "978-0451524935", "Classic Literature", "LIT-D401", 1949, "Signet Classic", "Dystopian masterwork exploring surveillance, truth, and authoritarian language.", 4, 4),
            ("The Midnight Library", "Matt Haig", "978-0525559474", "Contemporary Fiction", "FIC-D405", 2020, "Viking", "Between life and death lies a library of infinite alternate lives.", 3, 3),
            ("The Design of Everyday Things", "Don Norman", "978-0465050659", "Design & Product", "DES-E501", 2013, "Basic Books", "Foundational text on human-centered design, affordances, and usability.", 3, 3),
            ("Refactoring", "Martin Fowler", "978-0134757599", "Software Engineering", "SE-A109", 2018, "Addison-Wesley", "Improving the design of existing code through disciplined cataloged transformations.", 2, 2),
            ("Gödel, Escher, Bach", "Douglas Hofstadter", "978-0465026562", "Computer Science", "CS-A120", 1979, "Basic Books", "Pulitzer-winning exploration of recursion, formal systems, and human cognition.", 2, 2),
            ("Atomic Habits", "James Clear", "978-0735211292", "Non-Fiction & Productivity", "NF-F601", 2018, "Avery", "Evidence-based framework for compounding small daily improvements.", 3, 3),
        ]

        book_ids: dict[str, int] = {}
        for title, author, isbn, cat, shelf, year, pub, desc, total, avail in books_seed:
            cur = conn.execute(
                """
                INSERT INTO books (title, author, isbn, category, shelf_code, publication_year, publisher, description, total_copies, available_copies, is_archived, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (title, author, isbn, cat, shelf, year, pub, desc, total, avail, iso_str(now - timedelta(days=90))),
            )
            book_ids[isbn] = int(cur.lastrowid)

        admin_id = user_ids["admin@library.edu"]
        student_id = user_ids["student@library.edu"]
        maya_id = user_ids["maya.patel@library.edu"]
        liam_id = user_ids["liam.chen@library.edu"]
        sofia_id = user_ids["sofia.rossi@library.edu"]
        marcus_id = user_ids["marcus.reed@library.edu"]

        # 3. Seed Loans
        # Active & Overdue loans MUST match (total_copies - available_copies) above!
        # Let's check active/overdue counts per book:
        # 978-1449373320 (4 total, 3 avail) -> 1 active loan (student, active, due in +9 days)
        # 978-0132350884 (3 total, 2 avail) -> 1 overdue loan (student, due -6 days -> ₹60 fine on return)
        # 978-0135957059 (3 total, 2 avail) -> 1 active loan (maya, due in +11 days)
        # 978-1492040347 (1 total, 0 avail) -> 1 active loan (maya, due in +5 days) [Out of stock - good for hold test!]
        # 978-0262035613 (2 total, 0 avail) -> 2 loans (liam overdue -3 days, sofia active +8 days) [Out of stock with holds]
        # 978-1098125974 (4 total, 3 avail) -> 1 active loan (liam, due in +12 days)
        # 978-0262046305 (3 total, 2 avail) -> 1 overdue loan (marcus, due -4 days)
        # 978-0441172719 (3 total, 2 avail) -> 1 active loan (sofia, due in +10 days)
        # 978-0593135204 (2 total, 0 avail) -> 2 active loans (maya +6d, liam +7d) [Out of stock]

        active_loans_seed = [
            (student_id, book_ids["978-1449373320"], admin_id, now - timedelta(days=5), now + timedelta(days=9), None, 0, "active", "Primary textbook reference"),
            (student_id, book_ids["978-0132350884"], admin_id, now - timedelta(days=20), now - timedelta(days=6), None, 0, "overdue", "Software engineering reading"),
            (maya_id, book_ids["978-0135957059"], admin_id, now - timedelta(days=3), now + timedelta(days=11), None, 0, "active", ""),
            (maya_id, book_ids["978-1492040347"], admin_id, now - timedelta(days=9), now + timedelta(days=5), None, 0, "active", "Distributed storage seminar"),
            (liam_id, book_ids["978-0262035613"], admin_id, now - timedelta(days=17), now - timedelta(days=3), None, 0, "overdue", "ML research"),
            (sofia_id, book_ids["978-0262035613"], admin_id, now - timedelta(days=6), now + timedelta(days=8), None, 0, "active", ""),
            (liam_id, book_ids["978-1098125974"], admin_id, now - timedelta(days=2), now + timedelta(days=12), None, 0, "active", ""),
            (marcus_id, book_ids["978-0262046305"], admin_id, now - timedelta(days=18), now - timedelta(days=4), None, 0, "overdue", "Algorithms review"),
            (sofia_id, book_ids["978-0441172719"], admin_id, now - timedelta(days=4), now + timedelta(days=10), None, 0, "active", ""),
            (maya_id, book_ids["978-0593135204"], admin_id, now - timedelta(days=8), now + timedelta(days=6), None, 1, "active", "Renewed once"),
            (liam_id, book_ids["978-0593135204"], admin_id, now - timedelta(days=7), now + timedelta(days=7), None, 0, "active", ""),
        ]

        for uid, bid, issuer, issued, due, ret, renew, status, notes in active_loans_seed:
            conn.execute(
                """
                INSERT INTO loans (user_id, book_id, issued_by, issued_at, due_at, returned_at, renew_count, status, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, bid, issuer, iso_str(issued), iso_str(due), ret, renew, status, notes),
            )

        # Historical returned loans across last 5 months for rich analytics & borrowing history
        historical_loans_seed = [
            # Month -4
            (student_id, book_ids["978-0262510875"], now - timedelta(days=130), now - timedelta(days=116), now - timedelta(days=118), 0.0, None),
            (maya_id, book_ids["978-1985086593"], now - timedelta(days=122), now - timedelta(days=108), now - timedelta(days=109), 0.0, None),
            # Month -3
            (liam_id, book_ids["978-0136681557"], now - timedelta(days=98), now - timedelta(days=84), now - timedelta(days=85), 0.0, None),
            (sofia_id, book_ids["978-0451524935"], now - timedelta(days=92), now - timedelta(days=78), now - timedelta(days=75), 30.0, "paid"),
            (marcus_id, book_ids["978-1449373320"], now - timedelta(days=88), now - timedelta(days=74), now - timedelta(days=62), 120.0, "unpaid"),
            # Month -2
            (student_id, book_ids["978-0465050659"], now - timedelta(days=64), now - timedelta(days=50), now - timedelta(days=52), 0.0, None),
            (maya_id, book_ids["978-0134757599"], now - timedelta(days=58), now - timedelta(days=44), now - timedelta(days=42), 20.0, "paid"),
            (sofia_id, book_ids["978-0525559474"], now - timedelta(days=51), now - timedelta(days=37), now - timedelta(days=38), 0.0, None),
            # Month -1
            (liam_id, book_ids["978-0441569595"], now - timedelta(days=35), now - timedelta(days=21), now - timedelta(days=23), 0.0, None),
            (student_id, book_ids["978-0465026562"], now - timedelta(days=32), now - timedelta(days=18), now - timedelta(days=16), 20.0, "paid"),
            (maya_id, book_ids["978-0735211292"], now - timedelta(days=28), now - timedelta(days=14), now - timedelta(days=15), 0.0, None),
            (sofia_id, book_ids["978-0441478125"], now - timedelta(days=25), now - timedelta(days=11), now - timedelta(days=12), 0.0, None),
        ]

        for uid, bid, issued, due, ret, fine_amt, fine_status in historical_loans_seed:
            cur = conn.execute(
                """
                INSERT INTO loans (user_id, book_id, issued_by, issued_at, due_at, returned_at, renew_count, status, notes)
                VALUES (?, ?, ?, ?, ?, ?, 0, 'returned', 'Returned historical loan')
                """,
                (uid, bid, admin_id, iso_str(issued), iso_str(due), iso_str(ret)),
            )
            loan_id = int(cur.lastrowid)
            if fine_amt > 0 and fine_status:
                overdue_days = int(fine_amt // FINE_PER_DAY)
                paid_amt = fine_amt if fine_status == "paid" else 0.0
                resolved_at = iso_str(ret + timedelta(days=1)) if fine_status == "paid" else None
                resolved_by = admin_id if fine_status == "paid" else None
                conn.execute(
                    """
                    INSERT INTO fines (loan_id, user_id, amount, paid_amount, status, reason, created_at, resolved_at, resolved_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        loan_id,
                        uid,
                        fine_amt,
                        paid_amt,
                        fine_status,
                        f"Overdue return by {overdue_days} day(s)",
                        iso_str(ret),
                        resolved_at,
                        resolved_by,
                    ),
                )

        # Ensure Marcus Reed's suspension flag matches his ₹120 unpaid fine
        recalculate_user_suspension(conn, marcus_id, admin_id, "System")

        # 4. Seed Active Reservations (Hold Queue)
        # Deep Learning (978-0262035613, 0 avail): student waiting #1, maya waiting #2
        # Project Hail Mary (978-0593135204, 0 avail): sofia waiting #1
        # Database Internals (978-1492040347, 0 avail): liam waiting #1 (student can place #2 hold during testing!)
        reservations_seed = [
            (student_id, book_ids["978-0262035613"], "waiting", now - timedelta(days=2)),
            (maya_id, book_ids["978-0262035613"], "waiting", now - timedelta(days=1)),
            (sofia_id, book_ids["978-0593135204"], "waiting", now - timedelta(days=1, hours=12)),
            (liam_id, book_ids["978-1492040347"], "waiting", now - timedelta(hours=10)),
        ]
        for uid, bid, status, created in reservations_seed:
            conn.execute(
                """
                INSERT INTO reservations (user_id, book_id, status, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (uid, bid, status, iso_str(created)),
            )

        # 5. Seed Initial Audit Logs
        audit_seed = [
            (admin_id, "Dr. Eleanor Vance", "SYSTEM_SEED", "system", None, "Initialized Athena LMS catalog with 20 titles and 6 accounts", now - timedelta(days=30)),
            (admin_id, "Dr. Eleanor Vance", "LOAN_ISSUED", "loan", 1, "Issued 'Designing Data-Intensive Applications' to Alex Mercer", now - timedelta(days=5)),
            (admin_id, "Dr. Eleanor Vance", "FINE_PAID", "fine", 1, "Recorded payment of ₹30.00 from Sofia Rossi", now - timedelta(days=4)),
            (student_id, "Alex Mercer", "HOLD_PLACED", "reservation", 1, "Alex Mercer joined hold queue for 'Deep Learning'", now - timedelta(days=2)),
            (admin_id, "Dr. Eleanor Vance", "LOAN_RENEWED", "loan", 10, "Renewed 'Project Hail Mary' for Maya Patel", now - timedelta(days=1)),
        ]
        for actor_id, actor_name, action, etype, eid, details, created in audit_seed:
            log_audit(conn, actor_id, actor_name, action, etype, eid, details, iso_str(created))
