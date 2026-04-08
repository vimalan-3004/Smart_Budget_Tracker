import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext
import hashlib
import os
from collections import deque
from datetime import datetime, timedelta
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
import numpy as np

# ── DB layer ──────────────────────────────────────────────────────────────────
from db_setup import init_db
import db_queries as db

# Initialise the database (idempotent — safe to call every run)
init_db()


# ============================================================================
# PASSWORD HELPERS
# ============================================================================

def _hash_password(password: str) -> str:
    """
    Hash password with PBKDF2-HMAC-SHA256 + random 32-byte salt.
    Returns a single hex string: <64-char salt hex><64-char hash hex>.
    """
    salt = os.urandom(32)
    key = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 200_000)
    return salt.hex() + key.hex()


def _verify_password(password: str, stored: str) -> bool:
    """
    Verify a plain-text password against the stored hash string produced
    by _hash_password().
    """
    try:
        salt = bytes.fromhex(stored[:64])
        expected_key = bytes.fromhex(stored[64:])
    except (ValueError, IndexError):
        return False
    key = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 200_000)
    return key == expected_key


# ============================================================================
# BACKEND CLASSES
# ============================================================================

class Transaction:
    def __init__(self, txn_id, txn_type, amount, category, description=""):
        self.txn_id      = txn_id
        self.txn_type    = txn_type
        self.amount      = amount
        self.category    = category
        self.description = description
        self.timestamp   = datetime.now()


class Budget:
    """
    In-memory representation of a category budget.

    Constructor always initialises:
        spent     = 0
        remaining = limit
        exceeded  = False

    When loading from the database (_load_budgets_from_db) these three
    attributes MUST be overwritten manually after construction so the
    persisted values are applied correctly.
    """
    def __init__(self, name, limit, period='monthly'):
        self.name         = name
        self.limit        = limit
        self.period       = period
        self.spent        = 0           # ← constructor default; overwrite after DB load
        self.remaining    = limit       # ← constructor default; overwrite after DB load
        self.transactions = []
        self.exceeded     = False       # ← constructor default; overwrite after DB load

    def add_expense(self, amount):
        self.spent     += amount
        self.remaining  = self.limit - self.spent
        if self.remaining < 0:
            self.exceeded = True
        return self.remaining

    def reset(self):
        self.spent        = 0
        self.remaining    = self.limit
        self.exceeded     = False
        self.transactions = []

    def get_usage_percentage(self):
        if self.limit == 0:
            return 0
        return (self.spent / self.limit) * 100


class SavingsGoal:
    """
    In-memory representation of a savings goal.

    Constructor always initialises:
        current_amount = 0
        completed      = False

    When loading from the database (_load_savings_goals_from_db) these
    two attributes MUST be overwritten manually after construction so
    the persisted values are applied correctly.
    """
    def __init__(self, name, target_amount, deadline=None):
        self.name           = name
        self.target_amount  = target_amount
        self.current_amount = 0         # ← constructor default; overwrite after DB load
        self.deadline       = deadline
        self.created_date   = datetime.now()
        self.completed      = False     # ← constructor default; overwrite after DB load

    def add_contribution(self, amount):
        self.current_amount += amount
        if self.current_amount >= self.target_amount:
            self.completed = True
        return self.current_amount

    def get_progress_percentage(self):
        if self.target_amount == 0:
            return 0
        return min((self.current_amount / self.target_amount) * 100, 100)

    def get_remaining(self):
        return max(self.target_amount - self.current_amount, 0)


class RecurringTransaction:
    def __init__(self, name, amount, txn_type, frequency, category,
                 start_date=None):
        self.name          = name
        self.amount        = amount
        self.txn_type      = txn_type
        self.frequency     = frequency
        self.category      = category
        self.start_date    = start_date or datetime.now()
        self.next_due_date = self._calculate_next_due()
        self.enabled       = True

    def _calculate_next_due(self):
        if self.frequency == 'daily':
            return self.start_date + timedelta(days=1)
        elif self.frequency == 'weekly':
            return self.start_date + timedelta(weeks=1)
        elif self.frequency == 'monthly':
            return self.start_date + timedelta(days=30)
        elif self.frequency == 'yearly':
            return self.start_date + timedelta(days=365)
        return self.start_date + timedelta(days=30)

    def update_next_due(self):
        self.next_due_date = self._calculate_next_due()

    def is_due(self):
        return datetime.now() >= self.next_due_date


class BudgetSystem:
    def __init__(self, user_id: int):
        self.user_id = user_id

        # Notification queues
        self.notifications       = []
        self.unread_notifications = deque()

        # In-memory cache — populated from DB in _load_from_db()
        self.balance             = 0.0
        self.total_income        = 0.0
        self.total_expenses      = 0.0
        self.transactions        = []
        self.transaction_counter = 0

        # ── Step 2: these dicts are populated by the load helpers below ──
        self.budgets              = {}
        self.savings_goals        = {}
        self.recurring_transactions = {}

        self.accounts = {
            'main':    {'balance': 0.0, 'name': 'Main Account'},
            'savings': {'balance': 0.0, 'name': 'Savings Account'},
        }
        self.current_account = 'main'

        self.low_balance_threshold = 1000.0
        self.low_balance_warned    = False

        # Load all persisted data for this user from the database
        self._load_from_db()

    # ── DB load helpers ───────────────────────────────────────────────────

    def _load_from_db(self):
        """Populate every in-memory cache from the database."""
        self._load_accounts()
        self._load_transactions()
        self._load_budgets_from_db()       # Step 2
        self._load_savings_goals_from_db() # Step 2
        self._load_recurring()

    def _load_accounts(self):
        rows = db.get_accounts(self.user_id)
        for row in rows:
            name = row['account_name']
            if name not in self.accounts:
                self.accounts[name] = {'balance': 0.0, 'name': name.capitalize()}
            self.accounts[name]['balance'] = row['balance']
        # Derive overall balance from the main account stored in DB
        self.balance = self.accounts.get('main', {}).get('balance', 0.0)

    def _load_transactions(self):
        rows = db.get_transactions(self.user_id)
        # DB returns newest-first; reverse for chronological order in cache
        rows = list(reversed(rows))
        for row in rows:
            txn_data = {
                'id':          row['txn_id'],
                'type':        row['type'],
                'amount':      row['amount'],
                'category':    row['category'],
                'description': row['description'],
                'balance':     0.0,   # recalculated in the pass below
                'account':     row['account'],
                'timestamp':   row['timestamp'],
            }
            self.transactions.append(txn_data)
            if row['type'] == 'income':
                self.total_income   += row['amount']
            else:
                self.total_expenses += row['amount']

        # Keep counter above the highest persisted transaction number.
        # IMPORTANT: do NOT use len(self.transactions) — if any transactions
        # were deleted from the DB, len() would be lower than the highest
        # existing TXN number, causing duplicate-ID collisions on the next
        # add_transaction() call.  Parse the numeric suffix instead.
        max_counter = 0
        for txn in self.transactions:
            try:
                num = int(txn['id'].split('_')[1])
                if num > max_counter:
                    max_counter = num
            except (IndexError, ValueError):
                pass
        self.transaction_counter = max_counter

        # Recalculate running balance for each transaction (display only)
        running = 0.0
        for txn in self.transactions:
            if txn['type'] == 'income':
                running += txn['amount']
            else:
                running -= txn['amount']
            txn['balance'] = running

    # ── Step 2: _load_budgets_from_db ─────────────────────────────────────
    def _load_budgets_from_db(self):
        """
        Reconstruct Budget objects from the database.

        WHY the manual attribute overwrite is necessary
        -----------------------------------------------
        Budget.__init__ always sets:
            self.spent     = 0
            self.remaining = limit
            self.exceeded  = False

        Just calling Budget(category, limit_amount, period) is NOT enough
        — it throws away the persisted spent value.  We must manually
        apply the loaded 'spent' value and recalculate 'remaining' and
        'exceeded' AFTER construction so the in-memory object matches
        what is stored in the database.

        This is the most critical correctness point for the accumulation
        test (Step 7): if spent is not restored here, every restart
        resets the budget to zero, so subsequent expenses don't add to
        the persisted total — they restart from zero.
        """
        rows = db.get_budgets(self.user_id)   # list of dicts
        for row in rows:
            category     = row['category']
            limit_amount = row['limit_amount']
            period       = row['period']
            spent        = row['spent']

            # 1. Create the object — constructor sets spent=0, remaining=limit
            budget = Budget(category, limit_amount, period)

            # 2. CRITICAL — overwrite constructor defaults with DB values
            budget.spent     = spent
            budget.remaining = limit_amount - spent
            budget.exceeded  = budget.remaining < 0

            self.budgets[category] = budget

    # ── Step 2: _load_savings_goals_from_db ───────────────────────────────
    def _load_savings_goals_from_db(self):
        """
        Reconstruct SavingsGoal objects from the database.

        WHY the manual attribute overwrite is necessary
        -----------------------------------------------
        SavingsGoal.__init__ always sets:
            self.current_amount = 0
            self.completed      = False

        Just calling SavingsGoal(goal_name, target_amount, deadline) is
        NOT enough — the progress is lost.  We must manually set
        current_amount and completed AFTER construction so the object
        reflects the persisted progress.
        """
        rows = db.get_savings_goals(self.user_id)   # list of dicts
        for row in rows:
            goal_name      = row['goal_name']
            target_amount  = row['target_amount']
            current_amount = row['current_amount']
            completed      = row['completed']
            deadline       = row['deadline']

            # 1. Create the object — constructor sets current_amount=0, completed=False
            goal = SavingsGoal(goal_name, target_amount, deadline)

            # 2. CRITICAL — overwrite constructor defaults with DB values
            goal.current_amount = current_amount
            goal.completed      = bool(completed)

            self.savings_goals[goal_name] = goal

    def _load_recurring(self):
        rows = db.get_recurring(self.user_id)
        for row in rows:
            rec = RecurringTransaction(
                row['name'], row['amount'], row['type'],
                row['frequency'], row['category'],
            )
            rec.enabled = bool(row['enabled'])
            try:
                rec.next_due_date = datetime.strptime(
                    row['next_due'], '%Y-%m-%d %H:%M:%S'
                )
            except ValueError:
                pass
            self.recurring_transactions[row['rec_id']] = rec

    # ── Notification helpers ──────────────────────────────────────────────

    def _add_notification(self, notif_type, data=None):
        if data is None:
            data = {}
        self.notifications.append((notif_type, data))
        self.unread_notifications.append((notif_type, data))

    def get_unread_notifications(self):
        """Return and clear unread notifications."""
        items = list(self.unread_notifications)
        self.unread_notifications.clear()
        return items

    def get_all_notifications(self):
        """Return all notifications (for the dialog)."""
        return self.notifications

    # ── Core operations ───────────────────────────────────────────────────

    def set_initial_balance(self, amount):
        self.balance = amount
        self.accounts[self.current_account]['balance'] = amount
        db.update_account_balance(self.user_id, self.current_account, amount)

    def set_low_balance_threshold(self, threshold):
        self.low_balance_threshold = float(threshold)

    # ── Step 4 is inside add_transaction ─────────────────────────────────
    def add_transaction(self, txn_type, amount, category,
                        description="", account='main'):
        self.transaction_counter += 1
        txn_id        = f"TXN_{self.transaction_counter:04d}"
        txn           = Transaction(txn_id, txn_type, amount, category, description)
        timestamp_str = txn.timestamp.strftime('%Y-%m-%d %H:%M:%S')

        if txn_type == 'income':
            self.balance                        += amount
            self.total_income                   += amount
            self.accounts[account]['balance']   += amount
        else:
            self.balance                        -= amount
            self.total_expenses                 += amount
            self.accounts[account]['balance']   -= amount

            # Update in-memory budget if a budget exists for this category
            if category in self.budgets:
                remaining = self.budgets[category].add_expense(amount)
                self.budgets[category].transactions.append(txn_id)

                if remaining < 0:
                    self.budgets[category].exceeded = True
                    self._add_notification(
                        'BUDGET_EXCEEDED',
                        {
                            'category':    category,
                            'spent':       self.budgets[category].spent,
                            'limit':       self.budgets[category].limit,
                            'exceeded_by': abs(remaining),
                        }
                    )

                # ── Step 4: persist the updated spent value to the DB ─────
                # This must happen after add_expense() so the value written
                # is the new cumulative total, not the old one.
                # On the NEXT restart, _load_budgets_from_db() will read
                # this value and set budget.spent = <persisted total>,
                # so further expenses correctly accumulate from there.
                db.update_budget_spent(
                    self.user_id, category, self.budgets[category].spent
                )
                # ─────────────────────────────────────────────────────────

        txn_data = {
            'id':          txn_id,
            'type':        txn_type,
            'amount':      amount,
            'category':    category,
            'description': description,
            'balance':     self.balance,
            'account':     account,
            'timestamp':   timestamp_str,
        }
        self.transactions.append(txn_data)

        # Persist transaction and updated account balance to DB
        db.save_transaction(
            txn_id, self.user_id, txn_type, amount,
            category, description, timestamp_str, account
        )
        db.update_account_balance(
            self.user_id, account, self.accounts[account]['balance']
        )

        # Low balance warning
        if (self.balance < self.low_balance_threshold
                and self.balance >= 0
                and not self.low_balance_warned):
            self.low_balance_warned = True
            self._add_notification(
                'LOW_BALANCE',
                {'balance':   self.balance,
                 'threshold': self.low_balance_threshold}
            )
        elif self.balance >= self.low_balance_threshold:
            self.low_balance_warned = False

        return txn_id

    # ── Step 3 ────────────────────────────────────────────────────────────
    def create_budget(self, category, limit, period='monthly'):
        """
        Create (or update) a category budget, counting past spending.

        Step 3: after building the in-memory Budget object we call
        db.save_budget() which uses INSERT OR IGNORE + UPDATE so that:
          - A brand-new category gets a fresh row with spent=b.spent
          - An existing category only updates limit_amount and period,
            preserving the running spent total stored in the DB.
        """
        b = Budget(category, limit, period)

        period_start = self.get_period_start_date(period)
        past = self.get_category_expenses_since(category, period_start)
        if past > 0:
            # Apply past spending so the budget starts correctly
            b.spent     = past
            b.remaining = limit - past

        if b.remaining < 0:
            b.exceeded = True
            self._add_notification(
                'BUDGET_EXCEEDED',
                {
                    'category':    category,
                    'spent':       b.spent,
                    'limit':       limit,
                    'exceeded_by': abs(b.remaining),
                }
            )

        self.budgets[category] = b

        # ── Step 3: persist new / updated budget to the DB ───────────────
        db.save_budget(self.user_id, category, limit, period, b.spent)
        # ─────────────────────────────────────────────────────────────────

    def get_period_start_date(self, period):
        now = datetime.now()
        if period == 'daily':
            return now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif period == 'weekly':
            return now - timedelta(days=now.weekday())
        elif period == 'monthly':
            return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        elif period == 'yearly':
            return now.replace(month=1, day=1, hour=0, minute=0, second=0,
                               microsecond=0)
        return now

    def get_category_expenses_since(self, category, start_date):
        total = 0
        for txn in self.transactions:
            if (txn['type'] == 'expense'
                    and txn['category'] == category
                    and datetime.strptime(
                        txn['timestamp'], '%Y-%m-%d %H:%M:%S'
                    ) >= start_date):
                total += txn['amount']
        return total

    # ── Step 5 ────────────────────────────────────────────────────────────
    def create_savings_goal(self, name, target_amount, deadline=None):
        """
        Create a new savings goal.

        Step 5: after storing the SavingsGoal object in the dict, call
        db.save_savings_goal() which uses INSERT OR IGNORE so calling
        this a second time for the same name is a safe no-op (it won't
        overwrite existing progress).
        """
        self.savings_goals[name] = SavingsGoal(name, target_amount, deadline)

        # ── Step 5: persist new goal to the DB ───────────────────────────
        db.save_savings_goal(self.user_id, name, target_amount, deadline)
        # ─────────────────────────────────────────────────────────────────

    # ── Step 6 ────────────────────────────────────────────────────────────
    def contribute_to_savings(self, goal_name, amount):
        """
        Add a contribution to a savings goal.

        Step 6: after updating the in-memory current_amount and completed
        flag, call db.update_savings_goal_contribution() so the running
        total and completed status survive a restart.
        """
        if goal_name not in self.savings_goals:
            return False

        goal = self.savings_goals[goal_name]

        self.balance                        -= amount
        self.accounts['main']['balance']    -= amount
        self.accounts['savings']['balance'] += amount

        goal.add_contribution(amount)

        if goal.completed:
            self._add_notification(
                'SAVINGS_GOAL_REACHED',
                {'goal': goal_name, 'amount': goal.target_amount}
            )

        # ── Step 6: persist updated contribution to the DB ───────────────
        db.update_savings_goal_contribution(
            self.user_id,
            goal_name,
            goal.current_amount,        # new running total (not the delta)
            1 if goal.completed else 0  # completed flag
        )
        # ─────────────────────────────────────────────────────────────────

        db.update_account_balance(
            self.user_id, 'main', self.accounts['main']['balance']
        )
        db.update_account_balance(
            self.user_id, 'savings', self.accounts['savings']['balance']
        )

        return True

    def add_recurring_transaction(self, name, amount, txn_type,
                                  frequency, category):
        # Use max-ID strategy to avoid collisions after deletions.
        # len() would give a number lower than the highest existing ID
        # whenever any recurring transactions have been deleted.
        existing = db.get_recurring(self.user_id)
        max_num = 0
        for row in existing:
            try:
                num = int(row['rec_id'].split('_')[1])
                if num > max_num:
                    max_num = num
            except (IndexError, ValueError):
                pass
        recurring_id = f"REC_{max_num + 1:03d}"

        rec = RecurringTransaction(name, amount, txn_type, frequency, category)
        self.recurring_transactions[recurring_id] = rec

        db.save_recurring(
            recurring_id, self.user_id, name, amount, txn_type,
            frequency, category,
            rec.next_due_date.strftime('%Y-%m-%d %H:%M:%S')
        )
        # Reload cache so in-memory dict stays in sync with DB
        self._load_recurring()


# ============================================================================
# AUTH WINDOW
# ============================================================================

class AuthApp:
    """
    Shows Login / Register UI before the main app.
    On success sets self.user_id and destroys the auth window.
    """

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Smart Budget – Login")
        self.root.resizable(False, False)
        self.user_id = None

        self._center(300, 380)
        self._build_ui()

    def _center(self, w, h):
        self.root.geometry(f"{w}x{h}")
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        self.root.geometry(f"+{(sw - w)//2}+{(sh - h)//2}")

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=20)
        outer.pack(fill=tk.BOTH, expand=True)

        ttk.Label(outer, text="💰 Smart Budget",
                  font=('Arial', 18, 'bold')).pack(pady=(0, 20))

        form = ttk.LabelFrame(outer, text="Login", padding=15)
        form.pack(fill=tk.X)

        ttk.Label(form, text="Username:").grid(row=0, column=0,
                                               sticky=tk.W, pady=4)
        self.username_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.username_var, width=24).grid(
            row=0, column=1, pady=4, padx=(8, 0))

        ttk.Label(form, text="Password:").grid(row=1, column=0,
                                               sticky=tk.W, pady=4)
        self.password_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.password_var,
                  show='*', width=24).grid(
            row=1, column=1, pady=4, padx=(8, 0))

        # Bind Enter key to login
        self.root.bind('<Return>', lambda e: self._login())

        ttk.Button(outer, text="Login", command=self._login,
                   width=20).pack(pady=(15, 4))
        ttk.Separator(outer, orient='horizontal').pack(fill=tk.X, pady=8)
        ttk.Label(outer, text="No account yet?",
                  font=('Arial', 9)).pack()
        ttk.Button(outer, text="Register", command=self._show_register,
                   width=20).pack(pady=4)

    def _login(self):
        username = self.username_var.get().strip()
        password = self.password_var.get()

        if not username or not password:
            messagebox.showerror("Error",
                                 "Please enter username and password.",
                                 parent=self.root)
            return

        user = db.get_user_by_username(username)
        if user is None or not _verify_password(password, user['password_hash']):
            messagebox.showerror("Login Failed",
                                 "Incorrect username or password.",
                                 parent=self.root)
            return

        self.user_id = user['user_id']
        self.root.destroy()

    def _show_register(self):
        reg = tk.Toplevel(self.root)
        reg.title("Register")
        reg.resizable(False, False)
        w, h = 320, 300
        sw = reg.winfo_screenwidth()
        sh = reg.winfo_screenheight()
        reg.geometry(f"{w}x{h}+{(sw - w)//2}+{(sh - h)//2}")
        reg.transient(self.root)
        reg.grab_set()

        outer = ttk.Frame(reg, padding=20)
        outer.pack(fill=tk.BOTH, expand=True)

        ttk.Label(outer, text="Create Account",
                  font=('Arial', 14, 'bold')).pack(pady=(0, 15))

        form = ttk.Frame(outer)
        form.pack()

        ttk.Label(form, text="Username:").grid(row=0, column=0,
                                               sticky=tk.W, pady=5)
        u_var = tk.StringVar()
        ttk.Entry(form, textvariable=u_var, width=22).grid(
            row=0, column=1, pady=5, padx=(8, 0))

        ttk.Label(form, text="Password:").grid(row=1, column=0,
                                               sticky=tk.W, pady=5)
        p_var = tk.StringVar()
        ttk.Entry(form, textvariable=p_var, show='*', width=22).grid(
            row=1, column=1, pady=5, padx=(8, 0))

        ttk.Label(form, text="Confirm:").grid(row=2, column=0,
                                              sticky=tk.W, pady=5)
        c_var = tk.StringVar()
        ttk.Entry(form, textvariable=c_var, show='*', width=22).grid(
            row=2, column=1, pady=5, padx=(8, 0))

        def do_register():
            username = u_var.get().strip()
            password = p_var.get()
            confirm  = c_var.get()

            if not username:
                messagebox.showerror("Error", "Username cannot be empty.",
                                     parent=reg)
                return
            if len(password) < 6:
                messagebox.showerror("Error",
                                     "Password must be at least 6 characters.",
                                     parent=reg)
                return
            if password != confirm:
                messagebox.showerror("Error", "Passwords do not match.",
                                     parent=reg)
                return
            if db.get_user_by_username(username):
                messagebox.showerror("Error", "Username already taken.",
                                     parent=reg)
                return

            db.add_user(username, _hash_password(password))
            messagebox.showinfo("Success",
                                f"Account '{username}' created. Please log in.",
                                parent=reg)
            reg.destroy()

        ttk.Button(outer, text="Create Account", command=do_register,
                   width=20).pack(pady=15)


# ============================================================================
# MAIN GUI
# ============================================================================

class BudgetGUI:
    def __init__(self, root: tk.Tk, user_id: int):
        self.root = root
        self.root.title("Smart Budget Management System")
        self.root.geometry("1000x700")
        self.center_window(self.root, 1000, 700)

        # Pass user_id into BudgetSystem so it loads/saves per-user data
        self.system = BudgetSystem(user_id)

        self.colors = {
            'bg':        '#f0f0f0',
            'primary':   '#2c3e50',
            'secondary': '#3498db',
            'success':   '#27ae60',
            'danger':    '#e74c3c',
            'warning':   '#f39c12',
        }
        self.root.configure(bg=self.colors['bg'])

        self.create_widgets()

        # Only show initial-balance dialog if balance is still zero
        if self.system.balance == 0.0 and not self.system.transactions:
            self.root.after(500, self.show_initial_balance_dialog)

        # Start periodic notification badge update (does NOT drain queue)
        self.root.after(1000, self.check_for_notifications)

    def center_window(self, window, width=None, height=None):
        if width and height:
            window.geometry(f"{width}x{height}")
        else:
            window.update_idletasks()
        sw = window.winfo_screenwidth()
        sh = window.winfo_screenheight()
        w  = width  or window.winfo_width()
        h  = height or window.winfo_height()
        window.geometry(f"+{(sw - w)//2}+{(sh - h)//2}")

    # ── Widget construction ───────────────────────────────────────────────

    def create_widgets(self):
        main_frame = ttk.Frame(self.root, padding="10")
        main_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main_frame.columnconfigure(1, weight=1)
        main_frame.rowconfigure(1, weight=1)

        self.create_sidebar(main_frame)
        self.create_center_panel(main_frame)
        self.create_status_bar(main_frame)

        # Populate tables now that ALL widgets (including status bar) exist
        self.update_all_displays()

    def create_sidebar(self, parent):
        sidebar = ttk.LabelFrame(parent, text="Quick Actions", padding="10")
        sidebar.grid(row=0, column=0, rowspan=2,
                     sticky=(tk.N, tk.S, tk.W), padx=(0, 10))

        balance_frame = ttk.Frame(sidebar)
        balance_frame.pack(fill=tk.X, pady=(0, 20))

        ttk.Label(balance_frame, text="Current Balance",
                  font=('Arial', 10, 'bold')).pack()
        ttk.Button(sidebar, text="⚡ Set Low Balance Alert",
                   command=self.show_set_low_balance_threshold,
                   width=20, padding=5).pack(pady=5)
        self.balance_label = ttk.Label(
            balance_frame, text="₹0.00",
            font=('Arial', 24, 'bold'),
            foreground=self.colors['success']
        )
        self.balance_label.pack()

        # ── Account selector (Member 7) ───────────────────────────────────
        acct_frame = ttk.LabelFrame(sidebar, text="Account", padding="5")
        acct_frame.pack(fill=tk.X, pady=(0, 8))

        self.account_var = tk.StringVar(
            value=self.system.current_account)
        self.account_combo = ttk.Combobox(
            acct_frame,
            textvariable=self.account_var,
            state='readonly',
            width=18,
        )
        self.account_combo['values'] = list(self.system.accounts.keys())
        self.account_combo.pack(side=tk.LEFT, padx=(0, 4))
        self.account_combo.bind('<<ComboboxSelected>>', self.on_account_change)

        ttk.Button(acct_frame, text="➕",
                   command=self.show_new_account_dialog,
                   width=3).pack(side=tk.LEFT)

        ttk.Button(acct_frame, text="🗑",
                   command=self.show_edit_accounts_dialog,
                   width=3).pack(side=tk.LEFT, padx=(2, 0))
        # ─────────────────────────────────────────────────────────────────

        btn_style = {'width': 20, 'padding': 10}

        ttk.Button(sidebar, text="➕ Add Income",
                   command=self.show_add_income, **btn_style).pack(pady=5)
        ttk.Button(sidebar, text="➖ Add Expense",
                   command=self.show_add_expense, **btn_style).pack(pady=5)

        ttk.Separator(sidebar, orient='horizontal').pack(fill=tk.X, pady=10)

        ttk.Button(sidebar, text="💰 Create Budget",
                   command=self.show_create_budget, **btn_style).pack(pady=5)
        ttk.Button(sidebar, text="🎯 Savings Goal",
                   command=self.show_create_savings, **btn_style).pack(pady=5)
        ttk.Button(sidebar, text="🔄 Recurring Payment",
                   command=self.show_add_recurring, **btn_style).pack(pady=5)

        ttk.Separator(sidebar, orient='horizontal').pack(fill=tk.X, pady=10)

        ttk.Button(sidebar, text="📊 View Reports",
                   command=self.show_reports, **btn_style).pack(pady=5)
        ttk.Button(sidebar, text="📈 View Graphs",
                   command=self.show_graphs, **btn_style).pack(pady=5)
        ttk.Button(sidebar, text="🔔 Notifications",
                   command=self.show_notifications, **btn_style).pack(pady=5)

        ttk.Separator(sidebar, orient='horizontal').pack(fill=tk.X, pady=10)

        ttk.Button(sidebar, text="📋 Sample Data",
                   command=self.create_sample_data, **btn_style).pack(pady=5)

    def create_center_panel(self, parent):
        center = ttk.Frame(parent)
        center.grid(row=0, column=1, rowspan=2,
                    sticky=(tk.N, tk.S, tk.E, tk.W))
        center.columnconfigure(0, weight=1)
        center.rowconfigure(1, weight=1)

        summary_frame = ttk.Frame(center)
        summary_frame.grid(row=0, column=0, sticky=(tk.W, tk.E),
                           pady=(0, 10))
        summary_frame.columnconfigure((0, 1, 2), weight=1)

        self.create_summary_card(summary_frame, "Total Income",
                                 "₹0.00", self.colors['success'],   0)
        self.create_summary_card(summary_frame, "Total Expenses",
                                 "₹0.00", self.colors['danger'],    1)
        self.create_summary_card(summary_frame, "Transactions",
                                 "0",     self.colors['secondary'], 2)

        self.notebook = ttk.Notebook(center)
        self.notebook.grid(row=1, column=0,
                           sticky=(tk.N, tk.S, tk.E, tk.W))

        self.create_transactions_tab()
        self.create_budgets_tab()
        self.create_savings_tab()
        self.create_recurring_tab()  # Member 8

    def create_summary_card(self, parent, title, value, color, column):
        card  = ttk.LabelFrame(parent, text=title, padding="10")
        card.grid(row=0, column=column, sticky=(tk.W, tk.E), padx=5)
        label = ttk.Label(card, text=value,
                          font=('Arial', 18, 'bold'), foreground=color)
        label.pack()
        if title == "Total Income":
            self.income_label    = label
        elif title == "Total Expenses":
            self.expenses_label  = label
        elif title == "Transactions":
            self.txn_count_label = label

    def create_transactions_tab(self):
        txn_frame = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(txn_frame, text="Transactions")

        search_frame = ttk.Frame(txn_frame)
        search_frame.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(search_frame, text="Search:").pack(
            side=tk.LEFT, padx=(0, 5))
        self.search_var = tk.StringVar()
        ttk.Entry(search_frame, textvariable=self.search_var,
                  width=30).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(search_frame, text="🔍 Search",
                   command=self.search_transactions).pack(side=tk.LEFT)

        columns = ('ID', 'Type', 'Amount', 'Category', 'Description', 'Date')
        self.txn_tree = ttk.Treeview(txn_frame, columns=columns,
                                     show='headings', height=15)
        for col in columns:
            self.txn_tree.heading(col, text=col)
            self.txn_tree.column(col, width=100)

        sb = ttk.Scrollbar(txn_frame, orient=tk.VERTICAL,
                           command=self.txn_tree.yview)
        self.txn_tree.configure(yscrollcommand=sb.set)
        self.txn_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

    def create_budgets_tab(self):
        budget_frame = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(budget_frame, text="Budgets")

        columns = ('Category', 'Spent', 'Limit', 'Remaining',
                   'Usage %', 'Status')
        self.budget_tree = ttk.Treeview(budget_frame, columns=columns,
                                        show='headings', height=15)
        for col in columns:
            self.budget_tree.heading(col, text=col)
            self.budget_tree.column(col, width=100)

        sb = ttk.Scrollbar(budget_frame, orient=tk.VERTICAL,
                           command=self.budget_tree.yview)
        self.budget_tree.configure(yscrollcommand=sb.set)
        self.budget_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

    def create_savings_tab(self):
        savings_frame = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(savings_frame, text="Savings Goals")

        columns = ('Goal', 'Current', 'Target', 'Remaining',
                   'Progress %', 'Status')
        self.savings_tree = ttk.Treeview(savings_frame, columns=columns,
                                         show='headings', height=15)
        for col in columns:
            self.savings_tree.heading(col, text=col)
            self.savings_tree.column(col, width=100)

        sb = ttk.Scrollbar(savings_frame, orient=tk.VERTICAL,
                           command=self.savings_tree.yview)
        self.savings_tree.configure(yscrollcommand=sb.set)
        self.savings_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

    # ========================================================================
    # RECURRING TAB  (Member 8)
    # ========================================================================

    def create_recurring_tab(self):
        rec_frame = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(rec_frame, text="Recurring")

        btn_frame = ttk.Frame(rec_frame)
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))

        ttk.Button(btn_frame, text="Add",
                   command=self.show_add_recurring_and_refresh).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_frame, text="Edit",
                   command=self.show_edit_recurring).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_frame, text="Delete",
                   command=self.delete_recurring).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_frame, text="Toggle Enable/Disable",
                   command=self.toggle_recurring).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_frame, text="Refresh",
                   command=self.refresh_recurring_tab).pack(side=tk.RIGHT, padx=4)

        columns = ('ID', 'Name', 'Amount', 'Type', 'Frequency',
                   'Category', 'Next Due', 'Status')
        self.rec_tree = ttk.Treeview(rec_frame, columns=columns,
                                     show='headings', height=14)

        col_widths = {'ID': 70, 'Name': 140, 'Amount': 80, 'Type': 70,
                      'Frequency': 80, 'Category': 100,
                      'Next Due': 140, 'Status': 80}
        for col in columns:
            self.rec_tree.heading(col, text=col)
            self.rec_tree.column(col, width=col_widths.get(col, 100))

        sb = ttk.Scrollbar(rec_frame, orient=tk.VERTICAL,
                           command=self.rec_tree.yview)
        self.rec_tree.configure(yscrollcommand=sb.set)
        self.rec_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

    def refresh_recurring_tab(self):
        self.system._load_recurring()
        for item in self.rec_tree.get_children():
            self.rec_tree.delete(item)
        for rec_id, rec in self.system.recurring_transactions.items():
            status   = "Enabled" if rec.enabled else "Disabled"
            next_due = rec.next_due_date.strftime('%Y-%m-%d %H:%M:%S')
            self.rec_tree.insert('', 'end', values=(
                rec_id,
                rec.name,
                f"Rs.{rec.amount:.2f}",
                rec.txn_type.capitalize(),
                rec.frequency.capitalize(),
                rec.category,
                next_due,
                status,
            ))

    def show_add_recurring_and_refresh(self):
        self.show_add_recurring(refresh_after=True)

    def show_edit_recurring(self):
        selected = self.rec_tree.selection()
        if not selected:
            messagebox.showwarning("No Selection",
                                   "Please select a recurring transaction to edit.")
            return

        values   = self.rec_tree.item(selected[0], 'values')
        rec_id   = values[0]
        cur_name = values[1]
        cur_amt  = values[2].replace('Rs.', '').strip()
        cur_type = values[3].lower()
        cur_freq = values[4].lower()
        cur_cat  = values[5]

        dialog = tk.Toplevel(self.root)
        dialog.title("Edit Recurring Transaction")
        dialog.geometry("400x400")
        self.center_window(dialog, 400, 400)
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="Edit Recurring Transaction",
                  font=('Arial', 14, 'bold')).pack(pady=10)

        form = ttk.Frame(dialog, padding="20")
        form.pack(fill=tk.BOTH, expand=True)

        ttk.Label(form, text="Name:").grid(row=0, column=0, sticky=tk.W, pady=5)
        name_var = tk.StringVar(value=cur_name)
        ttk.Entry(form, textvariable=name_var, width=30).grid(row=0, column=1, pady=5)

        ttk.Label(form, text="Amount:").grid(row=1, column=0, sticky=tk.W, pady=5)
        amount_var = tk.StringVar(value=cur_amt)
        ttk.Entry(form, textvariable=amount_var, width=30).grid(row=1, column=1, pady=5)

        ttk.Label(form, text="Type:").grid(row=2, column=0, sticky=tk.W, pady=5)
        type_var = tk.StringVar(value=cur_type)
        ttk.Combobox(form, textvariable=type_var,
                     values=('income', 'expense'), width=28).grid(row=2, column=1, pady=5)

        ttk.Label(form, text="Frequency:").grid(row=3, column=0, sticky=tk.W, pady=5)
        freq_var = tk.StringVar(value=cur_freq)
        ttk.Combobox(form, textvariable=freq_var,
                     values=('daily', 'weekly', 'monthly', 'yearly'),
                     width=28).grid(row=3, column=1, pady=5)

        ttk.Label(form, text="Category:").grid(row=4, column=0, sticky=tk.W, pady=5)
        cat_var = tk.StringVar(value=cur_cat)
        ttk.Entry(form, textvariable=cat_var, width=30).grid(row=4, column=1, pady=5)

        def save_edit():
            try:
                name     = name_var.get().strip()
                amount   = float(amount_var.get())
                txn_type = type_var.get()
                freq     = freq_var.get()
                category = cat_var.get().strip() or "Recurring"

                if not name:
                    messagebox.showerror("Error", "Please enter a name"); return
                if amount <= 0:
                    messagebox.showerror("Error", "Amount must be positive"); return
                if not txn_type:
                    messagebox.showerror("Error", "Please select a type"); return
                if not freq:
                    messagebox.showerror("Error", "Please select a frequency"); return

                temp     = RecurringTransaction(name, amount, txn_type, freq,
                                                category, start_date=datetime.now())
                next_due = temp._calculate_next_due().strftime('%Y-%m-%d %H:%M:%S')

                db.save_recurring(rec_id, self.system.user_id, name, amount,
                                  txn_type, freq, category, next_due)
                self.refresh_recurring_tab()
                messagebox.showinfo("Success", f"Recurring transaction '{name}' updated.")
                dialog.destroy()
            except ValueError:
                messagebox.showerror("Error", "Please enter a valid amount")
            except Exception as e:
                messagebox.showerror("Error", f"Could not update: {e}")

        ttk.Button(form, text="Save Changes",
                   command=save_edit).grid(row=5, column=0, columnspan=2, pady=20)

    def delete_recurring(self):
        selected = self.rec_tree.selection()
        if not selected:
            messagebox.showwarning("No Selection",
                                   "Please select a recurring transaction to delete.")
            return

        values = self.rec_tree.item(selected[0], 'values')
        rec_id = values[0]
        name   = values[1]

        if not messagebox.askyesno("Confirm Delete",
                                   f"Delete recurring transaction '{name}'?\n"
                                   "This cannot be undone."):
            return

        try:
            db.delete_recurring(rec_id)
            self.refresh_recurring_tab()
            self.status_label.config(text=f"Deleted recurring: {name}")
        except Exception as e:
            messagebox.showerror("Error", f"Could not delete: {e}")

    def toggle_recurring(self):
        selected = self.rec_tree.selection()
        if not selected:
            messagebox.showwarning("No Selection",
                                   "Please select a recurring transaction to toggle.")
            return

        values            = self.rec_tree.item(selected[0], 'values')
        rec_id            = values[0]
        name              = values[1]
        currently_enabled = (values[7] == "Enabled")
        new_val           = 0 if currently_enabled else 1

        try:
            db.set_recurring_enabled(rec_id, new_val)
            self.refresh_recurring_tab()
            state = "enabled" if new_val else "disabled"
            self.status_label.config(text=f"Recurring '{name}' {state}.")
        except Exception as e:
            messagebox.showerror("Error", f"Could not toggle: {e}")


    def create_status_bar(self, parent):
        status_frame = ttk.Frame(parent)
        status_frame.grid(row=2, column=0, columnspan=2,
                          sticky=(tk.W, tk.E), pady=(10, 0))
        self.status_label = ttk.Label(status_frame, text="Ready",
                                      relief=tk.SUNKEN, anchor=tk.W)
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.notification_label = ttk.Label(
            status_frame, text="🔔 0 notifications",
            foreground=self.colors['warning'], cursor="hand2"
        )
        self.notification_label.pack(side=tk.RIGHT, padx=10)
        self.notification_label.bind(
            "<Button-1>", lambda e: self.show_notifications()
        )

    # ── Graph methods ─────────────────────────────────────────────────────

    def show_graphs(self):
        """
        Open the Financial Analysis window with filter controls (date range
        and account) above a tabbed notebook of six charts.

        Filter bar
        ----------
        - Start Date / End Date : Entry widgets (YYYY-MM-DD).  Both empty
          means "show all dates".
        - Account dropdown      : populated from self.system.accounts plus
          an "All Accounts" option.
        - Refresh button        : re-draws every tab using the current
          filter values.

        Refresh strategy: the entire notebook is cleared and all tabs are
        recreated on every Refresh click.  This avoids complex Figure
        updates while keeping the code straightforward.
        """
        dialog = tk.Toplevel(self.root)
        dialog.title("Financial Analysis - Graphical Reports")
        dialog.geometry("1000x750")
        self.center_window(dialog, 1000, 750)
        dialog.transient(self.root)

        # ── Filter bar ────────────────────────────────────────────────────
        filter_frame = ttk.LabelFrame(dialog, text="Filters", padding=8)
        filter_frame.pack(fill=tk.X, padx=10, pady=(8, 0))

        # Start date
        ttk.Label(filter_frame, text="Start Date (YYYY-MM-DD):").grid(
            row=0, column=0, sticky=tk.W, padx=(0, 4))
        start_var = tk.StringVar()
        ttk.Entry(filter_frame, textvariable=start_var, width=14).grid(
            row=0, column=1, padx=(0, 16))

        # End date
        ttk.Label(filter_frame, text="End Date (YYYY-MM-DD):").grid(
            row=0, column=2, sticky=tk.W, padx=(0, 4))
        end_var = tk.StringVar()
        ttk.Entry(filter_frame, textvariable=end_var, width=14).grid(
            row=0, column=3, padx=(0, 16))

        # Account dropdown
        ttk.Label(filter_frame, text="Account:").grid(
            row=0, column=4, sticky=tk.W, padx=(0, 4))
        account_var = tk.StringVar(value="All Accounts")
        account_names = ["All Accounts"] + list(self.system.accounts.keys())
        acct_combo = ttk.Combobox(
            filter_frame, textvariable=account_var,
            values=account_names, width=16, state='readonly'
        )
        acct_combo.grid(row=0, column=5, padx=(0, 16))

        # ── Notebook (created here; rebuilt on Refresh) ────────────────────
        notebook_holder = ttk.Frame(dialog)
        notebook_holder.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)

        # Internal helper — (re)builds all tabs inside notebook_holder
        def _build_tabs():
            # Remove any existing notebook child
            for w in notebook_holder.winfo_children():
                w.destroy()

            # ── Validate / parse filter values ────────────────────────────
            start_raw = start_var.get().strip()
            end_raw   = end_var.get().strip()
            account   = account_var.get()
            if account == "All Accounts":
                account = None          # None → no account filter

            start_dt = None
            end_dt   = None
            if start_raw:
                try:
                    start_dt = datetime.strptime(start_raw, '%Y-%m-%d')
                except ValueError:
                    messagebox.showerror(
                        "Invalid Date",
                        f"Start date '{start_raw}' is not in YYYY-MM-DD format.",
                        parent=dialog
                    )
                    return
            if end_raw:
                try:
                    # Include the entire end day by setting time to 23:59:59
                    end_dt = datetime.strptime(end_raw, '%Y-%m-%d').replace(
                        hour=23, minute=59, second=59)
                except ValueError:
                    messagebox.showerror(
                        "Invalid Date",
                        f"End date '{end_raw}' is not in YYYY-MM-DD format.",
                        parent=dialog
                    )
                    return
            if start_dt and end_dt and start_dt > end_dt:
                messagebox.showerror(
                    "Invalid Range",
                    "Start date must be on or before end date.",
                    parent=dialog
                )
                return

            # ── Fetch filtered transactions ────────────────────────────────
            # Strategy: fetch by account first (DB call), then filter by
            # date in Python.  Simple, correct, and fast enough for the
            # dataset sizes expected in this project.
            if account:
                raw_rows = db.get_transactions_by_account(
                    self.system.user_id, account)
            else:
                raw_rows = db.get_transactions(self.system.user_id)

            # Apply date range in Python
            filtered = []
            for row in raw_rows:
                try:
                    ts = datetime.strptime(row['timestamp'],
                                          '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    continue
                if start_dt and ts < start_dt:
                    continue
                if end_dt and ts > end_dt:
                    continue
                filtered.append(row)

            # ── Rebuild the notebook ──────────────────────────────────────
            graph_notebook = ttk.Notebook(notebook_holder)
            graph_notebook.pack(fill=tk.BOTH, expand=True)

            self.create_category_pie_chart(
                graph_notebook, filtered)
            self.create_monthly_trends_chart(
                graph_notebook, filtered)
            self.create_budget_vs_actual_chart(
                graph_notebook, filtered)
            self.create_income_expense_comparison(
                graph_notebook, filtered)
            self.create_savings_progress_chart(graph_notebook)
            self.create_cash_flow_chart(
                graph_notebook, filtered)

        # Refresh button
        ttk.Button(filter_frame, text="🔄 Refresh",
                   command=_build_tabs).grid(row=0, column=6, padx=(0, 4))

        # Draw the initial view (no filters applied)
        _build_tabs()

    # ── Helper: get_filtered_transactions ─────────────────────────────────

    def _get_filtered_transactions(self, start_date=None, end_date=None,
                                   account=None):
        """
        Return a list of transaction dicts filtered by date range and/or
        account.  All parameters are optional; omitting them returns every
        transaction for the logged-in user.

        Parameters
        ----------
        start_date : datetime or None — inclusive lower bound
        end_date   : datetime or None — inclusive upper bound
        account    : str or None      — exact account name, or None for all

        This helper exists so each chart method can call it independently
        when default arguments are used (e.g. for backward compatibility).
        """
        if account:
            rows = db.get_transactions_by_account(self.system.user_id, account)
        else:
            rows = db.get_transactions(self.system.user_id)

        if start_date is None and end_date is None:
            return rows

        filtered = []
        for row in rows:
            try:
                ts = datetime.strptime(row['timestamp'], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                continue
            if start_date and ts < start_date:
                continue
            if end_date and ts > end_date:
                continue
            filtered.append(row)
        return filtered

    # ── Chart methods ──────────────────────────────────────────────────────
    # Each method now accepts an optional `transactions` parameter.
    # When called from show_graphs() the pre-filtered list is passed in.
    # When called without arguments (e.g. from other code) the full
    # transaction list for the user is used — preserving backward
    # compatibility.

    def create_category_pie_chart(self, notebook, transactions=None,
                                   start_date=None, end_date=None,
                                   account=None):
        """
        Pie chart of expense distribution by category.

        Parameters
        ----------
        transactions : pre-filtered list of row dicts, or None to fetch
                       using start_date / end_date / account.
        """
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Expense Categories")

        if transactions is None:
            transactions = self._get_filtered_transactions(
                start_date, end_date, account)

        category_expenses = {}
        for txn in transactions:
            if txn['type'] == 'expense':
                cat = txn['category'] or 'Uncategorised'
                category_expenses[cat] = (
                    category_expenses.get(cat, 0) + txn['amount']
                )

        if not category_expenses:
            ttk.Label(frame, text="No expense data for selected filters",
                      font=('Arial', 12)).pack(pady=50)
            return

        fig = Figure(figsize=(10, 6), dpi=100)
        ax  = fig.add_subplot(111)
        categories = list(category_expenses.keys())
        amounts    = list(category_expenses.values())
        colors     = plt.cm.Set3(np.linspace(0, 1, len(categories)))
        wedges, texts, autotexts = ax.pie(
            amounts, labels=categories, autopct='%1.1f%%',
            colors=colors, startangle=90
        )
        ax.set_title('Expense Distribution by Category',
                     fontsize=16, fontweight='bold')
        for at in autotexts:
            at.set_color('white')
            at.set_fontweight('bold')

        canvas = FigureCanvasTkAgg(fig, frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    def create_monthly_trends_chart(self, notebook, transactions=None,
                                     start_date=None, end_date=None,
                                     account=None):
        """
        Line chart of monthly income vs expenses.

        Parameters
        ----------
        transactions : pre-filtered list of row dicts, or None to fetch
                       using start_date / end_date / account.
        """
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Monthly Trends")

        if transactions is None:
            transactions = self._get_filtered_transactions(
                start_date, end_date, account)

        monthly_data = {}
        for txn in transactions:
            try:
                date = datetime.strptime(txn['timestamp'],
                                         '%Y-%m-%d %H:%M:%S')
            except ValueError:
                continue
            mk = date.strftime('%Y-%m')
            if mk not in monthly_data:
                monthly_data[mk] = {'income': 0, 'expenses': 0}
            if txn['type'] == 'income':
                monthly_data[mk]['income']   += txn['amount']
            else:
                monthly_data[mk]['expenses'] += txn['amount']

        if not monthly_data:
            ttk.Label(frame, text="No transaction data for selected filters",
                      font=('Arial', 12)).pack(pady=50)
            return

        sorted_months = sorted(monthly_data.keys())
        fig = Figure(figsize=(10, 6), dpi=100)
        ax  = fig.add_subplot(111)
        months   = [datetime.strptime(m, '%Y-%m').strftime('%b %Y')
                    for m in sorted_months]
        income   = [monthly_data[m]['income']   for m in sorted_months]
        expenses = [monthly_data[m]['expenses'] for m in sorted_months]

        ax.plot(months, income,   marker='o', linewidth=2,
                label='Income',   color='green')
        ax.plot(months, expenses, marker='s', linewidth=2,
                label='Expenses', color='red')
        ax.set_title('Monthly Income vs Expenses',
                     fontsize=16, fontweight='bold')
        ax.set_xlabel('Month')
        ax.set_ylabel('Amount (₹)')
        ax.legend()
        ax.grid(True, alpha=0.3)
        plt.setp(ax.get_xticklabels(), rotation=45, ha='right')

        canvas = FigureCanvasTkAgg(fig, frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    def create_budget_vs_actual_chart(self, notebook, transactions=None,
                                       start_date=None, end_date=None,
                                       account=None):
        """
        Bar chart of budget limit vs actual spending per category.

        When a date/account filter is active, actual spending is
        recalculated from the filtered transactions so the chart
        reflects only the selected period/account rather than the
        cumulative budget.spent stored in the DB.

        Parameters
        ----------
        transactions : pre-filtered list of row dicts, or None to fetch
                       using start_date / end_date / account.
        """
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Budget vs Actual")

        if not self.system.budgets:
            ttk.Label(frame, text="No budget data available",
                      font=('Arial', 12)).pack(pady=50)
            return

        if transactions is None:
            transactions = self._get_filtered_transactions(
                start_date, end_date, account)

        # Recalculate actual spending per category from filtered transactions
        actual_by_cat = {}
        for txn in transactions:
            if txn['type'] == 'expense':
                cat = txn['category'] or 'Uncategorised'
                actual_by_cat[cat] = actual_by_cat.get(cat, 0) + txn['amount']

        fig = Figure(figsize=(10, 6), dpi=100)
        ax  = fig.add_subplot(111)
        categories    = list(self.system.budgets.keys())
        budget_limits = [self.system.budgets[c].limit for c in categories]
        # Use filtered actual if available; fall back to 0 when no filtered
        # transactions exist for a category.
        actual_spending = [actual_by_cat.get(c, 0) for c in categories]

        x     = np.arange(len(categories))
        width = 0.35
        bars1 = ax.bar(x - width/2, budget_limits,   width,
                       label='Budget Limit',    color='lightblue')
        bars2 = ax.bar(x + width/2, actual_spending, width,
                       label='Actual Spending', color='salmon')

        ax.set_title('Budget vs Actual Spending by Category',
                     fontsize=16, fontweight='bold')
        ax.set_xlabel('Categories')
        ax.set_ylabel('Amount (₹)')
        ax.set_xticks(x)
        ax.set_xticklabels(categories, rotation=45, ha='right')
        ax.legend()
        ax.grid(True, alpha=0.3)

        for bar in list(bars1) + list(bars2):
            h = bar.get_height()
            ax.text(bar.get_x() + bar.get_width()/2., h,
                    f'₹{h:.0f}', ha='center', va='bottom')

        canvas = FigureCanvasTkAgg(fig, frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    def create_income_expense_comparison(self, notebook, transactions=None,
                                          start_date=None, end_date=None,
                                          account=None):
        """
        Bar chart showing total income, total expenses, and net for the
        filtered period.

        Parameters
        ----------
        transactions : pre-filtered list of row dicts, or None to fetch
                       using start_date / end_date / account.
        """
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Income vs Expenses")

        if transactions is None:
            transactions = self._get_filtered_transactions(
                start_date, end_date, account)

        if not transactions:
            ttk.Label(frame, text="No transaction data for selected filters",
                      font=('Arial', 12)).pack(pady=50)
            return

        total_income   = sum(t['amount'] for t in transactions
                             if t['type'] == 'income')
        total_expenses = sum(t['amount'] for t in transactions
                             if t['type'] == 'expense')
        net            = total_income - total_expenses

        fig = Figure(figsize=(10, 6), dpi=100)
        ax  = fig.add_subplot(111)
        labels     = ['Income', 'Expenses', 'Net']
        values     = [total_income, total_expenses, net]
        bar_colors = ['green', 'red', 'blue' if net >= 0 else 'orange']
        bars = ax.bar(labels, values, color=bar_colors, alpha=0.7)
        ax.set_title('Income vs Expenses Overview',
                     fontsize=16, fontweight='bold')
        ax.set_ylabel('Amount (₹)')
        ax.grid(True, alpha=0.3)
        for bar in bars:
            h = bar.get_height()
            ax.text(bar.get_x() + bar.get_width()/2., h,
                    f'₹{h:.2f}', ha='center', va='bottom',
                    fontweight='bold')

        canvas = FigureCanvasTkAgg(fig, frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    def create_savings_progress_chart(self, notebook):
        """
        Horizontal bar chart of savings goal progress.

        This chart is not filtered by date/account because savings goals
        are user-level aggregates (not tied to individual transactions).
        """
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Savings Progress")

        if not self.system.savings_goals:
            ttk.Label(frame, text="No savings goals available",
                      font=('Arial', 12)).pack(pady=50)
            return

        fig = Figure(figsize=(10, 6), dpi=100)
        ax  = fig.add_subplot(111)
        goals           = list(self.system.savings_goals.keys())
        current_amounts = [self.system.savings_goals[g].current_amount
                           for g in goals]
        target_amounts  = [self.system.savings_goals[g].target_amount
                           for g in goals]
        progress_pcts   = [self.system.savings_goals[g].get_progress_percentage()
                           for g in goals]

        y_pos = np.arange(len(goals))
        bars  = ax.barh(y_pos, current_amounts, height=0.6,
                        label='Current', color='lightgreen')
        ax.barh(y_pos, target_amounts, height=0.3,
                label='Target', color='darkgreen', alpha=0.5)
        ax.set_title('Savings Goals Progress',
                     fontsize=16, fontweight='bold')
        ax.set_xlabel('Amount (₹)')
        ax.set_yticks(y_pos)
        ax.set_yticklabels(goals)
        ax.legend()
        ax.grid(True, alpha=0.3)
        for bar, pct in zip(bars, progress_pcts):
            w = bar.get_width()
            ax.text(w, bar.get_y() + bar.get_height()/2.,
                    f'{pct:.1f}%', ha='left', va='center',
                    fontweight='bold')

        canvas = FigureCanvasTkAgg(fig, frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    def create_cash_flow_chart(self, notebook, transactions=None,
                                start_date=None, end_date=None,
                                account=None):
        """
        NEW CHART – Daily Net Cash Flow (income minus expenses per day).

        Shows a bar chart where each bar represents a calendar day.
        Green bars = net positive (more income than expenses that day).
        Red bars   = net negative (more expenses than income that day).
        A cumulative net line is overlaid on a secondary y-axis.

        Parameters
        ----------
        transactions : pre-filtered list of row dicts, or None to fetch
                       using start_date / end_date / account.
        """
        frame = ttk.Frame(notebook)
        notebook.add(frame, text="Cash Flow")

        if transactions is None:
            transactions = self._get_filtered_transactions(
                start_date, end_date, account)

        if not transactions:
            ttk.Label(frame, text="No transaction data for selected filters",
                      font=('Arial', 12)).pack(pady=50)
            return

        # Aggregate net per calendar day
        daily_net = {}
        for txn in transactions:
            try:
                day = datetime.strptime(
                    txn['timestamp'], '%Y-%m-%d %H:%M:%S').strftime('%Y-%m-%d')
            except ValueError:
                continue
            delta = txn['amount'] if txn['type'] == 'income' else -txn['amount']
            daily_net[day] = daily_net.get(day, 0) + delta

        if not daily_net:
            ttk.Label(frame, text="No data to display",
                      font=('Arial', 12)).pack(pady=50)
            return

        sorted_days = sorted(daily_net.keys())
        net_values  = [daily_net[d] for d in sorted_days]

        # Cumulative net
        cumulative = []
        running    = 0.0
        for v in net_values:
            running += v
            cumulative.append(running)

        # Display labels — show every day if ≤ 30, otherwise weekly ticks
        display_labels = [
            datetime.strptime(d, '%Y-%m-%d').strftime('%d %b')
            for d in sorted_days
        ]

        fig = Figure(figsize=(10, 6), dpi=100)
        ax1 = fig.add_subplot(111)

        bar_colors = ['#27ae60' if v >= 0 else '#e74c3c' for v in net_values]
        x_pos = np.arange(len(sorted_days))
        ax1.bar(x_pos, net_values, color=bar_colors, alpha=0.8,
                label='Daily Net')
        ax1.axhline(0, color='black', linewidth=0.8, linestyle='--')
        ax1.set_ylabel('Daily Net (₹)', color='black')
        ax1.set_title('Daily Cash Flow', fontsize=16, fontweight='bold')
        ax1.grid(True, alpha=0.3)

        # Secondary axis for cumulative line
        ax2 = ax1.twinx()
        ax2.plot(x_pos, cumulative, color='#2980b9', linewidth=2,
                 marker='', label='Cumulative Net')
        ax2.set_ylabel('Cumulative Net (₹)', color='#2980b9')
        ax2.tick_params(axis='y', labelcolor='#2980b9')

        # X-axis tick management — avoid overcrowding
        step = max(1, len(sorted_days) // 20)
        ax1.set_xticks(x_pos[::step])
        ax1.set_xticklabels(display_labels[::step], rotation=45, ha='right')

        # Combined legend
        handles1, labels1 = ax1.get_legend_handles_labels()
        handles2, labels2 = ax2.get_legend_handles_labels()
        ax1.legend(handles1 + handles2, labels1 + labels2,
                   loc='upper left')

        fig.tight_layout()
        canvas = FigureCanvasTkAgg(fig, frame)
        canvas.draw()
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    # ── Dialog windows ────────────────────────────────────────────────────

    def show_initial_balance_dialog(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Set Initial Balance")
        self.center_window(dialog, 400, 200)
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="Welcome! Set your initial balance:",
                  font=('Arial', 12)).pack(pady=20)
        amount_var = tk.StringVar(value="0.00")
        ttk.Entry(dialog, textvariable=amount_var, font=('Arial', 14),
                  width=15, justify='center').pack(pady=10)

        def set_balance():
            try:
                amount = float(amount_var.get())
                if amount < 0:
                    messagebox.showerror("Error",
                                         "Balance cannot be negative",
                                         parent=dialog)
                    return
                self.system.set_initial_balance(amount)
                self.update_all_displays()
                self.status_label.config(
                    text=f"Initial balance set to ₹{amount:.2f}")
                dialog.destroy()
            except ValueError:
                messagebox.showerror("Error",
                                     "Please enter a valid number",
                                     parent=dialog)

        ttk.Button(dialog, text="Set Balance",
                   command=set_balance).pack(pady=10)

    def show_set_low_balance_threshold(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Set Low Balance Alert")
        self.center_window(dialog, 400, 250)
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="Set Low Balance Alert Threshold",
                  font=('Arial', 12, 'bold')).pack(pady=20)
        ttk.Label(dialog,
                  text="Alert me when balance drops below:").pack(pady=10)
        threshold_var = tk.StringVar(
            value=str(self.system.low_balance_threshold))
        ttk.Entry(dialog, textvariable=threshold_var,
                  font=('Arial', 14), width=15,
                  justify='center').pack(pady=10)

        def set_threshold():
            try:
                threshold = float(threshold_var.get())
                if threshold < 0:
                    messagebox.showerror("Error",
                                         "Threshold cannot be negative",
                                         parent=dialog)
                    return
                self.system.set_low_balance_threshold(threshold)
                self.system.low_balance_warned = False
                messagebox.showinfo(
                    "Success",
                    f"Low balance alert set for balances below "
                    f"₹{threshold:.2f}",
                    parent=dialog
                )
                dialog.destroy()
            except ValueError:
                messagebox.showerror("Error",
                                     "Please enter a valid number",
                                     parent=dialog)

        ttk.Button(dialog, text="Set Threshold",
                   command=set_threshold).pack(pady=10)

    def show_add_income(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Add Income")
        self.center_window(dialog, 400, 350)
        dialog.transient(self.root)

        ttk.Label(dialog, text="Add Income Transaction",
                  font=('Arial', 14, 'bold')).pack(pady=10)
        form_frame = ttk.Frame(dialog, padding="20")
        form_frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(form_frame, text="Amount:").grid(
            row=0, column=0, sticky=tk.W, pady=5)
        amount_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=amount_var,
                  width=30).grid(row=0, column=1, pady=5)

        ttk.Label(form_frame, text="Category:").grid(
            row=1, column=0, sticky=tk.W, pady=5)
        category_var = tk.StringVar()
        cat_combo = ttk.Combobox(form_frame, textvariable=category_var,
                                 width=28)
        cat_combo['values'] = ('Salary', 'Freelance', 'Investment',
                               'Bonus', 'Other')
        cat_combo.grid(row=1, column=1, pady=5)

        ttk.Label(form_frame, text="Description:").grid(
            row=2, column=0, sticky=tk.W, pady=5)
        desc_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=desc_var,
                  width=30).grid(row=2, column=1, pady=5)

        def add_income():
            try:
                amount   = float(amount_var.get())
                category = category_var.get() or "Income"
                if amount <= 0:
                    messagebox.showerror("Error",
                                         "Amount must be positive",
                                         parent=dialog)
                    return
                txn_id = self.system.add_transaction(
                    'income', amount, category, desc_var.get())
                self.update_all_displays()
                messagebox.showinfo(
                    "Success",
                    f"Income added: ₹{amount:.2f}\nTransaction ID: {txn_id}",
                    parent=dialog
                )
                dialog.destroy()
            except ValueError:
                messagebox.showerror("Error",
                                     "Please enter a valid amount",
                                     parent=dialog)

        ttk.Button(form_frame, text="Add Income",
                   command=add_income).grid(row=3, column=0,
                                            columnspan=2, pady=20)

    def show_add_expense(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Add Expense")
        self.center_window(dialog, 400, 350)
        dialog.transient(self.root)

        ttk.Label(dialog, text="Add Expense Transaction",
                  font=('Arial', 14, 'bold')).pack(pady=10)
        form_frame = ttk.Frame(dialog, padding="20")
        form_frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(form_frame, text="Amount:").grid(
            row=0, column=0, sticky=tk.W, pady=5)
        amount_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=amount_var,
                  width=30).grid(row=0, column=1, pady=5)

        ttk.Label(form_frame, text="Category:").grid(
            row=1, column=0, sticky=tk.W, pady=5)
        category_var = tk.StringVar()
        cat_combo = ttk.Combobox(form_frame, textvariable=category_var,
                                 width=28)
        cat_combo['values'] = ('Food', 'Rent', 'Transport', 'Entertainment',
                               'Utilities', 'Healthcare', 'Shopping', 'Other')
        cat_combo.grid(row=1, column=1, pady=5)

        ttk.Label(form_frame, text="Description:").grid(
            row=2, column=0, sticky=tk.W, pady=5)
        desc_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=desc_var,
                  width=30).grid(row=2, column=1, pady=5)

        def add_expense():
            try:
                amount   = float(amount_var.get())
                category = category_var.get() or "Expense"
                if amount <= 0:
                    messagebox.showerror("Error",
                                         "Amount must be positive",
                                         parent=dialog)
                    return
                txn_id = self.system.add_transaction(
                    'expense', amount, category, desc_var.get())
                self.update_all_displays()
                messagebox.showinfo(
                    "Success",
                    f"Expense added: ₹{amount:.2f}\n"
                    f"Transaction ID: {txn_id}",
                    parent=dialog
                )
                dialog.destroy()
            except ValueError:
                messagebox.showerror("Error",
                                     "Please enter a valid amount",
                                     parent=dialog)

        ttk.Button(form_frame, text="Add Expense",
                   command=add_expense).grid(row=3, column=0,
                                             columnspan=2, pady=20)

    def show_create_budget(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Create Budget")
        self.center_window(dialog, 400, 300)
        dialog.transient(self.root)

        ttk.Label(dialog, text="Create Category Budget",
                  font=('Arial', 14, 'bold')).pack(pady=10)
        form_frame = ttk.Frame(dialog, padding="20")
        form_frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(form_frame, text="Category:").grid(
            row=0, column=0, sticky=tk.W, pady=5)
        category_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=category_var,
                  width=30).grid(row=0, column=1, pady=5)

        ttk.Label(form_frame, text="Limit:").grid(
            row=1, column=0, sticky=tk.W, pady=5)
        limit_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=limit_var,
                  width=30).grid(row=1, column=1, pady=5)

        ttk.Label(form_frame, text="Period:").grid(
            row=2, column=0, sticky=tk.W, pady=5)
        period_var  = tk.StringVar(value="monthly")
        period_combo = ttk.Combobox(form_frame, textvariable=period_var,
                                    width=28)
        period_combo['values'] = ('daily', 'weekly', 'monthly', 'yearly')
        period_combo.grid(row=2, column=1, pady=5)

        def create_budget():
            try:
                category = category_var.get().strip()
                limit    = float(limit_var.get())
                period   = period_var.get()

                if not category:
                    messagebox.showerror("Error",
                                         "Please enter a category",
                                         parent=dialog)
                    return
                if limit <= 0:
                    messagebox.showerror("Error",
                                         "Limit must be positive",
                                         parent=dialog)
                    return

                self.system.create_budget(category, limit, period)
                self.update_all_displays()
                messagebox.showinfo(
                    "Success",
                    f"Budget created for {category}: ₹{limit:.2f}/{period}",
                    parent=dialog
                )
                dialog.destroy()
            except ValueError:
                messagebox.showerror("Error",
                                     "Please enter a valid limit",
                                     parent=dialog)

        ttk.Button(form_frame, text="Create Budget",
                   command=create_budget).grid(row=3, column=0,
                                               columnspan=2, pady=20)

    def show_create_savings(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Create Savings Goal")
        self.center_window(dialog, 400, 300)
        dialog.transient(self.root)

        ttk.Label(dialog, text="Create Savings Goal",
                  font=('Arial', 14, 'bold')).pack(pady=10)
        form_frame = ttk.Frame(dialog, padding="20")
        form_frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(form_frame, text="Goal Name:").grid(
            row=0, column=0, sticky=tk.W, pady=5)
        name_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=name_var,
                  width=30).grid(row=0, column=1, pady=5)

        ttk.Label(form_frame, text="Target Amount:").grid(
            row=1, column=0, sticky=tk.W, pady=5)
        target_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=target_var,
                  width=30).grid(row=1, column=1, pady=5)

        def create_goal():
            try:
                name   = name_var.get().strip()
                target = float(target_var.get())
                if not name:
                    messagebox.showerror("Error",
                                         "Please enter a goal name",
                                         parent=dialog)
                    return
                if target <= 0:
                    messagebox.showerror("Error",
                                         "Target must be positive",
                                         parent=dialog)
                    return
                self.system.create_savings_goal(name, target)
                self.update_all_displays()
                messagebox.showinfo(
                    "Success",
                    f"Savings goal '{name}' created: ₹{target:.2f}",
                    parent=dialog
                )
                dialog.destroy()
            except ValueError:
                messagebox.showerror("Error",
                                     "Please enter a valid amount",
                                     parent=dialog)

        ttk.Button(form_frame, text="Create Goal",
                   command=create_goal).grid(row=2, column=0,
                                             columnspan=2, pady=20)

        def show_contribute():
            if not self.system.savings_goals:
                messagebox.showwarning("No Goals",
                                       "Please create a savings goal first",
                                       parent=dialog)
                return

            contrib_dialog = tk.Toplevel(dialog)
            contrib_dialog.title("Contribute to Savings")
            self.center_window(contrib_dialog, 350, 250)
            contrib_dialog.transient(dialog)
            contrib_dialog.grab_set()

            ttk.Label(contrib_dialog, text="Contribute to Goal",
                      font=('Arial', 12, 'bold')).pack(pady=10)
            contrib_frame = ttk.Frame(contrib_dialog, padding="20")
            contrib_frame.pack()

            ttk.Label(contrib_frame, text="Goal:").grid(
                row=0, column=0, sticky=tk.W, pady=5)
            goal_var   = tk.StringVar()
            goal_combo = ttk.Combobox(contrib_frame, textvariable=goal_var,
                                      width=25)
            goal_combo['values'] = list(self.system.savings_goals.keys())
            goal_combo.grid(row=0, column=1, pady=5)

            ttk.Label(contrib_frame, text="Amount:").grid(
                row=1, column=0, sticky=tk.W, pady=5)
            amount_var = tk.StringVar()
            ttk.Entry(contrib_frame, textvariable=amount_var,
                      width=27).grid(row=1, column=1, pady=5)

            def contribute():
                try:
                    goal   = goal_var.get()
                    amount = float(amount_var.get())
                    if not goal:
                        messagebox.showerror("Error",
                                             "Please select a goal",
                                             parent=contrib_dialog)
                        return
                    if amount <= 0:
                        messagebox.showerror("Error",
                                             "Amount must be positive",
                                             parent=contrib_dialog)
                        return
                    success = self.system.contribute_to_savings(goal, amount)
                    if success:
                        self.update_all_displays()
                        messagebox.showinfo(
                            "Success",
                            f"₹{amount:.2f} contributed to {goal}",
                            parent=contrib_dialog
                        )
                        contrib_dialog.destroy()
                    else:
                        messagebox.showerror("Error", "Goal not found",
                                             parent=contrib_dialog)
                except ValueError:
                    messagebox.showerror("Error",
                                         "Please enter a valid amount",
                                         parent=contrib_dialog)

            ttk.Button(contrib_frame, text="Contribute",
                       command=contribute).grid(row=2, column=0,
                                                columnspan=2, pady=15)

        ttk.Button(form_frame, text="Contribute to Existing Goal",
                   command=show_contribute).grid(row=3, column=0,
                                                 columnspan=2, pady=5)

    def show_add_recurring(self, refresh_after=False):
        dialog = tk.Toplevel(self.root)
        dialog.title("Add Recurring Transaction")
        self.center_window(dialog, 400, 400)
        dialog.transient(self.root)

        ttk.Label(dialog, text="Add Recurring Transaction",
                  font=('Arial', 14, 'bold')).pack(pady=10)
        form_frame = ttk.Frame(dialog, padding="20")
        form_frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(form_frame, text="Name:").grid(
            row=0, column=0, sticky=tk.W, pady=5)
        name_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=name_var,
                  width=30).grid(row=0, column=1, pady=5)

        ttk.Label(form_frame, text="Amount:").grid(
            row=1, column=0, sticky=tk.W, pady=5)
        amount_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=amount_var,
                  width=30).grid(row=1, column=1, pady=5)

        ttk.Label(form_frame, text="Type:").grid(
            row=2, column=0, sticky=tk.W, pady=5)
        type_var   = tk.StringVar(value="expense")
        type_combo = ttk.Combobox(form_frame, textvariable=type_var, width=28)
        type_combo['values'] = ('income', 'expense')
        type_combo.grid(row=2, column=1, pady=5)

        ttk.Label(form_frame, text="Frequency:").grid(
            row=3, column=0, sticky=tk.W, pady=5)
        freq_var   = tk.StringVar(value="monthly")
        freq_combo = ttk.Combobox(form_frame, textvariable=freq_var, width=28)
        freq_combo['values'] = ('daily', 'weekly', 'monthly', 'yearly')
        freq_combo.grid(row=3, column=1, pady=5)

        ttk.Label(form_frame, text="Category:").grid(
            row=4, column=0, sticky=tk.W, pady=5)
        category_var = tk.StringVar()
        ttk.Entry(form_frame, textvariable=category_var,
                  width=30).grid(row=4, column=1, pady=5)

        def add_recurring():
            try:
                name      = name_var.get().strip()
                amount    = float(amount_var.get())
                txn_type  = type_var.get()
                frequency = freq_var.get()
                category  = category_var.get() or "Recurring"
                if not name:
                    messagebox.showerror("Error",
                                         "Please enter a name",
                                         parent=dialog)
                    return
                if amount <= 0:
                    messagebox.showerror("Error",
                                         "Amount must be positive",
                                         parent=dialog)
                    return
                self.system.add_recurring_transaction(
                    name, amount, txn_type, frequency, category)
                messagebox.showinfo(
                    "Success",
                    f"Recurring transaction '{name}' added",
                    parent=dialog
                )
                dialog.destroy()
                if refresh_after and hasattr(self, 'rec_tree'):
                    self.refresh_recurring_tab()
            except ValueError:
                messagebox.showerror("Error",
                                     "Please enter a valid amount",
                                     parent=dialog)

        ttk.Button(form_frame, text="Add Recurring Transaction",
                   command=add_recurring).grid(row=5, column=0,
                                               columnspan=2, pady=20)

    def show_reports(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Financial Reports")
        self.center_window(dialog, 600, 500)
        dialog.transient(self.root)

        ttk.Label(dialog, text="Financial Reports",
                  font=('Arial', 14, 'bold')).pack(pady=10)
        report_text = scrolledtext.ScrolledText(
            dialog, width=70, height=25, font=('Courier', 10))
        report_text.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)

        report  = "="*60 + "\n"
        report += "FINANCIAL SUMMARY REPORT\n"
        report += "="*60 + "\n\n"
        report += f"Total Balance:    ₹{self.system.balance:>12.2f}\n"
        report += f"Total Income:     ₹{self.system.total_income:>12.2f}\n"
        report += f"Total Expenses:   ₹{self.system.total_expenses:>12.2f}\n"
        net     = self.system.balance
        report += f"Net Savings:      ₹{net:>12.2f}\n\n"
        if self.system.total_income > 0:
            savings_rate = (net / self.system.total_income) * 100
            report += f"Savings Rate:     {savings_rate:>11.1f}%\n\n"

        report += "="*60 + "\n"
        report += "CATEGORY BREAKDOWN\n"
        report += "="*60 + "\n\n"

        category_totals = {}
        for txn in self.system.transactions:
            if txn['type'] == 'expense':
                cat = txn['category']
                category_totals[cat] = category_totals.get(cat, 0) + txn['amount']

        if category_totals:
            for cat, total in sorted(category_totals.items(),
                                     key=lambda x: x[1], reverse=True):
                pct = (total / self.system.total_expenses * 100
                       if self.system.total_expenses > 0 else 0)
                report += f"{cat:<20} ₹{total:>10.2f}  ({pct:>5.1f}%)\n"
        else:
            report += "No expense data available.\n"

        report += "\n" + "="*60 + "\n"
        report_text.insert('1.0', report)
        report_text.config(state='disabled')

        button_frame = ttk.Frame(dialog)
        button_frame.pack(pady=10)
        
        ttk.Button(button_frame, text="Export to CSV",
            command=self._export_to_csv).pack(side="left", padx=10)

        ttk.Button(button_frame, text="Export to Excel",
            command=self._export_to_excel).pack(side="left", padx=10)

        ttk.Button(button_frame, text="Export to PDF",
            command=self._export_to_pdf).pack(side="left", padx=10)
    def _export_to_csv(self):
        print("CSV clicked")

    def _export_to_excel(self):
        print("Excel clicked")

    def _export_to_pdf(self):
        print("PDF clicked")
    
    def _export_to_csv(self):
        import csv
        from tkinter import filedialog, messagebox

        try:
        # Ask user where to save file
            file_path = filedialog.asksaveasfilename(
                defaultextension=".csv",
                filetypes=[("CSV files", "*.csv")],
                title="Save CSV File"
         )

            if not file_path:
             return  # user cancelled

            with open(file_path, mode='w', newline='', encoding='utf-8') as file:
                writer = csv.writer(file)

                # ===== SUMMARY =====
                writer.writerow(["FINANCIAL SUMMARY"])
                writer.writerow(["Total Balance", self.system.balance])
                writer.writerow(["Total Income", self.system.total_income])
                writer.writerow(["Total Expenses", self.system.total_expenses])

                net = self.system.balance
                writer.writerow(["Net Savings", net])

                if self.system.total_income > 0:
                    savings_rate = (net / self.system.total_income) * 100
                else:
                    savings_rate = 0

                writer.writerow(["Savings Rate (%)", f"{savings_rate:.2f}"])

                writer.writerow([])

            # ===== CATEGORY BREAKDOWN =====
                writer.writerow(["Category", "Amount", "Percentage"])

                category_totals = {}
                for txn in self.system.transactions:
                    if txn['type'] == 'expense':
                        cat = txn['category']
                        category_totals[cat] = category_totals.get(cat, 0) + txn['amount']

                for cat, total in category_totals.items():
                    if self.system.total_expenses > 0:
                        pct = (total / self.system.total_expenses) * 100
                    else:
                        pct = 0

                    writer.writerow([cat, total, f"{pct:.2f}%"])

            messagebox.showinfo("Success", "CSV exported successfully!")

        except Exception as e:
            messagebox.showerror("Error", str(e))

    def _export_to_excel(self):
        from tkinter import filedialog, messagebox
        from openpyxl import Workbook

        try:
            file_path = filedialog.asksaveasfilename(
                defaultextension=".xlsx",
                filetypes=[("Excel files", "*.xlsx")],
                title="Save Excel File"
            )

            if not file_path:
                return

            wb = Workbook()
            ws = wb.active
            ws.title = "Report"

            # ===== SUMMARY =====
            ws.append(["FINANCIAL SUMMARY"])
            ws.append(["Total Balance", self.system.balance])
            ws.append(["Total Income", self.system.total_income])
            ws.append(["Total Expenses", self.system.total_expenses])

            net = self.system.balance
            ws.append(["Net Savings", net])

            if self.system.total_income > 0:
                savings_rate = (net / self.system.total_income) * 100
            else:
                savings_rate = 0

            ws.append(["Savings Rate (%)", round(savings_rate, 2)])
            ws.append([])

            # ===== CATEGORY =====
            ws.append(["Category", "Amount", "Percentage"])

            category_totals = {}
            for txn in self.system.transactions:
                if txn['type'] == 'expense':
                    cat = txn['category']
                    category_totals[cat] = category_totals.get(cat, 0) + txn['amount']

            for cat, total in category_totals.items():
                if self.system.total_expenses > 0:
                    pct = (total / self.system.total_expenses) * 100
                else:
                    pct = 0

                ws.append([cat, total, round(pct, 2)])

            wb.save(file_path)

            messagebox.showinfo("Success", "Excel exported successfully!")

        except Exception as e:
            messagebox.showerror("Error", str(e))

    def _export_to_pdf(self):
        from tkinter import filedialog, messagebox
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet

        try:
            file_path = filedialog.asksaveasfilename(
                defaultextension=".pdf",
                filetypes=[("PDF files", "*.pdf")],
                title="Save PDF File"
            )

            if not file_path:
                return

            doc = SimpleDocTemplate(file_path)
            styles = getSampleStyleSheet()
            content = []

            content.append(Paragraph("FINANCIAL SUMMARY", styles['Title']))
            content.append(Spacer(1, 10))

            content.append(Paragraph(f"Total Balance: ₹{self.system.balance}", styles['Normal']))
            content.append(Paragraph(f"Total Income: ₹{self.system.total_income}", styles['Normal']))
            content.append(Paragraph(f"Total Expenses: ₹{self.system.total_expenses}", styles['Normal']))

            net = self.system.balance
            content.append(Paragraph(f"Net Savings: ₹{net}", styles['Normal']))

            if self.system.total_income > 0:
                savings_rate = (net / self.system.total_income) * 100
            else:
                savings_rate = 0

            content.append(Paragraph(f"Savings Rate: {round(savings_rate,2)}%", styles['Normal']))
            content.append(Spacer(1, 15))

            content.append(Paragraph("CATEGORY BREAKDOWN", styles['Heading2']))
            content.append(Spacer(1, 10))

            category_totals = {}
            for txn in self.system.transactions:
                if txn['type'] == 'expense':
                    cat = txn['category']
                    category_totals[cat] = category_totals.get(cat, 0) + txn['amount']

            for cat, total in category_totals.items():
                if self.system.total_expenses > 0:
                    pct = (total / self.system.total_expenses) * 100
                else:
                    pct = 0

                content.append(Paragraph(f"{cat}: ₹{total} ({round(pct,2)}%)", styles['Normal']))

            doc.build(content)

            messagebox.showinfo("Success", "PDF exported successfully!")

        except Exception as e:
            messagebox.showerror("Error", str(e))
            

    def show_notifications(self):
        """
        Drain unread queue (show popups), then display all notifications
        in a dialog.  This is the ONLY place the unread queue is drained.
        check_for_notifications() only updates the badge count.
        """
        unread = self.system.get_unread_notifications()
        for notif_type, data in unread:
            if notif_type == 'BUDGET_EXCEEDED':
                messagebox.showwarning(
                    "💰 Budget Exceeded!",
                    f"⚠️  You've exceeded your {data['category']} budget!\n\n"
                    f"Spent: ₹{data['spent']:.2f} / ₹{data['limit']:.2f}\n"
                    f"Exceeded by: ₹{data['exceeded_by']:.2f}\n\n"
                    f"Consider adjusting your spending for this category."
                )
            elif notif_type == 'LOW_BALANCE':
                messagebox.showwarning(
                    "💰 Low Balance Alert!",
                    f"⚠️  Your balance is below your set threshold!\n\n"
                    f"Current Balance: ₹{data['balance']:.2f}\n"
                    f"Alert Threshold: ₹{data['threshold']:.2f}\n\n"
                    f"Consider adding funds or reducing expenses."
                )
            elif notif_type == 'SAVINGS_GOAL_REACHED':
                messagebox.showinfo(
                    "🎉 Savings Goal Achieved!",
                    f"Congratulations! You've reached your savings goal!\n\n"
                    f"Goal: {data['goal']}\n"
                    f"Target: ₹{data['amount']:.2f}\n\n"
                    f"Keep up the great work! 🎊"
                )

        all_notifs = self.system.get_all_notifications()
        if all_notifs:
            self.show_notifications_dialog(all_notifs)
        else:
            messagebox.showinfo("Notifications", "No notifications")

        self.update_notification_count()

    def show_notifications_dialog(self, notifications):
        dialog = tk.Toplevel(self.root)
        dialog.title("Notifications")
        self.center_window(dialog, 500, 400)
        dialog.transient(self.root)

        ttk.Label(dialog, text="System Notifications",
                  font=('Arial', 14, 'bold')).pack(pady=10)
        notif_text = scrolledtext.ScrolledText(
            dialog, width=60, height=20, font=('Arial', 10))
        notif_text.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)

        for notif_type, data in notifications:
            if notif_type == 'BUDGET_EXCEEDED':
                msg = (f"⚠️ BUDGET EXCEEDED: {data['category']}\n"
                       f"   Spent: ₹{data['spent']:.2f} / "
                       f"₹{data['limit']:.2f}\n"
                       f"   Exceeded by: ₹{data['exceeded_by']:.2f}\n\n")
            elif notif_type == 'LOW_BALANCE':
                msg = (f"⚠️ LOW BALANCE WARNING\n"
                       f"   Current balance: ₹{data['balance']:.2f}\n"
                       f"   Threshold: ₹{data['threshold']:.2f}\n\n")
            elif notif_type == 'SAVINGS_GOAL_REACHED':
                msg = (f"🎉 SAVINGS GOAL REACHED: {data['goal']}\n"
                       f"   Target amount: ₹{data['amount']:.2f}\n\n")
            else:
                msg = f"Notification: {notif_type}\n\n"
            notif_text.insert(tk.END, msg)

        notif_text.config(state='disabled')

    def create_sample_data(self):
        if not messagebox.askyesno(
            "Create Sample Data",
            "This will create sample transactions, budgets, and savings "
            "goals for demonstration. Continue?"
        ):
            return

        try:
            self.system.set_initial_balance(5000.00)

            for amount, category, desc in [
                (2500.00, "Salary",     "Monthly salary"),
                (500.00,  "Freelance",  "Web development project"),
                (300.00,  "Investment", "Dividend payment"),
            ]:
                self.system.add_transaction('income', amount, category, desc)

            for amount, category, desc in [
                (1200.00, "Rent",          "Monthly rent payment"),
                (400.00,  "Food",          "Groceries and dining"),
                (150.00,  "Transport",     "Gas and public transport"),
                (200.00,  "Entertainment", "Movies and subscriptions"),
                (100.00,  "Utilities",     "Electricity and internet"),
                (75.00,   "Shopping",      "Clothing and personal items"),
            ]:
                self.system.add_transaction('expense', amount, category, desc)

            for category, limit, period in [
                ("Food",          500.00, "monthly"),
                ("Entertainment", 300.00, "monthly"),
                ("Transport",     200.00, "monthly"),
                ("Shopping",      150.00, "monthly"),
            ]:
                self.system.create_budget(category, limit, period)

            for name, target in [
                ("Emergency Fund", 5000.00),
                ("New Laptop",     1500.00),
                ("Vacation",       2000.00),
            ]:
                self.system.create_savings_goal(name, target)

            self.system.contribute_to_savings("Emergency Fund", 1000.00)
            self.system.contribute_to_savings("New Laptop",     500.00)

            for name, amount, txn_type, freq, category in [
                ("Netflix Subscription", 15.99,  "expense", "monthly", "Entertainment"),
                ("Gym Membership",       29.99,  "expense", "monthly", "Health"),
                ("Freelance Income",    800.00,  "income",  "monthly", "Freelance"),
            ]:
                self.system.add_recurring_transaction(
                    name, amount, txn_type, freq, category)

            self.update_all_displays()
            messagebox.showinfo(
                "Sample Data Created",
                "Sample data has been created successfully!\n\n"
                "You now have:\n"
                "- Sample transactions\n"
                "- Category budgets\n"
                "- Savings goals\n"
                "- Recurring payments"
            )
        except Exception as e:
            messagebox.showerror("Error",
                                 f"Failed to create sample data: {e}")

    # ── Multi-Account helpers (Member 7) ──────────────────────────────────

    def on_account_change(self, event=None):
        """Called when the user selects a different account in the dropdown."""
        selected = self.account_var.get()
        if selected not in self.system.accounts:
            return
        self.system.current_account = selected
        self.update_balance()
        self.refresh_transactions_for_account(selected)

    def refresh_transactions_for_account(self, account: str):
        """Repopulate the transaction treeview for a specific account."""
        rows = db.get_transactions_by_account(self.system.user_id, account)
        for item in self.txn_tree.get_children():
            self.txn_tree.delete(item)
        for row in rows:
            amount_str = f"₹{row['amount']:.2f}"
            if row['type'] == 'expense':
                amount_str = f"-{amount_str}"
            self.txn_tree.insert('', 'end', values=(
                row['txn_id'],
                row['type'].capitalize(),
                amount_str,
                row['category'],
                row['description'],
                row['timestamp'],
            ))

    def _refresh_account_combo(self):
        """Reload the account dropdown values from self.system.accounts."""
        names = list(self.system.accounts.keys())
        self.account_combo['values'] = names
        if self.system.current_account not in names:
            self.system.current_account = names[0] if names else 'main'
        self.account_var.set(self.system.current_account)

    def show_new_account_dialog(self):
        """Dialog to create a new account."""
        dialog = tk.Toplevel(self.root)
        dialog.title("New Account")
        dialog.resizable(False, False)
        self.center_window(dialog, 320, 200)
        dialog.transient(self.root)
        dialog.grab_set()

        frame = ttk.Frame(dialog, padding=20)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text="New Account",
                  font=('Arial', 13, 'bold')).grid(
            row=0, column=0, columnspan=2, pady=(0, 12))

        ttk.Label(frame, text="Account Name:").grid(
            row=1, column=0, sticky=tk.W, pady=5)
        name_var = tk.StringVar()
        ttk.Entry(frame, textvariable=name_var, width=22).grid(
            row=1, column=1, pady=5, padx=(8, 0))

        ttk.Label(frame, text="Initial Balance (₹):").grid(
            row=2, column=0, sticky=tk.W, pady=5)
        bal_var = tk.StringVar(value="0")
        ttk.Entry(frame, textvariable=bal_var, width=22).grid(
            row=2, column=1, pady=5, padx=(8, 0))

        def do_create():
            name = name_var.get().strip()

            # ── Step 3 validations (must happen BEFORE calling db.add_account
            #    because INSERT OR IGNORE silently swallows duplicates) ──────
            if not name:
                messagebox.showerror("Error", "Account name cannot be empty.",
                                     parent=dialog)
                return

            # Only allow letters, digits, spaces, hyphens, and underscores.
            # Slashes, quotes, semicolons, etc. can break SQL key patterns.
            import re
            if not re.match(r'^[\w\s\-]+$', name):
                messagebox.showerror(
                    "Invalid Name",
                    "Account name may only contain letters, digits,\n"
                    "spaces, hyphens (-), and underscores (_).",
                    parent=dialog)
                return

            # Duplicate check must be here — db.add_account uses INSERT OR
            # IGNORE, so a duplicate would silently succeed with no error.
            if name.lower() in {k.lower() for k in self.system.accounts}:
                messagebox.showerror(
                    "Duplicate Account",
                    f"An account named '{name}' already exists.\n"
                    "Please choose a different name.",
                    parent=dialog)
                return
            # ─────────────────────────────────────────────────────────────

            try:
                balance = float(bal_var.get())
            except ValueError:
                messagebox.showerror("Error", "Invalid balance amount.",
                                     parent=dialog)
                return
            if balance < 0:
                messagebox.showerror("Error",
                                     "Initial balance cannot be negative.",
                                     parent=dialog)
                return
            try:
                db.add_account(self.system.user_id, name, balance)
            except Exception as e:
                messagebox.showerror("Error", f"Could not create account: {e}",
                                     parent=dialog)
                return

            # Reload accounts and switch to the new one
            self.system._load_accounts()
            self.system.current_account = name
            self._refresh_account_combo()
            self.update_balance()
            self.refresh_transactions_for_account(name)
            self.status_label.config(
                text=f"Account '{name}' created (balance ₹{balance:.2f}).")
            dialog.destroy()

        ttk.Button(frame, text="Create Account",
                   command=do_create).grid(
            row=3, column=0, columnspan=2, pady=15)

    def show_edit_accounts_dialog(self):
        """Dialog to delete non-protected accounts."""
        dialog = tk.Toplevel(self.root)
        dialog.title("Manage Accounts")
        self.center_window(dialog, 400, 320)
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="Manage Accounts",
                  font=('Arial', 13, 'bold')).pack(pady=(12, 4))
        ttk.Label(dialog, text="'main' and 'savings' accounts are protected.",
                  foreground='grey').pack(pady=(0, 8))

        list_frame = ttk.Frame(dialog, padding=(10, 0))
        list_frame.pack(fill=tk.BOTH, expand=True)

        def refresh_list():
            for w in list_frame.winfo_children():
                w.destroy()
            for acct_name, info in self.system.accounts.items():
                row = ttk.Frame(list_frame)
                row.pack(fill=tk.X, pady=3)
                label_text = (
                    f"{acct_name}   ₹{info['balance']:.2f}"
                )
                ttk.Label(row, text=label_text, width=28,
                          anchor=tk.W).pack(side=tk.LEFT)
                if acct_name not in ('main', 'savings'):
                    def make_delete(n=acct_name):
                        def do_delete():
                            # Check for transactions on this account
                            txns = db.get_transactions_by_account(
                                self.system.user_id, n)
                            if txns:
                                messagebox.showerror(
                                    "Cannot Delete",
                                    f"Account '{n}' has {len(txns)} transaction(s).\n"
                                    "Remove or move those transactions first.",
                                    parent=dialog)
                                return
                            if not messagebox.askyesno(
                                    "Confirm Delete",
                                    f"Delete account '{n}'?",
                                    parent=dialog):
                                return
                            try:
                                db.delete_account(self.system.user_id, n)
                            except ValueError as e:
                                messagebox.showerror("Error", str(e),
                                                     parent=dialog)
                                return
                            # Switch away if we deleted the current account
                            if self.system.current_account == n:
                                self.system.current_account = 'main'
                            self.system._load_accounts()
                            self._refresh_account_combo()
                            self.update_balance()
                            self.refresh_transactions_for_account(
                                self.system.current_account)
                            self.status_label.config(
                                text=f"Account '{n}' deleted.")
                            refresh_list()
                        return do_delete
                    ttk.Button(row, text="Delete",
                               command=make_delete()).pack(side=tk.RIGHT)

        refresh_list()
        ttk.Button(dialog, text="Close",
                   command=dialog.destroy).pack(pady=10)

    # ─────────────────────────────────────────────────────────────────────

    # ── Display update helpers ────────────────────────────────────────────

    def update_all_displays(self):
        self.update_balance()
        self.update_summary_cards()
        self.update_transactions_table()
        self.update_budgets_table()
        self.update_savings_table()
        self.update_notification_count()

    def update_balance(self):
        # Show balance for the currently selected account (Member 7)
        acct_balance = self.system.accounts.get(
            self.system.current_account, {}
        ).get('balance', self.system.balance)
        self.balance_label.config(text=f"₹{acct_balance:.2f}")
        color = (self.colors['success'] if acct_balance >= 0
                 else self.colors['danger'])
        self.balance_label.config(foreground=color)

    def update_summary_cards(self):
        self.income_label.config(
            text=f"₹{self.system.total_income:.2f}")
        self.expenses_label.config(
            text=f"₹{self.system.total_expenses:.2f}")
        self.txn_count_label.config(
            text=str(len(self.system.transactions)))

    def update_transactions_table(self):
        # Member 7: if an account is selected, show only its transactions
        current_acct = getattr(self.system, 'current_account', None)
        if current_acct and current_acct != 'main':
            self.refresh_transactions_for_account(current_acct)
            return
        for item in self.txn_tree.get_children():
            self.txn_tree.delete(item)
        for txn in reversed(self.system.transactions[-50:]):
            amount_str = f"₹{txn['amount']:.2f}"
            if txn['type'] == 'expense':
                amount_str = f"-{amount_str}"
            self.txn_tree.insert('', 0, values=(
                txn['id'],
                txn['type'].capitalize(),
                amount_str,
                txn['category'],
                txn['description'],
                txn['timestamp'],
            ))

    def update_budgets_table(self):
        for item in self.budget_tree.get_children():
            self.budget_tree.delete(item)
        for category, budget in self.system.budgets.items():
            usage  = budget.get_usage_percentage()
            status = "✅" if not budget.exceeded else "⚠️ EXCEEDED"
            self.budget_tree.insert('', 'end', values=(
                category,
                f"₹{budget.spent:.2f}",
                f"₹{budget.limit:.2f}",
                f"₹{budget.remaining:.2f}",
                f"{usage:.1f}%",
                status,
            ))

    def update_savings_table(self):
        for item in self.savings_tree.get_children():
            self.savings_tree.delete(item)
        for name, goal in self.system.savings_goals.items():
            progress = goal.get_progress_percentage()
            status   = "✅ COMPLETED" if goal.completed else "🔄 IN PROGRESS"
            self.savings_tree.insert('', 'end', values=(
                name,
                f"₹{goal.current_amount:.2f}",
                f"₹{goal.target_amount:.2f}",
                f"₹{goal.get_remaining():.2f}",
                f"{progress:.1f}%",
                status,
            ))

    def search_transactions(self):
        keyword = self.search_var.get().lower()
        # ── Step 5: always respect the currently selected account filter.
        # If the search box is cleared, restore the per-account view instead
        # of falling back to all transactions (which would be inconsistent
        # when a non-main account is selected).
        current_acct = self.system.current_account

        if not keyword:
            # No search term — show all transactions for the current account
            self.refresh_transactions_for_account(current_acct)
            return

        # Fetch only the transactions for the active account so that
        # searching while on "Credit Card" never leaks "main" transactions.
        account_rows = db.get_transactions_by_account(
            self.system.user_id, current_acct)

        for item in self.txn_tree.get_children():
            self.txn_tree.delete(item)

        for row in account_rows:
            category    = (row.get('category')    or '').lower()
            description = (row.get('description') or '').lower()
            txn_id      = (row.get('txn_id')      or '').lower()
            if (keyword in category
                    or keyword in description
                    or keyword in txn_id):
                amount_str = f"₹{row['amount']:.2f}"
                if row['type'] == 'expense':
                    amount_str = f"-{amount_str}"
                self.txn_tree.insert('', 'end', values=(
                    row['txn_id'],
                    row['type'].capitalize(),
                    amount_str,
                    row['category'],
                    row['description'],
                    row['timestamp'],
                ))

    def check_for_notifications(self):
        """
        Periodic badge update ONLY — does NOT drain the unread queue.
        show_notifications() is the only place the queue is drained so
        popups don't silently disappear every 3 seconds.
        """
        self.update_notification_count()
        self.root.after(3000, self.check_for_notifications)

    def update_notification_count(self):
        count = len(self.system.get_all_notifications())
        self.notification_label.config(text=f"🔔 {count} notifications")
        color = (self.colors['warning'] if count > 0
                 else self.colors['success'])
        self.notification_label.config(foreground=color)

    def auto_check_recurring(self):
        """
        Member 8 – Background checker called every minute via root.after().
        Queries the DB for enabled recurring transactions whose next_due is
        in the past, adds each as a normal transaction, advances next_due,
        then refreshes the UI.
        """
        now_str  = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        try:
            due_list = db.get_due_recurring(self.system.user_id, now_str)
        except Exception as e:
            print(f"[auto_check_recurring] DB error: {e}")
            return

        if not due_list:
            return

        processed = []
        for rec in due_list:
            rec_id    = rec['rec_id']
            name      = rec['name']
            amount    = rec['amount']
            txn_type  = rec['type']
            category  = rec['category']
            frequency = rec['frequency']

            try:
                self.system.add_transaction(
                    txn_type, amount, category,
                    description=f"Recurring: {name}"
                )
            except Exception as e:
                print(f"[auto_check_recurring] Could not add transaction for {name}: {e}")
                continue

            # Advance next_due using RecurringTransaction as single source of truth
            temp     = RecurringTransaction(name, amount, txn_type, frequency,
                                            category, start_date=datetime.now())
            new_due  = temp._calculate_next_due().strftime('%Y-%m-%d %H:%M:%S')
            try:
                db.update_recurring_next_due(rec_id, new_due)
            except Exception as e:
                print(f"[auto_check_recurring] Could not update next_due for {name}: {e}")

            processed.append(name)

        if processed:
            self.update_all_displays()
            if hasattr(self, 'rec_tree'):
                self.refresh_recurring_tab()
            if len(processed) == 1:
                self.status_label.config(text=f"Auto-added recurring: {processed[0]}")
            else:
                self.status_label.config(
                    text=f"Auto-added {len(processed)} recurring transactions")


# ============================================================================
# MAIN APPLICATION LAUNCHER
# ============================================================================

def main():
    try:
        # ── Auth phase ────────────────────────────────────────────────────
        auth_root = tk.Tk()
        auth_app  = AuthApp(auth_root)
        auth_root.mainloop()

        # If the window was closed without logging in, exit cleanly
        if auth_app.user_id is None:
            return

        # ── Main app phase ────────────────────────────────────────────────
        root = tk.Tk()
        app  = BudgetGUI(root, user_id=auth_app.user_id)

        def periodic_checks():
            app.auto_check_recurring()
            root.after(60_000, periodic_checks)

        root.after(60_000, periodic_checks)
        root.protocol("WM_DELETE_WINDOW", root.destroy)
        root.mainloop()

    except Exception as e:
        print(f"\n❌ Application error: {e}")
        import traceback
        traceback.print_exc()
        print("\nPlease ensure all dependencies are installed and try again.")


if __name__ == "__main__":
    main()
