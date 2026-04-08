"""
database_connection.py
----------------------
Provides a single SQLite connection factory for the Smart Budget
Management System.

SQLite stores the entire database in one file (budget.db) that lives
next to the application.  No server, no credentials, no installation.

All other modules import ONLY get_db_connection() from here.
"""

import sqlite3
import os

# The database file will be created in the same directory as this file.
_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "budget.db")


def get_db_connection() -> sqlite3.Connection:
    """
    Return a new SQLite connection to budget.db.

    Row factory is set to sqlite3.Row so that every row can be accessed
    by column name (e.g. row['amount']) in addition to index.

    The caller is responsible for closing the connection.  Always use a
    try/finally block to guarantee the connection is closed:

        conn = get_db_connection()
        try:
            conn.execute(...)
            conn.commit()
        finally:
            conn.close()

    WARNING: Do NOT use 'with get_db_connection() as conn' and expect
    the connection to be closed automatically.  In sqlite3, the context
    manager only handles transactions (commit/rollback) — it does NOT
    close the connection.  Use try/finally instead (shown above).
    """
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row           # column-name access on every row
    conn.execute("PRAGMA foreign_keys = ON")  # enforce FK constraints
    return conn
