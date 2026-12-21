# Personal Finance Sync (Plaid → Google Sheets + Local MCP)

A **$0/month**, **zero-public-exposure** personal finance pipeline that syncs live **banking, credit cards, loans, and investment/brokerage** accounts via Plaid's Free Trial tier into:

1. **Google Sheets (daily via local cron)** — so you can query your complete financial picture in **Gemini Web** (`gemini.google.com`) using `@Google Drive` / `@Google Sheets` with **no open ports, tunnels, or public servers**.
2. **Local stdio MCP (`t-rhex/plaid-mcp`)** — so local AI clients (**Antigravity CLI**, **Gemini CLI**, **Claude Desktop**, **Cursor**) can query live balances, holdings, liabilities, and transactions directly on your machine.

---

## Architecture & Security Model

```text
Financial Institutions (Robinhood, Vanguard, Schwab, Banks, Cards, Loans)
        │  Plaid API (Production Free Trial — up to 10 institution logins / account)
        ▼
Local Ubuntu Machine (NO open ports / NO public server)
  ├── ~/.plaid-mcp/                  (chmod 600 — secrets & state ONLY)
  │     ├── .env                     (Plaid keys + GOOGLE_SHEETS_ID)
  │     ├── google-creds.json        (Google Cloud Service Account JSON)
  │     └── plaid.db                 (SQLite DB with access tokens & txn cache)
  │
  └── ~/workspace/plaid/             (this repo — code, scripts & uv .venv)
        ├── run-mcp.sh               ──▶ Local stdio MCP (Antigravity CLI / Claude / Cursor)
        ├── update_item.py           ──▶ Plaid Hosted Link Update Mode (re-auth in place)
        └── sync_to_sheets.py        ──▶ Daily Cron (11:30 PM) ──▶ Google Sheet ──▶ Gemini Web (@Google Drive)
```

- **Cost:** **$0/month** (Plaid Free Trial allows up to 10 institution logins per developer account; for a household needing >10 logins, create a second free Plaid Trial account with a separate `.env` and SQLite DB for up to 20 total).
- **Privacy / Zero Public Exposure:** Everything runs locally. We intentionally avoid exposing `plaid-mcp serve` over HTTP/tunnels because `t-rhex/plaid-mcp` currently loads `MCP_AUTH_TOKEN` into config without enforcing it in the server middleware.
- **Clean Separation:** Credentials and database stay exclusively in `~/.plaid-mcp/` (`chmod 600`), never inside this git repository.

---

## Prerequisites

- Linux/macOS machine with Python 3.12+ and [`uv`](https://docs.astral.sh/uv/) installed (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- A free [Plaid Developer account](https://dashboard.plaid.com)
- A Google account with access to [Google Cloud Console](https://console.cloud.google.com) and Google Drive

---

## Step 1: Set Up Plaid Developer Account (Free Trial)

1. Sign up at [dashboard.plaid.com](https://dashboard.plaid.com).
2. You do **not** need to complete the **"Get full access" (4 tasks)** production enablement checklist — the free Production Trial tier works out of the box for personal use (up to **10 linked institutions / Items**; 1 Item = 1 institution login, regardless of how many accounts sit under that login).
3. Go to **Keys → Production**:
   - Copy your **Client ID**.
   - Enable **Two-Factor Authentication (2FA)** when prompted to reveal and copy your **Production Secret**.

---

## Step 2: Set Up Google Cloud Console & Service Account

1. Open [Google Cloud Console](https://console.cloud.google.com) and create a new project (e.g., `personal-finance-sync`).
2. **Enable the Google Sheets API:**
   - Go to **APIs & Services → Library**.
   - Search for **Google Sheets API** and click **Enable**.
3. **Create a Service Account:**
   - Go to **IAM & Admin → Service Accounts** → **Create Service Account**.
   - Give it a name (e.g., `plaid-sheets-sync`) and click **Create and Continue** → **Done** (no project-wide IAM roles are required).
4. **Download the JSON Key:**
   - Click the newly created service account → **Keys** tab → **Add Key → Create new key → JSON**.
   - Move the downloaded JSON key into `~/.plaid-mcp/google-creds.json` and lock down permissions:
     ```bash
     mkdir -p ~/.plaid-mcp
     mv ~/Downloads/<your-key>.json ~/.plaid-mcp/google-creds.json
     chmod 600 ~/.plaid-mcp/google-creds.json
     ```
5. Note the service account's email address (`client_email` inside `google-creds.json`, looks like `plaid-sheets-sync@<project-id>.iam.gserviceaccount.com`) — you'll need it in the next step.

---

## Step 3: Create & Share the Google Sheet in Google Drive

1. Open [Google Drive](https://drive.google.com) → **+ New → Google Sheets → Blank spreadsheet**.
2. Rename the spreadsheet to **`Personal_Finances`** (or any name you'll reference in Gemini).
3. Click **Share** (top-right):
   - Paste the service account's `client_email` from Step 2.
   - Set role to **Editor**.
   - Uncheck **Notify people** and click **Share**.
4. Copy the **Spreadsheet ID** from the browser URL:
   ```text
   https://docs.google.com/spreadsheets/d/<SPREADSHEET_ID>/edit
   ```
   You do **not** need to manually create tabs — `sync_to_sheets.py` automatically creates and formats `Summary`, `Accounts`, `Holdings`, `Liabilities`, and `Transactions`.

---

## Step 4: Set Up Local `uv` Environment & Credentials

1. Clone this repository and sync dependencies with `uv`:
   ```bash
   git clone git@github.com:ArrrNeo/investment_grive_sync.git ~/workspace/plaid
   cd ~/workspace/plaid
   uv sync
   ```
   > **Why `uv` + `plaid-python<48`?**
   > - Ubuntu's PEP 668 blocks system-wide `pip install` (`externally-managed-environment`); `uv` manages `.venv/` and `uv.lock` cleanly.
   > - `t-rhex/plaid-mcp` specifies `plaid-python>=36.0.0` without an upper bound, while `plaid-python 48.0.0+` rewrote the SDK and removed `plaid.api` / `plaid.model`. `pyproject.toml` pins `plaid-python>=36.0.0,<48.0.0` (`47.0.0`) so it works reliably out of the box.

2. Create `~/.plaid-mcp/.env` from `.env.example` and fill in your credentials:
   ```bash
   mkdir -p ~/.plaid-mcp
   cp .env.example ~/.plaid-mcp/.env
   chmod 600 ~/.plaid-mcp/.env
   ```
   Edit `~/.plaid-mcp/.env`:
   ```env
   PLAID_CLIENT_ID=<your_plaid_client_id>
   PLAID_SECRET=<your_plaid_production_secret>
   PLAID_ENV=production
   PLAID_PRODUCTS=transactions
   PLAID_OPTIONAL_PRODUCTS=investments,liabilities
   GOOGLE_SHEETS_ID=<your_google_spreadsheet_id>
   ```
   > **Why `PLAID_PRODUCTS=transactions` and `investments,liabilities` in `PLAID_OPTIONAL_PRODUCTS`?**
   > Plaid rejects a bank if it doesn't support every product in `PLAID_PRODUCTS`. Putting `investments` and `liabilities` in `PLAID_OPTIONAL_PRODUCTS` lets one config link brokerages, credit cards, loans, and plain checking accounts seamlessly.

---

## Step 5: Link Financial Institutions & Handle Stale OAuth

### Link a New Institution
Use `run-mcp.sh` (which loads `~/.plaid-mcp/.env` and runs `plaid-mcp` from `.venv`):
```bash
./run-mcp.sh link
```
Open the printed Plaid Hosted Link URL in your browser, log in to your bank/brokerage, and wait for the terminal to confirm it was saved to `~/.plaid-mcp/plaid.db`.

Check linked institutions anytime:
```bash
./run-mcp.sh list
```

### Back Up `~/.plaid-mcp/plaid.db`
Re-linking an institution from scratch creates a new Plaid Item and burns another of your 10 free Trial slots. Back up your SQLite DB securely after linking new institutions:
```bash
sqlite3 ~/.plaid-mcp/plaid.db ".backup '/path/to/secure/backup/plaid.db'"
```

### Re-Authenticate Stale Connections Without Burning a Trial Slot (Update Mode)
If an institution ever stops syncing with `ITEM_LOGIN_REQUIRED` / `OAUTH_INVALID_TOKEN`, **do not** run `./run-mcp.sh link` again. Use `update_item.py` instead, which opens Plaid Hosted Link in **Update Mode** using your existing `access_token` and refreshes it in place:

```bash
uv run python update_item.py Robinhood
# Or generate the URL only, complete it in your browser, then verify:
uv run python update_item.py Robinhood --no-open --no-poll
uv run python update_item.py --verify Robinhood
```

---

## Step 6: Test the Google Sheets Sync

Preview counts without writing to Google Sheets:
```bash
uv run python sync_to_sheets.py --dry-run
```

Run a full live sync:
```bash
uv run python sync_to_sheets.py
```

`sync_to_sheets.py` automatically creates, updates, orders, and freezes headers for five tabs:

| Tab | Contents |
| :--- | :--- |
| **`Summary`** | Last sync timestamp, Net Worth rollup (Banking, Investments, Credit Cards, Loans, Net Worth), and per-institution sync health (`OK` or short error message) |
| **`Accounts`** | Every linked checking, savings, credit card, loan, IRA, 529, brokerage, and crypto account with current/available balances and credit limits |
| **`Holdings`** | All investment positions across brokerages sorted by market value descending, including quantity, price, market value, cost basis, and unrealized gain/loss (`$` and `%`) |
| **`Liabilities`** | Unified table of credit cards, mortgages, and student loans with balances, APRs/interest rates, minimum/next payments, and due dates |
| **`Transactions`** | Last 90 days of synced transactions (up to 1,000 rows, newest first; positive amount = spend/outflow, negative = income/deposit/refund) |

---

## Step 7: Schedule the Daily Cron Job

Open your crontab:
```bash
crontab -e
```

Add the daily sync entry (example: **11:30 PM local time** every night):
```cron
30 23 * * * /home/<user>/workspace/plaid/.venv/bin/python /home/<user>/workspace/plaid/sync_to_sheets.py >> /home/<user>/workspace/plaid/sync.log 2>&1
```

Verify your cron runs cleanly under a minimal cron environment:
```bash
env -i HOME="$HOME" PATH=/usr/bin:/bin ~/workspace/plaid/.venv/bin/python ~/workspace/plaid/sync_to_sheets.py --dry-run
```

Check the log after a scheduled run:
```bash
tail -n 20 ~/workspace/plaid/sync.log
```

---

## Step 8: Query Your Finances with AI

### Option A: Gemini Web (`gemini.google.com`) via Google Drive
Once `Personal_Finances` is populated, prompt Gemini Web directly with `@Google Drive`:
- *"`@Google Drive` Check `Personal_Finances` and summarize my net worth and top 10 holdings across all accounts."*
- *"`@Google Drive` Using `Personal_Finances`, which holdings are down more than 20% vs. cost basis?"*
- *"`@Google Drive` Look at the `Transactions` tab in `Personal_Finances` and break down my spending by category over the last 30 days."*

### Option B: Local MCP Clients (Live Queries, Zero Public Exposure)
Point any stdio MCP client to `run-mcp.sh` with **no arguments** (`args: []` — default mode is stdio MCP; `serve` is HTTP mode).

**Antigravity CLI (`~/.gemini/config/mcp_config.json`):**
```json
{
  "mcpServers": {
    "plaid": {
      "command": "/home/<user>/workspace/plaid/run-mcp.sh",
      "args": []
    }
  }
}
```

The same `command` + `args: []` entry works for **Gemini CLI** (`~/.gemini/settings.json`), **Claude Desktop**, and **Cursor**.

---

## Files in This Repository

| File | Purpose |
| :--- | :--- |
| `pyproject.toml` / `uv.lock` | `uv` project definition pinning `plaid-mcp`, `plaid-python<48`, `gspread`, `python-dotenv` |
| `.python-version` | Pins Python `3.12` |
| `.env.example` | Template for `~/.plaid-mcp/.env` (contains no real secrets) |
| `run-mcp.sh` | Wrapper that sources `~/.plaid-mcp/.env` and runs `plaid-mcp` from `.venv/` |
| `update_item.py` | Re-authenticates stale Plaid Items in place via Hosted Link Update Mode |
| `sync_to_sheets.py` | Pulls live Plaid data and updates the 5 Google Sheets tabs |

---

## Troubleshooting

- **`ModuleNotFoundError: No module named 'plaid.model'`:** Caused by `plaid-python>=48.0.0`. Run `uv sync` — `pyproject.toml` pins `plaid-python>=36.0.0,<48.0.0`.
- **`RuntimeError: PLAID_CLIENT_ID and PLAID_SECRET must be set`:** `plaid-mcp` calls `load_dotenv()` with `usecwd=False`, so bare `plaid-mcp` doesn't read `~/.plaid-mcp/.env`. Always invoke via `./run-mcp.sh ...` or `uv run --env-file ~/.plaid-mcp/.env plaid-mcp ...`.
- **`ITEM_LOGIN_REQUIRED` / `OAUTH_INVALID_TOKEN` on one institution:** Run `uv run python update_item.py <Institution>` to re-authenticate in place without consuming another Trial Item slot.
- **Google Sheets `PermissionError` / `SpreadsheetNotFound`:** Confirm Google Sheets API is enabled in your Cloud project, `GOOGLE_SHEETS_ID` in `~/.plaid-mcp/.env` matches the URL, and the sheet is shared as **Editor** with the `client_email` in `~/.plaid-mcp/google-creds.json`.
