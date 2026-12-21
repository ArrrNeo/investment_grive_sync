#!/usr/bin/env python3
"""Re-authenticate an existing Plaid Item via Hosted Link Update Mode.

Update Mode refreshes the existing access_token in place without creating a new
Plaid Item (so it never burns an extra Free Trial Item slot).

Usage:
    uv run python update_item.py Robinhood
    uv run python update_item.py Robinhood --no-poll   # print URL only
    uv run python update_item.py --verify Robinhood    # check connection & clear error
"""

from __future__ import annotations

import argparse
import sys
import time
import webbrowser
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path.home() / ".plaid-mcp" / ".env")

from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.link_token_create_hosted_link import LinkTokenCreateHostedLink
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
from plaid.model.link_token_get_request import LinkTokenGetRequest

from plaid_mcp.client import get_client
from plaid_mcp.config import Config
from plaid_mcp.storage import Storage


def find_item(storage: Storage, query: str | None) -> dict:
    items = storage.list_items()
    if not items:
        sys.exit("No linked institutions found in ~/.plaid-mcp/plaid.db.")

    if query:
        q = query.lower()
        matches = [
            i
            for i in items
            if q in (i.get("institution_name") or "").lower()
            or q == i["item_id"].lower()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(f"{m['institution_name']} ({m['item_id']})" for m in matches)
            sys.exit(f"Multiple items matched {query!r}: {names}")
        sys.exit(f"No linked institution matched {query!r}.")

    errored = [i for i in items if i.get("last_error")]
    if len(errored) == 1:
        return errored[0]

    print("Specify an institution name or item_id:")
    for i in items:
        status = "ERROR" if i.get("last_error") else "OK"
        print(f"  - {i.get('institution_name')}  item_id={i['item_id']}  [{status}]")
    sys.exit(1)


def verify_and_refresh(storage: Storage, item: dict) -> bool:
    client = get_client()
    access_token = storage.get_access_token(item["item_id"])
    try:
        resp = client.accounts_get(AccountsGetRequest(access_token=access_token))
    except Exception as exc:
        print(f"Verification failed for {item['institution_name']}: {exc}")
        return False

    accounts = resp["accounts"]
    with storage.transaction():
        storage.set_item_error(item["item_id"], None)
        for acct in accounts:
            storage.upsert_account(
                item["item_id"],
                {
                    "account_id": acct["account_id"],
                    "name": acct.get("name"),
                    "official_name": acct.get("official_name"),
                    "type": str(acct.get("type")) if acct.get("type") else None,
                    "subtype": str(acct.get("subtype")) if acct.get("subtype") else None,
                    "mask": acct.get("mask"),
                    "iso_currency": (acct.get("balances") or {}).get("iso_currency_code"),
                },
            )
    print(f"Verified {item['institution_name']} ({len(accounts)} accounts live, last_error cleared).")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-auth a Plaid Item via Hosted Link Update Mode.")
    parser.add_argument("target", nargs="?", help="Institution name (e.g. Robinhood) or item_id")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    parser.add_argument("--no-poll", action="store_true", help="Print Update Mode URL and exit immediately")
    parser.add_argument("--verify", action="store_true", help="Only verify the item and clear last_error")
    parser.add_argument("--timeout", type=int, default=600, help="Polling timeout in seconds")
    args = parser.parse_args()

    cfg = Config.from_env()
    storage = Storage(cfg.db_path)
    try:
        item = find_item(storage, args.target)
        if args.verify:
            ok = verify_and_refresh(storage, item)
            sys.exit(0 if ok else 1)

        access_token = storage.get_access_token(item["item_id"])
        client = get_client()

        # Update Mode: pass access_token and omit products so Plaid refreshes in place.
        req = LinkTokenCreateRequest(
            client_name=cfg.client_name,
            language="en",
            country_codes=cfg.as_country_codes(),
            user=LinkTokenCreateRequestUser(client_user_id="plaid-mcp-user"),
            access_token=access_token,
            hosted_link=LinkTokenCreateHostedLink(),
        )
        resp = client.link_token_create(req)
        link_token = resp["link_token"]
        hosted_url = resp.get("hosted_link_url")

        print(f"Update Mode link for {item['institution_name']} (item_id={item['item_id']}):")
        print(f"\n  {hosted_url}\n")
        print(f"Expires: {resp.get('expiration')}")

        if not args.no_open and hosted_url:
            try:
                webbrowser.open(hosted_url)
            except Exception:
                pass

        if args.no_poll:
            return

        print("Waiting for you to finish re-authentication in the browser (Ctrl-C to stop)...")
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            status = client.link_token_get(LinkTokenGetRequest(link_token=link_token))
            for session in status.get("link_sessions") or []:
                if session.get("finished_at"):
                    print("Link session finished — verifying connection...")
                    ok = verify_and_refresh(storage, item)
                    sys.exit(0 if ok else 1)
            time.sleep(3)

        print("Timed out waiting for Link Update Mode to finish.")
        sys.exit(2)
    finally:
        storage.close()


if __name__ == "__main__":
    main()
