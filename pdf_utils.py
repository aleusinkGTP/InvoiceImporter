"""
pdf_utils.py
------------
Low-level PDF text extraction using pdfplumber.
Run standalone to debug any invoice:
    python pdf_utils.py invoices/SanMar_Invoice_-_INV-158505346.pdf
"""

import pdfplumber
import json
import sys
from pathlib import Path


def extract_pages(pdf_path: str) -> list[dict]:
    """
    Extract text and tables from every page of a PDF.
    Returns a list of dicts, one per page:
        {
            "page_num": 1,
            "text": "...",          # full raw text, good for header fields
            "tables": [[...], ...]  # list of tables, each a list of rows
        }
    """
    results = []
    with pdfplumber.open(pdf_path) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            tables = page.extract_tables() or []
            # Clean up None cells
            cleaned_tables = []
            for table in tables:
                cleaned = [
                    [cell.strip() if cell else "" for cell in row]
                    for row in table
                ]
                cleaned_tables.append(cleaned)
            results.append({
                "page_num": i,
                "text": text,
                "tables": cleaned_tables
            })
    return results


def detect_vendor(pages: list[dict]) -> str | None:
    """
    Identify vendor from first-page text.
    Returns a vendor key string or None if unknown.
    """
    first_page_text = pages[0]["text"].lower() if pages else ""

    vendor_signatures = {
        "sanmar":          ["sanmar corporation", "sanmar.com", "www.sanmar.com"],
        "adidas":          ["adidas america", "800-4-adidas", "adidas invoice no"],
        "wellington_house":["wellington house", "wellingtonhouse", "19520 n.e. san rafael"],
    }

    for vendor_key, signatures in vendor_signatures.items():
        if any(sig in first_page_text for sig in signatures):
            return vendor_key

    return None


def get_first_page_text(pdf_path: str) -> str:
    """Convenience: just the first page text."""
    pages = extract_pages(pdf_path)
    return pages[0]["text"] if pages else ""


# ── Debug entry point ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python pdf_utils.py <invoice.pdf>")
        sys.exit(1)

    path = sys.argv[1]
    print(f"\n{'='*60}")
    print(f"  PDF DEBUG: {Path(path).name}")
    print(f"{'='*60}")

    pages = extract_pages(path)
    vendor = detect_vendor(pages)
    print(f"\n  Detected vendor: {vendor or '(unknown)'}\n")

    for page in pages:
        print(f"\n--- Page {page['page_num']} TEXT ---")
        print(page["text"])

        if page["tables"]:
            for t_idx, table in enumerate(page["tables"], 1):
                print(f"\n--- Page {page['page_num']} TABLE {t_idx} ---")
                for row in table:
                    print(row)
        else:
            print("  (no tables extracted)")
