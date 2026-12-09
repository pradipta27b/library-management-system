# Athena LMS — Library Management System

**Athena LMS** is a production-grade, full-stack Library Management System built with **Python (Flask)**, **SQLite** (normalized relational schema with foreign keys, indexes, and atomic `IMMEDIATE` transactions), and a responsive **HTML5 / CSS3 / Vanilla JS** single-page frontend. Designed for zero-config local execution and instant cloud deployment on **Render** or **PythonAnywhere**.

---

## System Architecture

```mermaid
flowchart LR
    UI["Responsive SPA<br/>(HTML5 / CSS3 / Vanilla JS)"] -->|REST JSON & CSV| Flask["Flask Application Server<br/>(app.py + Gunicorn)"]
    Flask -->|Session Auth & RBAC| Auth["Werkzeug Security<br/>(PBKDF2 Hashing & Cookies)"]
    Flask -->|Atomic Transactions| DBLayer["Database Layer<br/>(database.py)"]
    DBLayer -->|PRAGMA foreign_keys=ON<br/>WAL Mode| SQLite[("SQLite Database<br/>library.db")]
```

---

## Entity-Relationship Schema Summary

| Table | Primary Key | Key Columns & Constraints | Foreign Keys |
| :--- | :--- | :--- | :--- |
| **`users`** | `id` | `name`, `email` (UNIQUE), `password_hash`, `role` (`admin` \| `member`), `member_code` (UNIQUE), `department`, `is_suspended` | — |
| **`books`** | `id` | `title`, `author`, `isbn` (UNIQUE), `category`, `shelf_code`, `publication_year`, `publisher`, `total_copies`, `available_copies`, `is_archived` | — |
| **`loans`** | `id` | `issued_at`, `due_at`, `returned_at`, `renew_count`, `status` (`active` \| `overdue` \| `returned`), `notes` | `user_id -> users.id`, `book_id -> books.id`, `issued_by -> users.id` |
| **`reservations`** | `id` | `status` (`waiting` \| `ready` \| `fulfilled` \| `cancelled` \| `expired`), `created_at`, `notified_at`, `expires_at`, `fulfilled_at` | `user_id -> users.id`, `book_id -> books.id` |
| **`fines`** | `id` | `amount`, `paid_amount`, `status` (`unpaid` \| `partial` \| `paid` \| `waived`), `reason`, `created_at`, `resolved_at` | `loan_id -> loans.id` (UNIQUE), `user_id -> users.id`, `resolved_by -> users.id` |
| **`audit_logs`** | `id` | `actor_name`, `action`, `entity_type`, `entity_id`, `details`, `created_at` | `actor_id -> users.id` |

---

## Core Features

- **Auto-Seeding & One-Click Demo Mode**: Automatically creates and seeds `library.db` on startup with **20 realistic technical & fiction books**, **1 Librarian Admin + 5 Member accounts**, active & overdue loans, calculated fines, and active hold queues.
  - **Librarian Admin**: `admin@library.edu` / `Admin@123`
  - **Student Member**: `student@library.edu` / `Student@123`
- **Role-Based Access Control (RBAC)**: Protected backend API decorators (`@login_required`, `@admin_required`) and role-aware sidebar navigation.
- **OPAC Catalog & Admin CRUD**:
  - Live debounced search across Title, Author, ISBN, Shelf Code, and Publisher.
  - Multi-filter discovery by Category, Shelf Section, Availability, and Sort order with pagination.
  - Admin Add, Edit, and Archive/Delete controls (strictly blocking deletion/archiving while active loans exist).
  - Auto-generated printable & copyable **ISBN Barcode + Shelf Call-Number Tags**.
- **Circulation Engine**:
  - Enforces configurable lending rules: **max 3 active loans** per member, **14-day** loan duration, **max 1 renewal** (blocked if overdue, suspended, or another member holds a reservation).
  - **FIFO Hold / Reservation Queue**: Members can place holds on out-of-stock titles; returning a copy automatically promotes `#1` in the queue to `Ready for Pickup` and records an audit event.
- **Automated Fine & Penalty Ledger**:
  - Calculates **₹10/day** on overdue returns, logs fine records, supports Librarian payment/waiver recording, and **automatically suspends borrowing** when unpaid fines exceed **₹100** (lifting suspension automatically once settled).
- **Analytics Dashboard & CSV Exports (Admin)**:
  - Live KPI cards, Top Borrowed Categories bar chart, 6-month Circulation Canvas chart, System Activity Audit Log, and downloadable CSV exports for **Books**, **Loans**, and **Overdue Reports**.
- **Member Self-Service Portal ("My Bookshelf")**:
  - Displays active loans with live due-date countdown badges, 1-click Renew & Return, active Hold Queue positions, Past Borrowing History, and Fine Balance.

---

## Local Setup

1. **Clone & enter the project directory**:
   ```bash
   git clone <your-repo-url>
   cd library-management-system
   ```

2. **Create a virtual environment & install dependencies**:
   ```bash
   python -m venv .venv
   # Windows: .venv\Scripts\activate
   # macOS/Linux: source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. **Run the application**:
   ```bash
   python app.py
   ```
   Open [http://127.0.0.1:5000](http://127.0.0.1:5000) in your browser. `library.db` is created and seeded automatically on first launch.

4. **Run the automated test suite** (optional):
   ```bash
   pytest -v
   ```

---

## Cloud Deployment

### Option A: Deploy on Render (Zero-Config)
1. Push this repository to GitHub.
2. In Render, click **New + -> Web Service** and connect your GitHub repository.
3. Configure:
   - **Runtime**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn app:app` (matches `Procfile`)
4. Add environment variable `SECRET_KEY` (generate a strong random value).
5. *(Optional)* Attach a Render Persistent Disk and set `DATABASE_PATH=/var/data/library.db` so SQLite data persists across redeploys.

### Option B: Deploy on PythonAnywhere
1. Upload or `git clone` the repository into `/home/<username>/library-management-system`.
2. Create a virtualenv and run `pip install -r requirements.txt`.
3. In the **Web** tab, create a Manual Configuration web app (Python 3.10+), set Source Code to `/home/<username>/library-management-system`, and configure the WSGI file:
   ```python
   import sys
   import os

   path = '/home/<username>/library-management-system'
   if path not in sys.path:
       sys.path.insert(0, path)

   os.environ['SECRET_KEY'] = 'replace-with-strong-secret'
   from app import app as application
   ```
4. Reload the web app and visit `<username>.pythonanywhere.com`.
