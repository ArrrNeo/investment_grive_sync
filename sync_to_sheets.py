#!/usr/bin/env python3
"""Sync live Plaid financial data from ~/.plaid-mcp/plaid.db to Google Sheets.

Tabs created/updated automatically:
  - Summary      : Net worth overview + institution sync status
  - Accounts     : All checking, savings, credit, loan, and investment accounts
  - Holdings     : Investment positions sorted by market value with cost basis & P/L
  - Liabilities  : Credit cards, mortgages, and student loans (APRs, due dates)
  - Transactions : Last 90 days of synced transactions (newest first)

Designed to run locally via cron (no public ports or tunnels) so Gemini Web can
query your finances privately through @Google Drive / @Google Sheets.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv(Path.home() / ".plaid-mcp" / ".env")

import gspread
from plaid.model.accounts_balance_get_request import AccountsBalanceGetRequest
from plaid.model.investments_holdings_get_request import InvestmentsHoldingsGetRequest
from plaid.model.liabilities_get_request import LiabilitiesGetRequest

from plaid_mcp.client import get_client
from plaid_mcp.config import Config
from plaid_mcp.storage import Storage
from plaid_mcp.tools_transactions import sync_transactions

DEFAULT_CREDS_PATH = Path.home() / ".plaid-mcp" / "google-creds.json"
TXN_LOOKBACK_DAYS = 90
TXN_MAX_ROWS = 1000
TAB_ORDER = ["Summary", "Accounts", "Holdings", "Liabilities", "Transactions"]


def _short_error(exc: Exception) -> str:
    """Extract a concise Plaid error summary instead of dumping full HTTP headers."""
    text = str(exc)
    code = re.search(r'"error_code":\s*"([^"]+)"', text)
    msg = re.search(r'"display_message":\s*"([^"]+)"', text) or re.search(
        r'"error_message":\s*"([^"]+)"', text
    )
    if code and msg:
        return f"{code.group(1)}: {msg.group(1)}"
    if code:
        return code.group(1)
    first_line = text.splitlines()[0] if text else type(exc).__name__
    return first_line[:200]


def _num(val: Any, digits: int = 2) -> float | str:
    if val is None:
        return ""
    try:
        return round(float(val), digits)
    except (TypeError, ValueError):
        return ""


def _date_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val)


def _account_label(acct: dict[str, Any]) -> str:
    name = acct.get("name") or acct.get("official_name") or acct.get("account_id", "")
    mask = acct.get("mask")
    if mask and str(mask) not in str(name):
        return f"{name} ({mask})"
    return str(name)


def fetch_plaid_snapshot(storage: Storage) -> dict[str, Any]:
    """Pull live balances, holdings, liabilities, and synced transactions."""
    client = get_client()
    items = storage.list_items()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    # Seed account metadata from SQLite so even stale items have readable names.
    account_meta: dict[str, dict[str, Any]] = {}
    for acct in storage.list_accounts():
        account_meta[acct["account_id"]] = dict(acct)

    accounts_out: list[dict[str, Any]] = []
    holdings_out: list[dict[str, Any]] = []
    liabilities_out: list[dict[str, Any]] = []
    item_statuses: list[dict[str, Any]] = []

    for item in items:
        item_id = item["item_id"]
        inst_name = item.get("institution_name") or item.get("institution_id") or item_id
        products = [p.lower() for p in (item.get("products") or [])]
        token = storage.get_access_token(item_id)
        if not token:
            item_statuses.append(
                {
                    "institution": inst_name,
                    "accounts": 0,
                    "products": ", ".join(products),
                    "status": "ERROR",
                    "error": "Missing access_token in DB",
                }
            )
            continue

        item_errors: list[str] = []
        acct_count = 0

        # 1. Live Balances
        try:
            bal_resp = client.accounts_balance_get(
                AccountsBalanceGetRequest(access_token=token)
            )
            for raw_acct in bal_resp.get("accounts") or []:
                a = raw_acct.to_dict() if hasattr(raw_acct, "to_dict") else dict(raw_acct)
                bal = a.get("balances") or {}
                aid = a["account_id"]
                rec = {
                    "account_id": aid,
                    "institution_name": inst_name,
                    "name": a.get("name") or "",
                    "official_name": a.get("official_name") or "",
                    "mask": a.get("mask") or "",
                    "type": str(a.get("type") or ""),
                    "subtype": str(a.get("subtype") or ""),
                    "current": bal.get("current"),
                    "available": bal.get("available"),
                    "limit": bal.get("limit"),
                    "iso_currency": bal.get("iso_currency_code") or "USD",
                }
                account_meta[aid] = rec
                accounts_out.append(rec)
                acct_count += 1
        except Exception as exc:
            err = _short_error(exc)
            item_errors.append(f"balances: {err}")
            with storage.transaction():
                storage.set_item_error(item_id, err)

        # 2. Holdings (only if institution supports investments)
        if "investments" in products and not item_errors:
            try:
                h_resp = client.investments_holdings_get(
                    InvestmentsHoldingsGetRequest(access_token=token)
                )
                sec_map: dict[str, dict[str, Any]] = {}
                for raw_sec in h_resp.get("securities") or []:
                    s = raw_sec.to_dict() if hasattr(raw_sec, "to_dict") else dict(raw_sec)
                    sec_map[s["security_id"]] = s

                for raw_h in h_resp.get("holdings") or []:
                    h = raw_h.to_dict() if hasattr(raw_h, "to_dict") else dict(raw_h)
                    sec = sec_map.get(h.get("security_id") or "", {})
                    aid = h.get("account_id") or ""
                    acct = account_meta.get(aid, {})
                    val = h.get("institution_value")
                    cb = h.get("cost_basis")
                    gain = (val - cb) if (val is not None and cb is not None) else None
                    gain_pct = (
                        (gain / cb * 100.0)
                        if (gain is not None and cb not in (None, 0))
                        else None
                    )
                    holdings_out.append(
                        {
                            "institution": inst_name,
                            "account": _account_label(acct) if acct else aid,
                            "ticker": sec.get("ticker_symbol") or "",
                            "name": sec.get("name") or "",
                            "type": sec.get("type") or "",
                            "quantity": h.get("quantity"),
                            "price": h.get("institution_price"),
                            "value": val,
                            "cost_basis": cb,
                            "gain": gain,
                            "gain_pct": gain_pct,
                            "currency": h.get("iso_currency_code") or "USD",
                        }
                    )
            except Exception as exc:
                item_errors.append(f"holdings: {_short_error(exc)}")

        # 3. Liabilities (only if institution supports liabilities)
        if "liabilities" in products and not item_errors:
            try:
                l_resp = client.liabilities_get(
                    LiabilitiesGetRequest(access_token=token)
                )
                liab = l_resp.get("liabilities") or {}

                for raw_cc in liab.get("credit") or []:
                    cc = raw_cc.to_dict() if hasattr(raw_cc, "to_dict") else dict(raw_cc)
                    aid = cc.get("account_id") or ""
                    acct = account_meta.get(aid, {})
                    aprs = cc.get("aprs") or []
                    purchase_apr = next(
                        (
                            a.get("apr_percentage")
                            for a in aprs
                            if a.get("apr_type") == "purchase_apr"
                        ),
                        aprs[0].get("apr_percentage") if aprs else None,
                    )
                    apr_notes = ", ".join(
                        f"{a.get('apr_type')}: {a.get('apr_percentage')}%"
                        for a in aprs
                        if a.get("apr_percentage") is not None
                    )
                    liabilities_out.append(
                        {
                            "institution": inst_name,
                            "account": _account_label(acct) if acct else aid,
                            "category": "Credit Card",
                            "current_balance": acct.get("current"),
                            "statement_or_origination": cc.get("last_statement_balance"),
                            "min_or_next_payment": cc.get("minimum_payment_amount"),
                            "next_due_date": _date_str(cc.get("next_payment_due_date")),
                            "apr": purchase_apr,
                            "last_payment": cc.get("last_payment_amount"),
                            "last_payment_date": _date_str(cc.get("last_payment_date")),
                            "notes": apr_notes,
                        }
                    )

                for raw_m in liab.get("mortgage") or []:
                    m = raw_m.to_dict() if hasattr(raw_m, "to_dict") else dict(raw_m)
                    aid = m.get("account_id") or ""
                    acct = account_meta.get(aid, {})
                    ir = m.get("interest_rate") or {}
                    notes_parts = [
                        p
                        for p in [
                            ir.get("type"),
                            m.get("loan_term"),
                            f"maturity {m.get('maturity_date')}" if m.get("maturity_date") else "",
                        ]
                        if p
                    ]
                    liabilities_out.append(
                        {
                            "institution": inst_name,
                            "account": _account_label(acct) if acct else aid,
                            "category": "Mortgage",
                            "current_balance": acct.get("current"),
                            "statement_or_origination": m.get("origination_principal_amount"),
                            "min_or_next_payment": m.get("next_monthly_payment"),
                            "next_due_date": _date_str(m.get("next_payment_due_date")),
                            "apr": ir.get("percentage"),
                            "last_payment": m.get("last_payment_amount"),
                            "last_payment_date": _date_str(m.get("last_payment_date")),
                            "notes": ", ".join(notes_parts),
                        }
                    )

                for raw_sl in liab.get("student") or []:
                    sl = raw_sl.to_dict() if hasattr(raw_sl, "to_dict") else dict(raw_sl)
                    aid = sl.get("account_id") or ""
                    acct = account_meta.get(aid, {})
                    status_type = (sl.get("loan_status") or {}).get("type") or ""
                    notes_parts = [
                        p
                        for p in [
                            status_type,
                            f"payoff {sl.get('expected_payoff_date')}"
                            if sl.get("expected_payoff_date")
                            else "",
                        ]
                        if p
                    ]
                    liabilities_out.append(
                        {
                            "institution": inst_name,
                            "account": _account_label(acct) if acct else aid,
                            "category": "Student Loan",
                            "current_balance": sl.get("outstanding_balance")
                            or acct.get("current"),
                            "statement_or_origination": sl.get("origination_principal_amount"),
                            "min_or_next_payment": sl.get("minimum_payment_amount"),
                            "next_due_date": _date_str(sl.get("next_payment_due_date")),
                            "apr": sl.get("interest_rate_percentage"),
                            "last_payment": sl.get("last_payment_amount"),
                            "last_payment_date": _date_str(sl.get("last_payment_date")),
                            "notes": ", ".join(notes_parts),
                        }
                    )
            except Exception as exc:
                item_errors.append(f"liabilities: {_short_error(exc)}")

        if not item_errors:
            with storage.transaction():
                storage.set_item_error(item_id, None)

        item_statuses.append(
            {
                "institution": inst_name,
                "accounts": acct_count,
                "products": ", ".join(products),
                "status": "OK" if not item_errors else "ERROR",
                "error": " | ".join(item_errors),
            }
        )

    # 4. Incremental Transactions Sync (non-blocking for cron reliability)
    try:
        sync_transactions(storage, wait_for_ready=False)
    except Exception:
        pass

    cutoff = (date.today() - timedelta(days=TXN_LOOKBACK_DAYS)).isoformat()
    txns_raw = storage.query_transactions(start_date=cutoff, limit=TXN_MAX_ROWS)
    txns_out: list[dict[str, Any]] = []
    for t in txns_raw:
        acct = account_meta.get(t["account_id"], {})
        txns_out.append(
            {
                "date": t.get("date") or "",
                "institution": acct.get("institution_name") or "",
                "account": _account_label(acct) if acct else t["account_id"],
                "merchant": t.get("merchant_name") or "",
                "name": t.get("name") or "",
                "category": t.get("category") or "",
                "subcategory": t.get("subcategory") or "",
                "amount": t.get("amount"),
                "pending": "Yes" if t.get("pending") else "No",
                "currency": t.get("iso_currency") or "USD",
            }
        )

    holdings_out.sort(key=lambda r: float(r["value"] or 0.0), reverse=True)
    accounts_out.sort(
        key=lambda r: (r["institution_name"], r["type"], -float(r["current"] or 0.0))
    )

    return {
        "updated_at": now_str,
        "accounts": accounts_out,
        "holdings": holdings_out,
        "liabilities": liabilities_out,
        "transactions": txns_out,
        "item_statuses": item_statuses,
    }


def build_sheet_tables(snap: dict[str, Any]) -> dict[str, list[list[Any]]]:
    updated = snap["updated_at"]
    accounts = snap["accounts"]
    holdings = snap["holdings"]
    liabilities = snap["liabilities"]
    transactions = snap["transactions"]
    statuses = snap["item_statuses"]

    # Net worth rollup
    banking_total = sum(
        float(a["current"] or 0.0) for a in accounts if a["type"] == "depository"
    )
    investments_total = sum(
        float(a["current"] or 0.0) for a in accounts if a["type"] == "investment"
    )
    other_assets = sum(
        float(a["current"] or 0.0)
        for a in accounts
        if a["type"] not in ("depository", "investment", "credit", "loan")
    )
    credit_total = sum(
        float(a["current"] or 0.0) for a in accounts if a["type"] == "credit"
    )
    loan_total = sum(
        float(a["current"] or 0.0) for a in accounts if a["type"] == "loan"
    )
    total_assets = banking_total + investments_total + other_assets
    total_liabilities = credit_total + loan_total
    net_worth = total_assets - total_liabilities

    summary_rows: list[list[Any]] = [
        ["Personal Finances Snapshot", updated],
        [],
        ["Category", "Amount (USD)"],
        ["Banking (Checking & Savings)", round(banking_total, 2)],
        ["Investments (Brokerages, IRAs, 529s, Crypto)", round(investments_total, 2)],
        ["Other Assets", round(other_assets, 2)],
        ["Total Assets", round(total_assets, 2)],
        ["Credit Cards", round(credit_total, 2)],
        ["Loans (Mortgage, Auto, Student)", round(loan_total, 2)],
        ["Total Liabilities", round(total_liabilities, 2)],
        ["Net Worth", round(net_worth, 2)],
        [],
        ["Linked Institutions", "Accounts Synced", "Products", "Status", "Error"],
    ]
    for s in statuses:
        summary_rows.append(
            [s["institution"], s["accounts"], s["products"], s["status"], s["error"]]
        )
    summary_rows.extend(
        [
            [],
            ["Notes"],
            [
                "Transactions tab covers the last "
                f"{TXN_LOOKBACK_DAYS} days (positive Amount = spend/outflow, "
                "negative Amount = income/deposit/refund)."
            ],
            [
                f"Counts: {len(accounts)} accounts, {len(holdings)} holdings, "
                f"{len(liabilities)} liability records, {len(transactions)} transactions."
            ],
        ]
    )

    accounts_rows: list[list[Any]] = [
        [
            "Updated",
            "Institution",
            "Account",
            "Mask",
            "Type",
            "Subtype",
            "Current Balance",
            "Available",
            "Credit Limit",
            "Currency",
        ]
    ]
    for a in accounts:
        accounts_rows.append(
            [
                updated,
                a["institution_name"],
                a["name"],
                a["mask"],
                a["type"],
                a["subtype"],
                _num(a["current"]),
                _num(a["available"]),
                _num(a["limit"]),
                a["iso_currency"],
            ]
        )

    holdings_rows: list[list[Any]] = [
        [
            "Updated",
            "Institution",
            "Account",
            "Ticker",
            "Security Name",
            "Asset Type",
            "Quantity",
            "Price",
            "Market Value",
            "Cost Basis",
            "Unrealized Gain/Loss",
            "Gain/Loss %",
            "Currency",
        ]
    ]
    for h in holdings:
        holdings_rows.append(
            [
                updated,
                h["institution"],
                h["account"],
                h["ticker"],
                h["name"],
                h["type"],
                _num(h["quantity"], 6),
                _num(h["price"], 4),
                _num(h["value"], 2),
                _num(h["cost_basis"], 2),
                _num(h["gain"], 2),
                _num(h["gain_pct"], 2),
                h["currency"],
            ]
        )

    liabilities_rows: list[list[Any]] = [
        [
            "Updated",
            "Institution",
            "Account",
            "Category",
            "Current Balance",
            "Last Statement / Origination",
            "Min / Next Payment",
            "Next Due Date",
            "APR / Interest %",
            "Last Payment",
            "Last Payment Date",
            "Notes",
        ]
    ]
    for l in liabilities:
        liabilities_rows.append(
            [
                updated,
                l["institution"],
                l["account"],
                l["category"],
                _num(l["current_balance"]),
                _num(l["statement_or_origination"]),
                _num(l["min_or_next_payment"]),
                l["next_due_date"],
                _num(l["apr"]),
                _num(l["last_payment"]),
                l["last_payment_date"],
                l["notes"],
            ]
        )

    transactions_rows: list[list[Any]] = [
        [
            "Date",
            "Institution",
            "Account",
            "Merchant",
            "Description",
            "Category",
            "Subcategory",
            "Amount",
            "Pending",
            "Currency",
        ]
    ]
    for t in transactions:
        transactions_rows.append(
            [
                t["date"],
                t["institution"],
                t["account"],
                t["merchant"],
                t["name"],
                t["category"],
                t["subcategory"],
                _num(t["amount"]),
                t["pending"],
                t["currency"],
            ]
        )

    return {
        "Summary": summary_rows,
        "Accounts": accounts_rows,
        "Holdings": holdings_rows,
        "Liabilities": liabilities_rows,
        "Transactions": transactions_rows,
    }


def get_or_create_worksheet(
    sh: gspread.Spreadsheet, title: str, rows: int, cols: int
) -> gspread.Worksheet:
    try:
        ws = sh.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=title, rows=max(rows + 10, 50), cols=max(cols + 2, 12))
    else:
        if ws.row_count < rows or ws.col_count < cols:
            ws.resize(rows=max(ws.row_count, rows + 10), cols=max(ws.col_count, cols))
    return ws


def push_to_sheets(tables: dict[str, list[list[Any]]]) -> None:
    creds_path = os.getenv("GOOGLE_CREDS_PATH", str(DEFAULT_CREDS_PATH))
    spreadsheet_id = os.getenv("GOOGLE_SHEETS_ID", "").strip()
    if not spreadsheet_id:
        raise RuntimeError(
            "GOOGLE_SHEETS_ID must be set in ~/.plaid-mcp/.env (or environment)."
        )

    gc = gspread.service_account(filename=creds_path)
    sh = gc.open_by_key(spreadsheet_id)

    ordered_ws: list[gspread.Worksheet] = []
    for tab in TAB_ORDER:
        data = tables[tab]
        max_cols = max((len(r) for r in data), default=1)
        ws = get_or_create_worksheet(sh, tab, rows=len(data), cols=max_cols)
        ws.clear()
        ws.update(values=data, range_name="A1", value_input_option="USER_ENTERED")
        if tab != "Summary":
            ws.freeze(rows=1)
        ordered_ws.append(ws)

    # Remove empty default Sheet1 if still present.
    try:
        sheet1 = sh.worksheet("Sheet1")
        if not sheet1.get_all_values():
            sh.del_worksheet(sheet1)
    except gspread.WorksheetNotFound:
        pass

    # Put tabs in a clean order (Summary first).
    remaining = [w for w in sh.worksheets() if w.title not in TAB_ORDER]
    sh.reorder_worksheets(ordered_ws + remaining)


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync Plaid financial data to Google Sheets.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Fetch Plaid data and print summary without writing to Sheets"
    )
    args = parser.parse_args()

    cfg = Config.from_env()
    storage = Storage(cfg.db_path)
    try:
        snap = fetch_plaid_snapshot(storage)
    finally:
        storage.close()

    tables = build_sheet_tables(snap)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "updated_at": snap["updated_at"],
                    "counts": {k: len(v) - 1 for k, v in tables.items() if k != "Summary"},
                    "item_statuses": snap["item_statuses"],
                },
                indent=2,
            )
        )
        return

    push_to_sheets(tables)
    print(
        f"[{snap['updated_at']}] Synced to Google Sheets: "
        f"{len(snap['accounts'])} accounts, {len(snap['holdings'])} holdings, "
        f"{len(snap['liabilities'])} liabilities, {len(snap['transactions'])} transactions."
    )
    for s in snap["item_statuses"]:
        if s["status"] != "OK":
            print(f"  WARN {s['institution']}: {s['error']}")


if __name__ == "__main__":
    main()
