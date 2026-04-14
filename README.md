# Smart Budget Management System

A desktop application for personal finance tracking built with Python and Tkinter.

---

## Features

- **User Authentication** — Secure registration and login with PBKDF2-HMAC-SHA256 password hashing
- **Transaction Management** — Add, search, and categorize income and expense transactions
- **Budget Planning** — Set per-category spending limits with real-time tracking and overspend alerts
- **Savings Goals** — Define savings targets and track contributions toward them
- **Multi-Account Support** — Manage multiple accounts (main, savings, and custom) with per-account transaction views
- **Recurring Transactions** — Automate regular income/expenses; background checker processes due transactions every 60 seconds
- **Data Visualization** — Six chart types (expense pie, monthly trends, budget vs actual, income/expense comparison, savings progress, daily cash flow) with date range and account filters
- **Data Export** — Export financial reports to CSV, Excel (.xlsx), and PDF
- **Notifications** — In-app alerts for budget exceeded, low balance, and savings goal completion
- **Persistent Storage** — SQLite database; all data survives restarts

---

## Tech Stack

| Layer | Library |
|---|---|
| GUI | Python `tkinter` / `ttk` |
| Charts | `matplotlib` |
| Database | `sqlite3` (local file `budget.db`) |
| Numerics | `numpy` |
| Excel export | `openpyxl` |
| PDF export | `reportlab` |
| Password hashing | `hashlib` (PBKDF2-HMAC-SHA256) |

---

## Project Structure

```
smart-budget/
├── budgetTracker.py        # Main application — GUI and business logic
├── db_setup.py             # Table creation (called automatically at startup)
├── db_queries.py           # All database read/write helpers
├── database_connection.py  # SQLite connection factory
├── budget.db               # Auto-generated on first run (gitignored)
└── README.md
```

---

## Prerequisites

- Python 3.10 or higher
- pip

---

## Installation

```bash
# 1. Clone the repository
git clone https://github.com/your-username/smart-budget.git
cd smart-budget

# 2. Install dependencies
pip install matplotlib numpy openpyxl reportlab

# 3. Run the application
python budgetTracker.py
```

`budget.db` is created automatically on first launch. You do not need to run `db_setup.py` separately.

---

## Usage

1. **Register** a new account on the login screen, then log in.
2. **Set your initial balance** when prompted on first launch.
3. Use the sidebar to add income, add expenses, create budgets, and set savings goals.
4. Switch between accounts using the account dropdown in the sidebar.
5. Open **View Graphs** for visual analysis with optional date range and account filters.
6. Open **View Reports** to see a summary and export to CSV, Excel, or PDF.
7. Manage recurring transactions in the **Recurring** tab — they are auto-processed every 60 seconds when due.

---

## Database Schema

| Table | Primary Key | Description |
|---|---|---|
| `users` | `user_id` | Login credentials |
| `transactions` | `txn_id` | All income and expense records |
| `budgets` | `(user_id, category)` | Per-category spending limits |
| `savings_goals` | `(user_id, goal_name)` | Savings targets and progress |
| `recurring_transactions` | `rec_id` | Scheduled recurring entries |
| `accounts` | `(user_id, account_name)` | Named accounts and balances |

---

## Building a Standalone Executable

```bash
pip install pyinstaller
pyinstaller --onefile --windowed budgetTracker.py
```

Output will be in the `dist/` folder.

---

## Team

10-member student project. Responsibilities were split across authentication, database design, persistence, data export, multi-account management, recurring transactions, graph enhancements, and integration.

---

## License

For academic/educational use only.
