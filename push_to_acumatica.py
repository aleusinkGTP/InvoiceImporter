"""
push_to_acumatica.py
--------------------
Takes a parsed invoice dict (from parse_invoice.py) and creates an AP Bill
in Acumatica via the REST API.

Debug a parsed invoice without actually pushing:
    python push_to_acumatica.py invoices/SanMar_Invoice_-_INV-158505346.pdf --dry-run

Config: set environment variables or edit the CONFIG block below.
"""

import os
import sys
import json
import argparse
import requests
from datetime import datetime
from pathlib import Path
from parse_invoice import parse_invoice


# ── Configuration ─────────────────────────────────────────────────────────────
# Set these as environment variables, or fill in directly for testing.

CONFIG = {
    "base_url":  os.getenv("ACUMATICA_URL",      "https://yourinstance.acumatica.com"),
    "company":   os.getenv("ACUMATICA_COMPANY",  "GolfTeamProducts"),
    "username":  os.getenv("ACUMATICA_USER",     ""),
    "password":  os.getenv("ACUMATICA_PASS",     ""),
    "endpoint":  "/entity/Default/23.200.001",   # adjust to your Acumatica version
}


# ── Auth ──────────────────────────────────────────────────────────────────────

def get_session(cfg: dict) -> requests.Session:
    session = requests.Session()
    login_url = f"{cfg['base_url']}/entity/auth/login"
    payload = {
        "name":     cfg["username"],
        "password": cfg["password"],
        "company":  cfg["company"],
    }
    resp = session.post(login_url, json=payload)
    resp.raise_for_status()
    return session


def logout_session(session: requests.Session, cfg: dict):
    try:
        session.post(f"{cfg['base_url']}/entity/auth/logout")
    except Exception:
        pass


# ── Payload builders ──────────────────────────────────────────────────────────

def format_date(date_str: str) -> str:
    """Normalize dates to YYYY-MM-DD for Acumatica."""
    if not date_str:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return date_str  # pass through if unrecognized


def clean_amount(amount_str: str) -> float:
    """Strip $, commas, handle negative."""
    if not amount_str:
        return 0.0
    cleaned = str(amount_str).replace("$", "").replace(",", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def build_bill_payload(parsed: dict) -> dict:
    """
    Build the Acumatica AP Bill REST payload from parsed invoice data.
    Acumatica endpoint: /entity/Default/{version}/Bill
    """
    header = parsed["header"]
    coding_mode = parsed["coding_mode"]
    doc_type = parsed["doc_type"]   # "bill" or "credit_adj"
    recipe = parsed["recipe"]

    # Acumatica type string
    type_map = {
        "bill":        "Bill",
        "credit_adj":  "Credit Adj",
        "debit_adj":   "Debit Adj",
        "prepayment":  "Prepayment",
    }
    acumatica_type = type_map.get(doc_type, "Bill")

    description = parsed.get("description") or f"Imported from PDF: {Path(parsed['pdf_path']).name}"

    payload = {
        "Type":            {"value": acumatica_type},
        "Vendor":          {"value": parsed["vendor_id"]},
        "ReferenceNbr":    {"value": header.get("invoice_number", "")},
        "Date":            {"value": format_date(header.get("invoice_date"))},
        "DueDate":         {"value": format_date(header.get("due_date"))},
        "VendorRef":       {"value": header.get("invoice_number", "")},
        "POOrderNbr":      {"value": parsed.get("po_ref") or ""},
        "Description":     {"value": description},
    }

    # ── Bill detail lines ──────────────────────────────────────────────────────

    if coding_mode == "invoice_level":
        # Single line, total amount, GL account from recipe
        payload["Details"] = [
            {
                "BranchID":   {"value": ""},          # fill if needed
                "AccountID":  {"value": recipe.get("gl_account", "")},
                "Qty":        {"value": 1},
                "UnitCost":   {"value": clean_amount(parsed.get("total"))},
                "Amount":     {"value": clean_amount(parsed.get("total"))},
                "Description":{"value": f"Invoice {header.get('invoice_number', '')}"},
            }
        ]

    elif coding_mode == "line_item":
        details = []
        for li in parsed.get("line_items", []):
            amount = clean_amount(li.get("amount") or li.get("total"))
            qty    = clean_amount(li.get("quantity") or li.get("shipped_qty") or "1")
            desc_parts = [
                li.get("description", ""),
                li.get("item_number") or li.get("material_no", ""),
                li.get("color", ""),
                li.get("size", ""),
            ]
            desc = " | ".join(p for p in desc_parts if p)

            details.append({
                "AccountID":  {"value": li.get("gl_account") or recipe.get("gl_account", "")},
                "Qty":        {"value": qty},
                "UnitCost":   {"value": clean_amount(li.get("unit_price", "0"))},
                "Amount":     {"value": amount},
                "Description":{"value": desc[:255]},  # Acumatica field limit
            })
        payload["Details"] = details

    elif coding_mode == "inventory_po":
        # One line per item; Acumatica will match against PO via POOrderNbr.
        # Item numbers go into InventoryID so Acumatica can do PO receipt matching.
        details = []
        for li in parsed.get("line_items", []):
            amount  = clean_amount(li.get("amount") or li.get("total"))
            qty     = clean_amount(li.get("shipped_qty") or li.get("quantity") or "1")
            item_no = li.get("material_no") or li.get("item_number", "")

            details.append({
                "InventoryID": {"value": item_no},
                "Qty":         {"value": qty},
                "UnitCost":    {"value": clean_amount(li.get("unit_price", "0"))},
                "Amount":      {"value": amount},
                "Description": {"value": li.get("description", "")[:255]},
            })
        payload["Details"] = details

    return payload


# ── Push ──────────────────────────────────────────────────────────────────────

def push_bill(parsed: dict, cfg: dict, dry_run: bool = False) -> dict:
    """
    Build payload and POST to Acumatica. Returns result dict.
    If dry_run=True, just prints the payload without pushing.
    """
    payload = build_bill_payload(parsed)

    if dry_run:
        print("\n  ── DRY RUN PAYLOAD ──────────────────────────────────────────")
        print(json.dumps(payload, indent=2))
        return {"status": "dry_run", "payload": payload}

    try:
        session = get_session(cfg)
    except Exception as e:
        return {"status": "auth_error", "error": str(e)}

    try:
        url = f"{cfg['base_url']}{cfg['endpoint']}/Bill"
        resp = session.put(url, json=payload)

        if resp.status_code in (200, 201):
            data = resp.json()
            ref_nbr = data.get("ReferenceNbr", {}).get("value", "?")
            return {"status": "success", "acumatica_ref": ref_nbr, "payload": payload}
        else:
            return {
                "status": "api_error",
                "http_status": resp.status_code,
                "response": resp.text[:1000],
                "payload": payload,
            }
    except Exception as e:
        return {"status": "exception", "error": str(e), "payload": payload}
    finally:
        logout_session(session, cfg)


# ── Debug entry point ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Push an AP invoice to Acumatica")
    parser.add_argument("pdf", help="Path to invoice PDF")
    parser.add_argument("--dry-run", action="store_true", help="Build payload but don't push")
    parser.add_argument("--debug",   action="store_true", help="Verbose parse output")
    args = parser.parse_args()

    print(f"\n{'='*60}")
    print(f"  PUSH: {Path(args.pdf).name}")
    print(f"{'='*60}")

    parsed = parse_invoice(args.pdf, debug=args.debug)

    if parsed["status"] == "unknown_vendor":
        print("\n  ❌ Unknown vendor — run onboard_vendor.py first")
        sys.exit(1)

    print(f"\n  Vendor:    {parsed['vendor_key']} ({parsed['vendor_id']})")
    print(f"  Doc type:  {parsed['doc_type']}")
    print(f"  Invoice #: {parsed['header'].get('invoice_number')}")
    print(f"  Total:     {parsed['total']}")
    print(f"  Lines:     {len(parsed['line_items'])}")
    print(f"  PO Ref:    {parsed['po_ref']}")

    result = push_bill(parsed, CONFIG, dry_run=args.dry_run)

    print(f"\n  Status: {result['status']}")
    if result["status"] == "success":
        print(f"  Acumatica Ref: {result['acumatica_ref']}")
    elif result["status"] == "api_error":
        print(f"  HTTP {result['http_status']}: {result['response']}")
    elif result["status"] in ("auth_error", "exception"):
        print(f"  Error: {result.get('error')}")
