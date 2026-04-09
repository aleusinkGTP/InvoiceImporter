"""
parse_invoice.py
----------------
Given a PDF path, detect the vendor, load the recipe, and extract a
structured invoice dict ready for Acumatica import.

Debug a single invoice:
    python parse_invoice.py invoices/6165064513.PDF
    python parse_invoice.py invoices/6165064513.PDF --debug
"""

import re
import sys
import json
import yaml
import argparse
from pathlib import Path
from pdf_utils import extract_pages, detect_vendor
import json as _json


RECIPES_DIR = Path(__file__).parent / "recipes"


def _load_coding(vendor_key: str) -> dict:
    path = RECIPES_DIR / f"{vendor_key}_coding.json"
    if not path.exists():
        return {}
    try:
        return _json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _apply_coding(line_items: list, recipe: dict, vendor_key: str) -> list:
    key_fields = recipe.get("coding_key_fields", [])
    if not key_fields or not line_items:
        return line_items
    memory = _load_coding(vendor_key)
    for li in line_items:
        key = "|".join(str(li.get(f, "")) for f in key_fields)
        li["gl_account"] = memory.get(key, {}).get("gl_account", "")
    return line_items


# ── Recipe loading ────────────────────────────────────────────────────────────

def load_recipe(vendor_key: str) -> dict:
    path = RECIPES_DIR / f"{vendor_key}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"No recipe found for vendor '{vendor_key}' at {path}")
    with open(path) as f:
        return yaml.safe_load(f)


# ── Header extraction ─────────────────────────────────────────────────────────

def extract_header(pages: list[dict], recipe: dict, debug: bool = False) -> dict:
    """Run each header_field regex against the full concatenated page text."""
    full_text = "\n".join(p["text"] for p in pages)
    header = {}

    for field_name, cfg in recipe.get("header_fields", {}).items():
        pattern = cfg["pattern"]
        match = re.search(pattern, full_text, re.IGNORECASE | re.MULTILINE)
        if match:
            header[field_name] = match.group(1).strip()
        else:
            header[field_name] = None
            if debug:
                print(f"  [WARN] header field '{field_name}' not matched (pattern: {pattern})")

    if debug:
        print(f"\n  Header extracted: {json.dumps(header, indent=4)}")

    return header


# ── Total extraction ──────────────────────────────────────────────────────────

def extract_total(pages: list[dict], recipe: dict, debug: bool = False) -> str | None:
    cfg = recipe.get("total_field", {})
    pattern = cfg.get("pattern")
    page_target = cfg.get("page", "last")

    if not pattern:
        return None

    if page_target == "last":
        text = pages[-1]["text"]
    elif isinstance(page_target, int):
        text = pages[page_target - 1]["text"]
    else:
        text = "\n".join(p["text"] for p in pages)

    match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
    total = match.group(1).strip() if match else None

    if debug:
        print(f"\n  Total extracted: {total}")

    return total


# ── Line item extraction ──────────────────────────────────────────────────────

def extract_line_items_from_tables(pages: list[dict], recipe: dict, debug: bool = False) -> list[dict]:
    """Extract line items using pdfplumber's table detection."""
    cfg = recipe.get("line_items", {})
    col_map = cfg.get("columns", {})
    skip_col0 = set(cfg.get("skip_if_col0_matches", []))
    skip_empty_amount = cfg.get("skip_if_amount_empty", True)
    amount_col = col_map.get("amount", col_map.get("total"))
    all_rows = []

    # ── Mode: each table is a single line item (SanMar style) ────────────────
    if cfg.get("single_row_tables"):
        expected_cols = cfg.get("expected_col_count", 8)
        col0_pattern  = cfg.get("col0_pattern")

        for page in pages:
            for table in page["tables"]:
                if not table:
                    continue
                row = table[0]  # single-row tables
                if len(row) != expected_cols:
                    continue
                col0 = row[0] or ""
                if col0 in skip_col0:
                    continue
                if col0_pattern and not re.match(col0_pattern, col0):
                    continue
                if skip_empty_amount and amount_col is not None:
                    amt = row[amount_col] if len(row) > amount_col else ""
                    if not amt:
                        continue
                item = {}
                for field, idx in col_map.items():
                    val = row[idx] if len(row) > idx and row[idx] else ""
                    item[field] = val.replace("\n", " ").strip()
                all_rows.append(item)

    # ── Mode: standard multi-row table with a header row ─────────────────────
    else:
        header_contains = cfg.get("header_row_contains", "")
        past_header = False

        for page in pages:
            for table in page["tables"]:
                for row in table:
                    if not past_header:
                        row_text = " ".join(str(c) for c in row)
                        if header_contains.lower() in row_text.lower():
                            past_header = True
                        continue
                    col0 = row[0] if row else ""
                    if col0 in skip_col0:
                        continue
                    if skip_empty_amount and amount_col is not None:
                        amt = row[amount_col] if len(row) > amount_col else ""
                        if not amt:
                            continue
                    if col0 == "" and all(c == "" for c in row[1:3]):
                        continue
                    item = {}
                    for field, idx in col_map.items():
                        val = row[idx] if len(row) > idx and row[idx] else ""
                        item[field] = val.replace("\n", " ").strip()
                    if any(v for v in item.values()):
                        all_rows.append(item)

    if debug:
        print(f"\n  Line items (table mode): {len(all_rows)} rows")
        for r in all_rows:
            print(f"    {r}")

    return all_rows


def extract_line_items_from_text(pages: list[dict], recipe: dict, debug: bool = False) -> list[dict]:
    """Extract line items using regex on raw text (for adidas-style layouts)."""
    cfg = recipe.get("line_items", {})
    pattern = cfg.get("line_pattern")
    col_map = cfg.get("columns", {})

    if not pattern:
        return []

    full_text = "\n".join(p["text"] for p in pages)
    all_rows = []

    for match in re.finditer(pattern, full_text, re.MULTILINE):
        item = {}
        for field, group_idx in col_map.items():
            try:
                item[field] = match.group(group_idx).strip()
            except IndexError:
                item[field] = ""
        all_rows.append(item)

    if debug:
        print(f"\n  Line items (text/regex mode): {len(all_rows)} rows")
        for r in all_rows:
            print(f"    {r}")

    return all_rows


def extract_line_items(pages: list[dict], recipe: dict, debug: bool = False) -> list[dict]:
    cfg = recipe.get("line_items", {})
    if cfg.get("use_table"):
        return extract_line_items_from_tables(pages, recipe, debug)
    elif cfg.get("use_text_regex"):
        return extract_line_items_from_text(pages, recipe, debug)
    return []


# ── Document type detection ───────────────────────────────────────────────────

def detect_doc_type(header: dict, recipe: dict) -> str:
    """Returns 'bill' or 'credit_adj'."""
    field = recipe.get("doc_type_field", "invoice_number")
    prefix = recipe.get("doc_type_credit_prefix")
    value = header.get(field, "") or ""
    if prefix and value.startswith(prefix):
        return "credit_adj"
    return "bill"


# ── Main parse function ───────────────────────────────────────────────────────

def parse_invoice(pdf_path: str, debug: bool = False) -> dict:
    """
    Full pipeline: PDF → vendor detection → recipe → structured dict.
    Returns a dict with keys: vendor_key, recipe, doc_type, header, total, line_items, po_ref
    """
    pages = extract_pages(pdf_path)
    vendor_key = detect_vendor(pages)

    if not vendor_key:
        return {
            "status": "unknown_vendor",
            "pdf_path": pdf_path,
            "first_page_text": pages[0]["text"] if pages else ""
        }

    recipe = load_recipe(vendor_key)
    header = extract_header(pages, recipe, debug)
    total  = extract_total(pages, recipe, debug)
    lines  = extract_line_items(pages, recipe, debug)
    lines  = _apply_coding(lines, recipe, vendor_key)
    doc_type = detect_doc_type(header, recipe)

    # Resolve PO reference value
    po_ref_field = recipe.get("po_ref_field")
    po_ref = header.get(po_ref_field) if po_ref_field else None

    result = {
        "status": "parsed",
        "pdf_path": str(pdf_path),
        "vendor_key": vendor_key,
        "vendor_id": recipe.get("vendor_id"),
        "coding_mode": recipe.get("coding_mode"),
        "doc_type": doc_type,           # "bill" | "credit_adj" | "debit_adj" | "prepayment"
        "po_ref": po_ref,
        "description": "",              # user-fillable in UI
        "header": header,
        "total": total,
        "line_items": lines,
        "recipe": recipe,
    }

    return result


# ── Debug entry point ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Parse an AP invoice PDF")
    parser.add_argument("pdf", help="Path to invoice PDF")
    parser.add_argument("--debug", action="store_true", help="Verbose extraction output")
    args = parser.parse_args()

    print(f"\n{'='*60}")
    print(f"  PARSE: {Path(args.pdf).name}")
    print(f"{'='*60}")

    result = parse_invoice(args.pdf, debug=args.debug)

    if result["status"] == "unknown_vendor":
        print("\n  ❌ UNKNOWN VENDOR — needs onboarding")
        print(f"\n  First page text preview:\n{result['first_page_text'][:500]}")
    else:
        print(f"\n  Vendor:      {result['vendor_key']} ({result['vendor_id']})")
        print(f"  Doc type:    {result['doc_type']}")
        print(f"  Coding mode: {result['coding_mode']}")
        print(f"  Invoice #:   {result['header'].get('invoice_number')}")
        print(f"  Date:        {result['header'].get('invoice_date')}")
        print(f"  Due:         {result['header'].get('due_date')}")
        print(f"  PO Ref:      {result['po_ref']}")
        print(f"  Total:       {result['total']}")
        print(f"  Line items:  {len(result['line_items'])}")

        if result["line_items"]:
            print("\n  Line items:")
            for i, li in enumerate(result["line_items"], 1):
                print(f"    [{i}] {li}")

    print()
