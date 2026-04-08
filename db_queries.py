"""
db_queries.py
-------------
All database read/write helpers for the Smart Budget Management System.

Design rules
------------
1.  Every function opens its own connection and closes it in a
    try/finally block.  This is safe for SQLite (file-based).
2.  Rows are returned as plain dicts so callers never need to import
    sqlite3.Row — just do row['column_name'].
3.  Column names match the BudgetSystem / GUI internals exactly:
      - transactions : txn_id, type, amount, category, description,
                       timestamp, account
      - budgets      : category, limit_amount, period, spent
      - savings_goals: goal_name, target_amount, current_amount,
                       completed, deadline
      - recurring    : rec_id, name, amount, type, frequency, category,
                       next_due, enabled
4.  No MySQL-specific syntax.  All placeholders use '?' (SQLite style).

Bug-fixes vs original
---------------------
- execute_query()  : now returns cursor.lastrowid so callers can detect
                     whether a row was actually written.
- save_budget()    : changed from INSERT OR REPLACE (which wiped 'spent'
                     to 0 on every call) to INSERT-or-UPDATE pattern:
                     new rows are inserted with spent=0; existing rows
                     only update limit_amount and period, preserving the
                     running 'spent' total.
- save_recurring() : changed from plain INSERT to INSERT OR IGNORE so
                     re-saving an existing rec_id is a no-op rather than
                     crashing with IntegrityError.
- delete_account() : now raises ValueError if caller tries to delete the
                     protected 'main' or 'savings' accounts.
- update_account_balance() : now raises ValueError if the account does
                     not exist, instead of silently doing nothing.
"""

from database_connection import get_db_connection


# ============================================================================
# GENERIC HELPERS
# ============================================================================

def execute_query(query: str, params: tuple = ()) -> int:
    """
    Execute an INSERT / UPDATE / DELETE statement and commit.

    Returns the lastrowid (int) of the last INSERT, or 0 for
    UPDATE/DELETE statements.  Raises on any DB error.

    Example
    -------
    execute_query(
        "UPDATE budgets SET spent = ? WHERE user_id = ? AND category = ?",
        (150.0, 1, 'Food')
    )
    """
    conn = get_db_connection()
    try:
        cursor = conn.execute(query, params)
        conn.commit()
        return cursor.lastrowid or 0
    finally:
        conn.close()


def fetch_all(query: str, params: tuple = ()) -> list[dict]:
    """
    Execute a SELECT and return all rows as a list of dicts.

    Example
    -------
    rows = fetch_all(
        "SELECT * FROM transactions WHERE user_id = ?", (user_id,)
    )
    for row in rows:
        print(row['amount'], row['category'])
    """
    conn = get_db_connection()
    try:
        cursor = conn.execute(query, params)
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def fetch_one(query: str, params: tuple = ()) -> dict | None:
    """
    Execute a SELECT and return the first row as a dict, or None.

    Example
    -------
    user = fetch_one("SELECT * FROM users WHERE username = ?", ('alice',))
    if user:
        print(user['user_id'])
    """
    conn = get_db_connection()
    try:
        cursor = conn.execute(query, params)
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ============================================================================
# USER FUNCTIONS  (Member 3 – Authentication)
# ============================================================================

def add_user(username: str, password_hash: str) -> None:
    """
    Insert a new user record and create their default accounts.

    Parameters
    ----------
    username      : unique login name chosen during registration
    password_hash : result of hashing the password (see auth module)

    Raises sqlite3.IntegrityError if username is already taken.
    """
    execute_query(
        "INSERT INTO users (username, password_hash) VALUES (?, ?)",
        (username, password_hash)
    )
    # Create the two default accounts for the new user
    user = get_user_by_username(username)
    if user:
        uid = user['user_id']
        execute_query(
            "INSERT OR IGNORE INTO accounts (user_id, account_name, balance) VALUES (?, ?, ?)",
            (uid, 'main', 0.0)
        )
        execute_query(
            "INSERT OR IGNORE INTO accounts (user_id, account_name, balance) VALUES (?, ?, ?)",
            (uid, 'savings', 0.0)
        )


def get_user_by_username(username: str) -> dict | None:
    """
    Fetch a user row by username.

    Returns dict with keys: user_id, username, password_hash, created_at
    Returns None if not found.
    """
    return fetch_one(
        "SELECT * FROM users WHERE username = ?",
        (username,)
    )


def get_user_by_id(user_id: int) -> dict | None:
    """Fetch a user row by primary key."""
    return fetch_one(
        "SELECT * FROM users WHERE user_id = ?",
        (user_id,)
    )


# ============================================================================
# TRANSACTION FUNCTIONS  (Member 4 – Persistence: Transactions)
# ============================================================================

def save_transaction(txn_id: str, user_id: int, txn_type: str,
                     amount: float, category: str, description: str,
                     timestamp: str, account: str = 'main') -> None:
    """
    Insert a single transaction row.

    Parameters match BudgetSystem.add_transaction() output exactly:
      txn_id    : e.g. "TXN_0001"
      txn_type  : 'income' or 'expense'
      timestamp : '%Y-%m-%d %H:%M:%S' string (from datetime.now())
    """
    execute_query(
        """INSERT INTO transactions
               (txn_id, user_id, type, amount, category, description,
                timestamp, account)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (txn_id, user_id, txn_type, amount, category,
         description, timestamp, account)
    )


def get_transactions(user_id: int) -> list[dict]:
    """
    Return all transactions for a user, newest first.

    Each dict has keys:
    txn_id, user_id, type, amount, category, description, timestamp, account
    """
    return fetch_all(
        """SELECT txn_id, user_id, type, amount, category,
                  description, timestamp, account
           FROM   transactions
           WHERE  user_id = ?
           ORDER  BY timestamp DESC""",
        (user_id,)
    )


def get_transactions_by_account(user_id: int, account: str) -> list[dict]:
    """Filter transactions by account name (Member 7)."""
    return fetch_all(
        """SELECT txn_id, user_id, type, amount, category,
                  description, timestamp, account
           FROM   transactions
           WHERE  user_id = ? AND account = ?
           ORDER  BY timestamp DESC""",
        (user_id, account)
    )


def get_transactions_by_date_range(user_id: int,
                                   start: str, end: str) -> list[dict]:
    """
    Return transactions between start and end (inclusive).
    start / end must be '%Y-%m-%d %H:%M:%S' strings (Member 9 – Graph filters).
    """
    return fetch_all(
        """SELECT txn_id, user_id, type, amount, category,
                  description, timestamp, account
           FROM   transactions
           WHERE  user_id = ?
             AND  timestamp BETWEEN ? AND ?
           ORDER  BY timestamp DESC""",
        (user_id, start, end)
    )


# ============================================================================
# BUDGET FUNCTIONS  (Member 5 – Persistence: Budgets)
# ============================================================================

def save_budget(user_id: int, category: str,
                limit_amount: float, period: str = 'monthly',
                spent: float = 0.0) -> None:
    """
    Create a new budget row, or update only limit_amount and period if one
    already exists for (user_id, category).

    IMPORTANT: This deliberately does NOT reset 'spent' on update.
    Use update_budget_spent() to change the spent value.

    Previously used INSERT OR REPLACE which deleted the old row first,
    resetting 'spent' to 0 and losing all tracked spending — that was a
    bug.  The current INSERT OR IGNORE + UPDATE pattern is safe.
    """
    # Insert new row (ignored if category already exists for this user)
    execute_query(
        """INSERT OR IGNORE INTO budgets
               (user_id, category, limit_amount, period, spent)
           VALUES (?, ?, ?, ?, ?)""",
        (user_id, category, limit_amount, period, spent)
    )
    # Update limit/period on existing row without touching 'spent'
    execute_query(
        """UPDATE budgets
           SET    limit_amount = ?,
                  period       = ?
           WHERE  user_id  = ?
             AND  category = ?""",
        (limit_amount, period, user_id, category)
    )


def get_budgets(user_id: int) -> list[dict]:
    """
    Return all budgets for a user.

    Each dict has keys: category, limit_amount, period, spent
    These map directly onto the Budget class attributes.
    """
    return fetch_all(
        """SELECT category, limit_amount, period, spent
           FROM   budgets
           WHERE  user_id = ?""",
        (user_id,)
    )


def update_budget_spent(user_id: int, category: str, spent: float) -> None:
    """
    Overwrite the 'spent' value for a budget row.
    Called by BudgetSystem.add_transaction() after every expense.
    """
    execute_query(
        """UPDATE budgets
           SET    spent = ?
           WHERE  user_id = ? AND category = ?""",
        (spent, user_id, category)
    )


def delete_budget(user_id: int, category: str) -> None:
    """Remove a budget row (useful for reset / edit flows)."""
    execute_query(
        "DELETE FROM budgets WHERE user_id = ? AND category = ?",
        (user_id, category)
    )


# ============================================================================
# SAVINGS GOAL FUNCTIONS  (Member 5 – Persistence: Savings Goals)
# ============================================================================

def save_savings_goal(user_id: int, goal_name: str, target_amount: float,
                      deadline: str | None = None) -> None:
    """
    Insert a new savings goal.  Uses INSERT OR IGNORE so calling it a
    second time for the same goal name is a no-op (won't wipe progress).
    """
    execute_query(
        """INSERT OR IGNORE INTO savings_goals
               (user_id, goal_name, target_amount, current_amount,
                completed, deadline)
           VALUES (?, ?, ?, 0, 0, ?)""",
        (user_id, goal_name, target_amount, deadline)
    )


def get_savings_goals(user_id: int) -> list[dict]:
    """
    Return all savings goals for a user.

    Each dict has keys: goal_name, target_amount, current_amount,
                        completed, deadline
    """
    return fetch_all(
        """SELECT goal_name, target_amount, current_amount,
                  completed, deadline
           FROM   savings_goals
           WHERE  user_id = ?""",
        (user_id,)
    )


def update_savings_goal_contribution(user_id: int, goal_name: str,
                                     new_total: float,
                                     completed: int) -> None:
    """
    Update current_amount and completed flag after a contribution.

    Parameters
    ----------
    new_total  : the new running total (NOT the delta amount)
    completed  : 1 if goal is reached, 0 otherwise
    """
    execute_query(
        """UPDATE savings_goals
           SET    current_amount = ?,
                  completed      = ?
           WHERE  user_id = ? AND goal_name = ?""",
        (new_total, completed, user_id, goal_name)
    )


# ============================================================================
# RECURRING TRANSACTION FUNCTIONS  (Member 8)
# ============================================================================

def save_recurring(rec_id: str, user_id: int, name: str,
                   amount: float, txn_type: str, frequency: str,
                   category: str, next_due: str) -> None:
    """
    Insert a new recurring transaction row.  Uses INSERT OR IGNORE so
    calling it a second time for the same rec_id is a safe no-op.

    rec_id    : generated by BudgetSystem as "REC_001" etc.
    next_due  : datetime string ('%Y-%m-%d %H:%M:%S')
    enabled   : defaults to 1 (active)

    Bug-fix: original used plain INSERT which crashed with IntegrityError
    if the same rec_id was saved twice (e.g. during the background
    recurring-payment checker loop).  Changed to INSERT OR IGNORE.
    """
    execute_query(
        """INSERT OR IGNORE INTO recurring_transactions
               (rec_id, user_id, name, amount, type, frequency,
                category, next_due, enabled)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)""",
        (rec_id, user_id, name, amount, txn_type,
         frequency, category, next_due)
    )


def get_recurring(user_id: int) -> list[dict]:
    """
    Return all recurring transactions for a user (enabled and disabled).

    Each dict has keys: rec_id, name, amount, type, frequency,
                        category, next_due, enabled
    """
    return fetch_all(
        """SELECT rec_id, name, amount, type, frequency,
                  category, next_due, enabled
           FROM   recurring_transactions
           WHERE  user_id = ?""",
        (user_id,)
    )


def get_due_recurring(user_id: int, now_str: str) -> list[dict]:
    """
    Return enabled recurring transactions whose next_due <= now_str.
    Used by Member 8's background checker (root.after loop).

    now_str : datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    """
    return fetch_all(
        """SELECT rec_id, name, amount, type, frequency,
                  category, next_due, enabled
           FROM   recurring_transactions
           WHERE  user_id  = ?
             AND  enabled  = 1
             AND  next_due <= ?""",
        (user_id, now_str)
    )


def update_recurring_next_due(rec_id: str, next_due: str) -> None:
    """Advance next_due after a recurring transaction has been processed."""
    execute_query(
        "UPDATE recurring_transactions SET next_due = ? WHERE rec_id = ?",
        (next_due, rec_id)
    )


def set_recurring_enabled(rec_id: str, enabled: int) -> None:
    """
    Toggle a recurring transaction on (1) or off (0).
    Member 8 calls this from the enable/disable button in the UI.
    """
    execute_query(
        "UPDATE recurring_transactions SET enabled = ? WHERE rec_id = ?",
        (enabled, rec_id)
    )


def delete_recurring(rec_id: str) -> None:
    """Remove a recurring transaction row entirely."""
    execute_query(
        "DELETE FROM recurring_transactions WHERE rec_id = ?",
        (rec_id,)
    )


# ============================================================================
# ACCOUNT FUNCTIONS  (Member 7 – Multi-Account)
# ============================================================================

_PROTECTED_ACCOUNTS = {'main', 'savings'}


def add_account(user_id: int, account_name: str,
                balance: float = 0.0) -> None:
    """
    Create a new named account for a user.
    INSERT OR IGNORE means calling this for 'main' / 'savings' at
    startup is always safe.
    """
    execute_query(
        """INSERT OR IGNORE INTO accounts (user_id, account_name, balance)
           VALUES (?, ?, ?)""",
        (user_id, account_name, balance)
    )


def get_accounts(user_id: int) -> list[dict]:
    """
    Return all accounts for a user.
    Each dict has keys: account_name, balance
    """
    return fetch_all(
        "SELECT account_name, balance FROM accounts WHERE user_id = ?",
        (user_id,)
    )


def update_account_balance(user_id: int, account_name: str,
                            balance: float) -> None:
    """
    Overwrite the stored balance for an account.

    Raises ValueError if the account does not exist, so callers never
    silently lose a balance update due to a typo in account_name.
    """
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """UPDATE accounts
               SET    balance = ?
               WHERE  user_id = ? AND account_name = ?""",
            (balance, user_id, account_name)
        )
        conn.commit()
        if cursor.rowcount == 0:
            raise ValueError(
                f"Account '{account_name}' not found for user {user_id}. "
                "Balance update was not applied."
            )
    finally:
        conn.close()


def delete_account(user_id: int, account_name: str) -> None:
    """
    Remove an account.

    Raises ValueError if the caller tries to delete the protected
    'main' or 'savings' accounts — deleting those would orphan all
    transactions associated with them.
    """
    if account_name in _PROTECTED_ACCOUNTS:
        raise ValueError(
            f"Cannot delete protected account '{account_name}'. "
            "Move or delete its transactions first if you really need to remove it."
        )
    execute_query(
        "DELETE FROM accounts WHERE user_id = ? AND account_name = ?",
        (user_id, account_name)
    )
