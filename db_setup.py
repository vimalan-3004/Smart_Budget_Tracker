"""
db_setup.py
-----------
Creates all tables in budget.db (SQLite).

Run this file once before starting the application:
    python db_setup.py

Calling init_db() is idempotent — safe to call every time the app
starts because every CREATE statement uses IF NOT EXISTS.
"""

from database_connection import get_db_connection


def init_db() -> None:
    """Create all required tables if they do not already exist."""
    conn = get_db_connection()
    cursor = conn.cursor()

    # ── USERS ──────────────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT    UNIQUE NOT NULL,
            password_hash TEXT    NOT NULL,
            created_at    TEXT    DEFAULT (datetime('now'))
        )
    """)

    # ── TRANSACTIONS ────────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            txn_id      TEXT    PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            type        TEXT    NOT NULL CHECK(type IN ('income','expense')),
            amount      REAL    NOT NULL,
            category    TEXT,
            description TEXT    DEFAULT '',
            timestamp   TEXT    NOT NULL,
            account     TEXT    DEFAULT 'main',
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
    """)

    # ── BUDGETS ─────────────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS budgets (
            user_id      INTEGER NOT NULL,
            category     TEXT    NOT NULL,
            limit_amount REAL    NOT NULL,
            period       TEXT    DEFAULT 'monthly',
            spent        REAL    DEFAULT 0,
            PRIMARY KEY (user_id, category),
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
    """)

    # ── SAVINGS GOALS ───────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS savings_goals (
            user_id        INTEGER NOT NULL,
            goal_name      TEXT    NOT NULL,
            target_amount  REAL    NOT NULL,
            current_amount REAL    DEFAULT 0,
            completed      INTEGER DEFAULT 0,
            deadline       TEXT,
            PRIMARY KEY (user_id, goal_name),
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
    """)

    # ── RECURRING TRANSACTIONS ──────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS recurring_transactions (
            rec_id      TEXT    PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            name        TEXT    NOT NULL,
            amount      REAL    NOT NULL,
            type        TEXT    NOT NULL CHECK(type IN ('income','expense')),
            frequency   TEXT    NOT NULL,
            category    TEXT    DEFAULT 'Recurring',
            next_due    TEXT    NOT NULL,
            enabled     INTEGER DEFAULT 1,
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
    """)

    # ── ACCOUNTS ────────────────────────────────────────────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            user_id      INTEGER NOT NULL,
            account_name TEXT    NOT NULL,
            balance      REAL    DEFAULT 0,
            PRIMARY KEY (user_id, account_name),
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
    """)

    conn.commit()
    cursor.close()
    conn.close()
    print("[db_setup] All tables created (or already exist).")


if __name__ == "__main__":
    init_db()
    print("[db_setup] budget.db is ready.")
