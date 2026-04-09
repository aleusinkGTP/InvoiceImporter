"""
onboard_vendor.py
-----------------
Send an unknown vendor invoice to Claude to generate a draft recipe,
then walk through an interactive Q&A to fill in Acumatica-specific fields.

Usage:
    python onboard_vendor.py invoices/some_new_vendor.pdf
"""

import sys
import base64
import json
import re
import yaml
import anthropic
from pathlib import Path
from pdf_utils import extract_pages, detect_vendor

RECIPES_DIR = Path(__file__).parent / "recipes"

SYSTEM_PROMPT = """
You are an AP document analyst helping configure an invoice parsing system.

You will receive the text content of a vendor invoice. Your job is to:
1. Identify the vendor name and key contact/remit-to details
2. Analyze the invoice layout to determine the best parsing approach
3. Suggest a coding_mode: one of:
   - "invoice_level"  → simple vendors, one GL account, no line detail needed
   - "line_item"      → need SKU-level detail in Acumatica AP bill lines
   - "inventory_po"   → items tie to open Purchase Orders in Acumatica
4. Identify the field that should be used as the PO Reference on the bill
   (usually Customer PO, Invoice Number, or Order Number)
5. Identify regex patterns for key header fields
6. Identify how line items are structured (table columns, or text pattern)
7. Identify payment terms and typical due date pattern

Return ONLY a JSON object (no markdown, no explanation) with this structure:
{
  "vendor_name": "...",
  "vendor_id_suggestion": "SHORT_ACUMATICA_ID",
  "coding_mode": "invoice_level | line_item | inventory_po",
  "coding_mode_reason": "one sentence explaining why",
  "po_ref_field": "the field name whose value goes on the PO ref",
  "po_ref_field_example": "example value from this invoice",
  "terms": "Net30 / Net90 / etc or null",
  "doc_type_credit_prefix": "prefix string that indicates a credit memo, or null",
  "header_fields": {
    "invoice_number": {"pattern": "regex with one capture group"},
    "invoice_date":   {"pattern": "regex with one capture group"},
    "due_date":       {"pattern": "regex with one capture group"},
    "customer_po":    {"pattern": "regex or null if not present"}
  },
  "total_field": {
    "pattern": "regex with one capture group for the amount",
    "page": "last"
  },
  "line_items": {
    "use_table": true,
    "single_row_tables": false,
    "expected_col_count": null,
    "col0_pattern": null,
    "header_row_contains": "text in the header row, or null",
    "columns": {
      "field_name": column_index
    },
    "skip_if_col0_matches": [],
    "skip_if_amount_empty": true,
    "use_text_regex": false,
    "line_pattern": null
  },
  "notes": "any important observations about this vendor's invoice format"
}
""".strip()


def pdf_to_text(pdf_path: str) -> str:
    """Extract all text from PDF for sending to Claude."""
    pages = extract_pages(pdf_path)
    parts = []
    for page in pages:
        parts.append(f"=== PAGE {page['page_num']} ===")
        parts.append(page["text"])
        if page["tables"]:
            parts.append(f"  [Tables detected: {len(page['tables'])}]")
            for i, table in enumerate(page["tables"], 1):
                parts.append(f"  Table {i}: {table}")
    return "\n".join(parts)


def call_claude_for_recipe(pdf_text: str) -> dict:
    """Send invoice text to Claude API and get back a draft recipe dict."""
    client = anthropic.Anthropic()

    response = client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=2000,
        system=SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": f"Here is the invoice text to analyze:\n\n{pdf_text}"
            }
        ]
    )

    raw = response.content[0].text.strip()

    # Strip markdown code fences if present
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)

    return json.loads(raw)


def prompt(label: str, default: str = None, required: bool = False) -> str:
    """Simple interactive prompt."""
    if default:
        display = f"{label} [{default}]: "
    else:
        display = f"{label}: "

    while True:
        val = input(display).strip()
        if not val and default:
            return default
        if not val and required:
            print("  (required — please enter a value)")
            continue
        return val or ""


def build_recipe_from_draft(draft: dict, vendor_key: str, vendor_id: str,
                             gl_account: str, coding_mode: str) -> dict:
    """Assemble the final YAML-ready recipe dict from the draft + user answers."""
    recipe = {
        "vendor_id":   vendor_id,
        "vendor_name": draft.get("vendor_name", ""),
        "coding_mode": coding_mode,
        "po_matching": coding_mode == "inventory_po",
        "po_ref_field": draft.get("po_ref_field", "invoice_number"),
        "gl_account":  gl_account,
        "terms":       draft.get("terms"),
        "doc_type_field": "invoice_number",
        "doc_type_credit_prefix": draft.get("doc_type_credit_prefix"),
        "header_fields": draft.get("header_fields", {}),
        "total_field":   draft.get("total_field", {}),
        "line_items":    draft.get("line_items", {}),
    }
    return recipe


def save_recipe(recipe: dict, vendor_key: str) -> Path:
    RECIPES_DIR.mkdir(exist_ok=True)
    out_path = RECIPES_DIR / f"{vendor_key}.yaml"

    # Add a comment header
    header_comment = f"# recipes/{vendor_key}.yaml\n# Auto-generated by onboard_vendor.py\n# Review and adjust before production use.\n\n"

    with open(out_path, "w") as f:
        f.write(header_comment)
        yaml.dump(recipe, f, default_flow_style=False, sort_keys=False, allow_unicode=True)

    return out_path


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    if len(sys.argv) < 2:
        print("Usage: python onboard_vendor.py <invoice.pdf>")
        sys.exit(1)

    pdf_path = sys.argv[1]
    pdf_name = Path(pdf_path).name

    # Check if vendor already known
    pages = extract_pages(pdf_path)
    existing_vendor = detect_vendor(pages)
    if existing_vendor:
        print(f"\n  ✓ Vendor already recognized: '{existing_vendor}'")
        print(f"    Recipe: recipes/{existing_vendor}.yaml")
        print("    Use --force to re-onboard.")
        sys.exit(0)

    print(f"\n{'='*60}")
    print(f"  NEW VENDOR ONBOARDING: {pdf_name}")
    print(f"{'='*60}")
    print("\n  🔍 Analyzing invoice with Claude API...\n")

    pdf_text = pdf_to_text(pdf_path)

    try:
        draft = call_claude_for_recipe(pdf_text)
    except Exception as e:
        print(f"\n  ❌ Claude API error: {e}")
        sys.exit(1)

    # ── Show draft ────────────────────────────────────────────────────────────
    print("  ─── CLAUDE'S DRAFT RECIPE ───────────────────────────────────")
    print(f"  Vendor name:       {draft.get('vendor_name')}")
    print(f"  Suggested ID:      {draft.get('vendor_id_suggestion')}")
    print(f"  Coding mode:       {draft.get('coding_mode')}")
    print(f"  Reason:            {draft.get('coding_mode_reason')}")
    print(f"  PO ref field:      {draft.get('po_ref_field')}  (e.g. '{draft.get('po_ref_field_example')}')")
    print(f"  Terms:             {draft.get('terms')}")
    print(f"  Notes:             {draft.get('notes')}")
    print()

    # ── Interactive Q&A ───────────────────────────────────────────────────────
    print("  ─── YOUR INPUTS ─────────────────────────────────────────────")

    vendor_id = prompt(
        "  [1] Acumatica Vendor ID",
        default=draft.get("vendor_id_suggestion", ""),
        required=True
    )

    vendor_key = prompt(
        "  [2] Recipe filename key (e.g. 'acme_corp')",
        default=re.sub(r"[^a-z0-9]+", "_", draft.get("vendor_name", "").lower()).strip("_"),
        required=True
    )

    coding_mode = prompt(
        "  [3] Coding mode (line_item / invoice_level / inventory_po)",
        default=draft.get("coding_mode", "invoice_level"),
        required=True
    )

    gl_account = prompt(
        "  [4] GL/Expense account number",
        default="50000",
        required=True
    )

    save_confirm = prompt(
        f"  [5] Save recipe as 'recipes/{vendor_key}.yaml'? (y/n)",
        default="y"
    )

    if save_confirm.lower() != "y":
        print("\n  Aborted — recipe not saved.")
        print("\n  Draft JSON for reference:")
        print(json.dumps(draft, indent=2))
        sys.exit(0)

    # ── Build and save ────────────────────────────────────────────────────────
    recipe = build_recipe_from_draft(draft, vendor_key, vendor_id, gl_account, coding_mode)
    out_path = save_recipe(recipe, vendor_key)

    print(f"\n  ✅ Recipe saved to: {out_path}")
    print()
    print("  IMPORTANT: Open the recipe and:")
    print("    • Add a vendor detection signature to pdf_utils.py detect_vendor()")
    print("    • Test with: python parse_invoice.py <that_invoice.pdf> --debug")
    print("    • Review GL account and coding mode before going live")
    print()


if __name__ == "__main__":
    main()
