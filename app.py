"""
app.py
------
Flask backend for the AP Import GUI.

Run:
    python app.py
Then open: http://localhost:5050
"""

import os
import json
import shutil
import logging
import traceback
from datetime import datetime
from pathlib import Path

from flask import Flask, render_template, request, jsonify, send_file, abort

# Import our pipeline modules
import sys
sys.path.insert(0, str(Path(__file__).parent))
from pdf_utils import extract_pages, detect_vendor
from parse_invoice import parse_invoice, load_recipe
from push_to_acumatica import push_bill, build_bill_payload, CONFIG

# ── Setup ─────────────────────────────────────────────────────────────────────

BASE_DIR      = Path(__file__).parent
INVOICES_DIR  = BASE_DIR / "invoices"
REVIEW_DIR    = BASE_DIR / "review_queue"
LOGS_DIR      = BASE_DIR / "logs"
RECIPES_DIR   = BASE_DIR / "recipes"

for d in [INVOICES_DIR, REVIEW_DIR, LOGS_DIR, RECIPES_DIR]:
    d.mkdir(exist_ok=True)

logging.basicConfig(
    filename=LOGS_DIR / "ap_import.log",
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s"
)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32MB upload limit


# ── Helpers ───────────────────────────────────────────────────────────────────

def save_coding(vendor_key: str, entries: list):
    import json as _json
    path = RECIPES_DIR / f"{vendor_key}_coding.json"
    existing = {}
    if path.exists():
        try:
            existing = _json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    for entry in entries:
        key = entry.get("key", "")
        gl  = entry.get("gl_account", "").strip()
        labels = entry.get("labels", {})
        if key and gl:
            existing[key] = {"gl_account": gl, "labels": labels}
    path.write_text(_json.dumps(existing, indent=2), encoding="utf-8")


def log_action(action: str, data: dict):
    entry = {"ts": datetime.now().isoformat(), "action": action, **data}
    logging.info(json.dumps(entry))
    log_file = LOGS_DIR / f"{datetime.now().strftime('%Y-%m')}.jsonl"
    with open(log_file, "a") as f:
        f.write(json.dumps(entry) + "\n")


def get_invoice_list(directory: Path) -> list[dict]:
    files = sorted({f for f in directory.glob("*") if f.suffix.lower() == ".pdf"})
    results = []
    for f in files:
        try:
            pages = extract_pages(str(f))
            vendor = detect_vendor(pages) or "unknown"
        except Exception:
            vendor = "error"
        results.append({
            "filename": f.name,
            "vendor": vendor,
            "size_kb": round(f.stat().st_size / 1024, 1),
            "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "in_review": directory == REVIEW_DIR,
        })
    return results


def validate_parsed(parsed: dict) -> dict:
    """
    Run validation checks on a parsed invoice.
    Returns { "valid": bool, "checks": [ { "name", "status", "message" } ] }
    """
    checks = []

    # 1. Vendor recognized
    checks.append({
        "name": "Vendor recognized",
        "status": "pass" if parsed.get("status") == "parsed" else "fail",
        "message": parsed.get("vendor_key", "Unknown vendor") if parsed.get("status") == "parsed"
                   else "Vendor not in recipe library"
    })

    if parsed.get("status") != "parsed":
        return {"valid": False, "checks": checks}

    # 2. Invoice number present
    inv_num = parsed["header"].get("invoice_number")
    checks.append({
        "name": "Invoice number",
        "status": "pass" if inv_num else "warn",
        "message": inv_num or "Missing — will need manual entry"
    })

    # 3. Invoice date present
    inv_date = parsed["header"].get("invoice_date")
    checks.append({
        "name": "Invoice date",
        "status": "pass" if inv_date else "fail",
        "message": inv_date or "Missing"
    })

    # 4. Due date present
    due_date = parsed["header"].get("due_date")
    checks.append({
        "name": "Due date",
        "status": "pass" if due_date else "warn",
        "message": due_date or "Missing — terms may apply"
    })

    # 5. Total extracted
    total_str = parsed.get("total")
    checks.append({
        "name": "Total amount",
        "status": "pass" if total_str else "fail",
        "message": f"${total_str}" if total_str else "Could not extract total"
    })

    # 6. Line items present (if coding_mode requires them)
    coding_mode = parsed.get("coding_mode")
    line_items = parsed.get("line_items", [])
    if coding_mode in ("line_item", "inventory_po"):
        checks.append({
            "name": "Line items",
            "status": "pass" if line_items else "fail",
            "message": f"{len(line_items)} line(s) extracted" if line_items else "No line items found"
        })

        # 7. Line item sum vs total
        if line_items and total_str:
            try:
                total_val = float(total_str.replace(",", "").replace("$", ""))
                line_sum = sum(
                    float(str(li.get("amount") or li.get("total") or "0")
                          .replace(",", "").replace("$", ""))
                    for li in line_items
                )
                diff = abs(total_val - line_sum)
                if diff < 0.02:
                    checks.append({
                        "name": "Line items sum to total",
                        "status": "pass",
                        "message": f"${line_sum:,.2f} ✓"
                    })
                else:
                    checks.append({
                        "name": "Line items sum to total",
                        "status": "warn",
                        "message": f"Lines sum to ${line_sum:,.2f}, total is ${total_val:,.2f} (Δ ${diff:,.2f}) — may be missing lines"
                    })
            except Exception:
                checks.append({
                    "name": "Line items sum to total",
                    "status": "warn",
                    "message": "Could not compare — check amounts manually"
                })

    # 8. PO reference
    po_ref = parsed.get("po_ref")
    checks.append({
        "name": "PO reference",
        "status": "pass" if po_ref else "warn",
        "message": po_ref or "No PO reference found"
    })

    # 9. Vendor ID configured
    vendor_id = parsed.get("vendor_id", "")
    placeholder_ids = {"SANMAR", "ADIDAS", "WELLINGTON", ""}
    checks.append({
        "name": "Vendor ID configured",
        "status": "warn" if vendor_id in placeholder_ids else "pass",
        "message": f"'{vendor_id}'" + (" — update recipes/{}.yaml".format(parsed.get("vendor_key")) if vendor_id in placeholder_ids else "")
    })

    any_fail = any(c["status"] == "fail" for c in checks)
    return {"valid": not any_fail, "checks": checks}


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/invoices")
def api_invoices():
    queue    = request.args.get("queue", "invoices")
    directory = REVIEW_DIR if queue == "review" else INVOICES_DIR
    return jsonify(get_invoice_list(directory))


@app.route("/api/parse", methods=["POST"])
def api_parse():
    data     = request.json
    filename = data.get("filename")
    queue    = data.get("queue", "invoices")
    directory = REVIEW_DIR if queue == "review" else INVOICES_DIR
    pdf_path = directory / filename

    if not pdf_path.exists():
        return jsonify({"error": f"File not found: {filename}"}), 404

    try:
        parsed = parse_invoice(str(pdf_path))
        validation = validate_parsed(parsed)
        # Trim recipe to only what the UI needs
        recipe = parsed.pop("recipe", {})
        parsed["recipe"] = {
            "vendor_name":       recipe.get("vendor_name", ""),
            "terms":             recipe.get("terms", ""),
            "coding_key_fields": recipe.get("coding_key_fields", []),
        }
        return jsonify({"parsed": parsed, "validation": validation})
    except Exception as e:
        logging.error(f"Parse error for {filename}: {traceback.format_exc()}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/push", methods=["POST"])
def api_push():
    data      = request.json
    filename  = data.get("filename")
    dry_run   = data.get("dry_run", False)
    queue     = data.get("queue", "invoices")
    overrides = data.get("overrides", {})   # any field edits from the UI
    directory = REVIEW_DIR if queue == "review" else INVOICES_DIR
    pdf_path  = directory / filename

    if not pdf_path.exists():
        return jsonify({"error": f"File not found: {filename}"}), 404

    try:
        parsed = parse_invoice(str(pdf_path))

        # Apply any manual overrides from the UI
        if overrides:
            for key, val in overrides.items():
                if key in parsed["header"]:
                    parsed["header"][key] = val
                elif key == "total":
                    parsed["total"] = val
                elif key == "po_ref":
                    parsed["po_ref"] = val
                elif key == "doc_type":
                    parsed["doc_type"] = val
                elif key == "description":
                    parsed["description"] = val

        line_coding = data.get("line_coding", [])
        if line_coding:
            key_fields = parsed.get("recipe", {}).get("coding_key_fields", [])
            coding_map = {e["key"]: e["gl_account"] for e in line_coding if e.get("gl_account", "").strip()}
            for li in parsed.get("line_items", []):
                li_key = "|".join(str(li.get(f, "")) for f in key_fields)
                if li_key in coding_map:
                    li["gl_account"] = coding_map[li_key]

        result = push_bill(parsed, CONFIG, dry_run=dry_run)

        if not dry_run and result.get("status") not in ("error", "exception") and line_coding:
            save_coding(parsed.get("vendor_key", ""), line_coding)

        log_action("push", {
            "file": filename,
            "dry_run": dry_run,
            "status": result["status"],
            "vendor": parsed.get("vendor_key"),
            "invoice_number": parsed.get("header", {}).get("invoice_number"),
        })
        return jsonify(result)
    except Exception as e:
        logging.error(f"Push error for {filename}: {traceback.format_exc()}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/review", methods=["POST"])
def api_send_to_review():
    data     = request.json
    filename = data.get("filename")
    note     = data.get("note", "")
    src      = INVOICES_DIR / filename
    dst      = REVIEW_DIR / filename

    if not src.exists():
        return jsonify({"error": "File not found"}), 404

    shutil.move(str(src), str(dst))
    log_action("review_queue", {"file": filename, "note": note})
    return jsonify({"status": "moved", "filename": filename})


@app.route("/api/upload", methods=["POST"])
def api_upload():
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    f = request.files["file"]
    if not f.filename.lower().endswith(".pdf"):
        return jsonify({"error": "Only PDF files accepted"}), 400

    dest = INVOICES_DIR / f.filename
    f.save(str(dest))
    log_action("upload", {"file": f.filename})
    return jsonify({"status": "uploaded", "filename": f.filename})


@app.route("/api/payload", methods=["POST"])
def api_payload():
    """Return the raw Acumatica payload for inspection without pushing."""
    data     = request.json
    filename = data.get("filename")
    queue    = data.get("queue", "invoices")
    directory = REVIEW_DIR if queue == "review" else INVOICES_DIR
    pdf_path = directory / filename

    if not pdf_path.exists():
        return jsonify({"error": "File not found"}), 404

    try:
        parsed = parse_invoice(str(pdf_path))
        payload = build_bill_payload(parsed)
        return jsonify({"payload": payload})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/recipes")
def api_recipes():
    recipes = []
    for f in sorted(RECIPES_DIR.glob("*.yaml")):
        import yaml
        with open(f) as fh:
            data = yaml.safe_load(fh)
        recipes.append({
            "key": f.stem,
            "vendor_name": data.get("vendor_name", ""),
            "vendor_id": data.get("vendor_id", ""),
            "coding_mode": data.get("coding_mode", ""),
            "terms": data.get("terms", ""),
            "gl_account": data.get("gl_account", ""),
        })
    return jsonify(recipes)


@app.route("/api/recipes/<key>", methods=["GET", "POST"])
def api_recipe(key):
    import re as _re, yaml as _yaml, traceback as _tb
    print(f"[recipe] {request.method} key={key!r}")
    try:
        if not _re.match(r'^[\w-]+$', key):
            return jsonify({"error": f"Invalid key: {key!r}"}), 400
        path = RECIPES_DIR / f"{key}.yaml"
        print(f"[recipe] path={path} exists={path.exists()}")
        if not path.exists():
            return jsonify({"error": f"File not found: {path}"}), 404

        if request.method == "GET":
            data = _yaml.safe_load(path.read_text(encoding="utf-8"))
            return jsonify({
                "vendor_name": data.get("vendor_name", ""),
                "vendor_id":   data.get("vendor_id", ""),
                "coding_mode": data.get("coding_mode", ""),
                "gl_account":  str(data.get("gl_account", "")),
                "terms":       data.get("terms", ""),
            })

        updates = request.get_json(force=True)
        allowed = {"vendor_name", "vendor_id", "coding_mode", "gl_account", "terms"}
        if not updates or not all(k in allowed for k in updates):
            return jsonify({"error": f"Invalid fields: {list((updates or {}).keys())}"}), 400
        data = _yaml.safe_load(path.read_text(encoding="utf-8"))
        for field, value in updates.items():
            data[field] = value
        path.write_text(_yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False), encoding="utf-8")
        print(f"[recipe] saved {key}")
        return jsonify({"ok": True})

    except Exception as e:
        print(f"[recipe] EXCEPTION:\n{_tb.format_exc()}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/coa", methods=["GET"])
def api_coa_get():
    import json as _json
    path = RECIPES_DIR / "chart_of_accounts.json"
    if not path.exists():
        return jsonify([])
    return jsonify(_json.loads(path.read_text(encoding="utf-8")))


@app.route("/api/coa/upload", methods=["POST"])
def api_coa_upload():
    import json as _json, openpyxl
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "No file uploaded"}), 400
    try:
        wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return jsonify({"error": "Empty workbook"}), 400

        # Find Account and Description columns (case-insensitive)
        header = [str(c).strip().lower() if c else "" for c in rows[0]]
        acct_col = next((i for i, h in enumerate(header) if h == "account"), None)
        desc_col = next((i for i, h in enumerate(header) if h == "description"), None)
        if acct_col is None or desc_col is None:
            return jsonify({"error": f"Could not find 'Account' and 'Description' columns. Found: {[c for c in rows[0] if c]}"}), 400

        entries = []
        for row in rows[1:]:
            acct = str(row[acct_col]).strip() if row[acct_col] is not None else ""
            desc = str(row[desc_col]).strip() if row[desc_col] is not None else ""
            if acct and acct != "None":
                entries.append({"account": acct, "description": desc})

        path = RECIPES_DIR / "chart_of_accounts.json"
        path.write_text(_json.dumps(entries, indent=2), encoding="utf-8")
        return jsonify({"ok": True, "count": len(entries)})
    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "detail": traceback.format_exc()}), 500


@app.route("/api/coding/<vendor_key>", methods=["GET"])
def api_coding_get(vendor_key):
    import re as _re, json as _json
    if not _re.match(r'^[\w-]+$', vendor_key):
        return jsonify({"error": "Invalid vendor"}), 400
    path = RECIPES_DIR / f"{vendor_key}_coding.json"
    if not path.exists():
        return jsonify([])
    try:
        data = _json.loads(path.read_text(encoding="utf-8"))
        return jsonify([{"key": k, "gl_account": v.get("gl_account",""), "labels": v.get("labels",{})} for k, v in data.items()])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/coding/<vendor_key>/delete", methods=["POST"])
def api_coding_delete(vendor_key):
    import re as _re, json as _json
    if not _re.match(r'^[\w-]+$', vendor_key):
        return jsonify({"error": "Invalid vendor"}), 400
    key = (request.get_json(force=True) or {}).get("key")
    if not key:
        return jsonify({"error": "Missing key"}), 400
    path = RECIPES_DIR / f"{vendor_key}_coding.json"
    if not path.exists():
        return jsonify({"ok": True})
    data = _json.loads(path.read_text(encoding="utf-8"))
    data.pop(key, None)
    path.write_text(_json.dumps(data, indent=2), encoding="utf-8")
    return jsonify({"ok": True})


@app.route("/api/logs")
def api_logs():
    log_file = LOGS_DIR / f"{datetime.now().strftime('%Y-%m')}.jsonl"
    entries = []
    if log_file.exists():
        with open(log_file) as f:
            for line in f:
                try:
                    entries.append(json.loads(line))
                except Exception:
                    pass
    return jsonify(list(reversed(entries[-100:])))  # last 100, newest first


@app.route("/pdf/<path:filename>")
def serve_pdf(filename):
    """Serve a PDF for the iframe preview."""
    # Check both directories
    for directory in [INVOICES_DIR, REVIEW_DIR]:
        path = directory / filename
        if path.exists():
            return send_file(str(path), mimetype="application/pdf")
    abort(404)


if __name__ == "__main__":
    print("\n  AP Import GUI")
    print("  ─────────────────────────────")
    print("  http://localhost:5050\n")
    print("  Registered routes:")
    for rule in app.url_map.iter_rules():
        print(f"    {sorted(rule.methods)} {rule}")
    print()
    app.run(debug=True, port=5050)
