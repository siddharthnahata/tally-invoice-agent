"""Excel report + audit log for a session (`tia report --session S`).

Read-only on the shared state. Writes to <TIA_HOME>/out/<session>/:
  <S>_report_<stamp>.xlsx   Summary, Invoices (+ Firm Check columns), Line Items, Changes,
                            Overrides, Firm Profile
  <S>_audit_<stamp>.jsonl   every event of the session, one JSON object per line, each with
                            the firm-profile hash (the events table is append-only)

Amounts are written as Decimal (never float) with a 2-dp number format. Text that came from
a scan is written as text: a value starting with "=" is never stored as a formula.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from . import money

AMOUNTS = ("taxable_total", "cgst", "sgst", "igst", "cess", "round_off", "total")
FIRM_CHECKS = ("Buyer GSTIN", "Buyer name", "Buyer state", "Supply type", "Own sales bill", "Financial year",
               "Books", "Current period", "Consignee", "Place of supply", "Seller registration")
SYMBOL = {"ok": "✓", "fail": "✗", "warn": "!", "na": "–"}
NOT_PRINTED = {"derived", "inferred", "layout_guess", "template"}
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_ACCEPTED = re.compile(r"^(agent_vision|ai_suggestion|system_suggestion)_(\d+)_accepted$")
HOW = {"agent_vision": "accepted AI scan reading", "ai_suggestion": "accepted AI suggestion",
       "system_suggestion": "accepted system suggestion"}


class ReportError(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


def out_dir(session: str) -> Path:
    from .tally.client import home
    return home() / "out" / session


# ---------------------------------------------------------------- value helpers

def amount(v):
    if v in (None, ""):
        return None
    return money.from_paise(money.to_paise(v))


def as_date(v):
    if isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        try:
            return date.fromisoformat(v)
        except ValueError:
            return v
    return v


def text(v):
    if v is None:
        return None
    if isinstance(v, (list, dict)):
        v = json.dumps(v, ensure_ascii=False)
    return _ILLEGAL.sub("", str(v))


def how_changed(source: str | None) -> str:
    m = _ACCEPTED.match(source or "")
    if m:
        return f"{HOW[m.group(1)]} #{m.group(2)}"
    return "typed in the dashboard" if source == "user" else (source or "")


# ---------------------------------------------------------------- data

def collect(st) -> dict:
    bills = st.bills()
    events = st.events(limit=10 ** 7)
    approved_ev, rejected_ev = {}, {}
    for e in events:
        if e["action"] == "approved":
            approved_ev[e["bill_id"]] = e
        elif e["action"] == "rejected":
            rejected_ev[e["bill_id"]] = e
    return {"bills": bills, "events": events, "approved": approved_ev, "rejected": rejected_ev,
            "overview": st.overview()}


def open_flags(b: dict, severity: str) -> list[str]:
    ov = b.get("overrides") or {}
    return [f["code"] for f in b.get("flags", []) if f.get("severity") == severity and f["code"] not in ov]


def invoice_row(b: dict, data: dict) -> dict:
    src = b.get("field_sources") or {}
    seller, buyer = b.get("seller") or {}, b.get("buyer") or {}
    fc = {r["check"]: r for r in b.get("firm_check") or []}
    ap, rj = data["approved"].get(b["id"]), data["rejected"].get(b["id"])
    posting = b.get("posting") or {}
    row = {
        "Bill": b["id"], "Pages": ", ".join(str(p) for p in b.get("pages", [])), "Status": b["status"],
        "Triage": b.get("triage") if b["status"] == "review" else None,
        "Seller name": seller.get("name"), "Seller GSTIN": seller.get("gstin"),
        "Invoice no": b.get("invoice_no"), "Invoice date": as_date(b.get("invoice_date")),
        "Buyer name": buyer.get("name"), "Buyer GSTIN": buyer.get("gstin"),
        "Place of supply": b.get("place_of_supply"), "IRN": b.get("irn"),
        **{lbl: amount(b.get(k)) for k, lbl in zip(AMOUNTS, ("Taxable", "CGST", "SGST", "IGST", "Cess",
                                                              "Round off", "Total"))},
        "Not printed (derived/inferred)": ", ".join(sorted(k for k, v in src.items() if v in NOT_PRINTED)),
        "Changed in review": ", ".join(sorted(k for k, v in src.items() if v == "user" or _ACCEPTED.match(v or ""))),
        "Duplicate of": b.get("duplicate_of"),
        "Possible duplicate with": ", ".join(b.get("conflict_with") or []),
        "Blockers (open)": ", ".join(open_flags(b, "block")),
        "Warnings (open)": ", ".join(open_flags(b, "warn")),
        "Overridden": ", ".join(sorted((b.get("overrides") or {}).keys())),
    }
    for name in FIRM_CHECKS:
        r = fc.get(name)
        row[f"FC {name}"] = SYMBOL.get(r["result"], r["result"]) if r else None
    row["Firm Check notes"] = "; ".join(f"{r['check']}: {r['detail']}" for r in b.get("firm_check") or []
                                        if r["result"] in ("fail", "warn"))
    row["Approved at"] = ap["ts"] if ap and b["status"] in ("approved", "posted") else None
    row["Review note"] = ((ap or {}).get("payload") or {}).get("note") if b["status"] in ("approved", "posted") \
        else ((rj or {}).get("payload") or {}).get("note") if b["status"] == "rejected" else None
    row["Posted to Tally"] = posting.get("voucher") or posting.get("at") or ("posted" if b["status"] == "posted"
                                                                             else "not posted")
    return row


def change_rows(data: dict) -> list[dict]:
    by_id = {b["id"]: b for b in data["bills"]}
    out = []
    for e in data["events"]:
        if e["action"] not in ("edited", "suggestion_accepted"):
            continue
        p = e.get("payload") or {}
        b = by_id.get(e["bill_id"], {})
        how = "typed in the dashboard" if e["action"] == "edited" else \
            how_changed((b.get("field_sources") or {}).get(p.get("field"))) or "accepted suggestion"
        if e["action"] == "suggestion_accepted" and p.get("suggestion"):
            how = re.sub(r"#\d+$", "", how).strip() + f" #{p['suggestion']}"
        out.append({"When": e["ts"], "Bill": e["bill_id"], "Invoice no": b.get("invoice_no"),
                    "Seller": (b.get("seller") or {}).get("name"), "Field": p.get("field"),
                    "Old value": p.get("old"), "New value": p.get("new"), "How": how,
                    "Reason / note": p.get("reason") or p.get("note"),
                    "Flags resolved": ", ".join(p.get("resolved_flags") or [])})
    return out


def override_rows(data: dict) -> list[dict]:
    by_id = {b["id"]: b for b in data["bills"]}
    out = []
    for e in data["events"]:
        if e["action"] != "override":
            continue
        p = e.get("payload") or {}
        b = by_id.get(e["bill_id"], {})
        f = next((x for x in b.get("flags", []) if x["code"] == p.get("code")), None)
        out.append({"When": e["ts"], "Bill": e["bill_id"], "Invoice no": b.get("invoice_no"),
                    "Seller": (b.get("seller") or {}).get("name"), "Flag": p.get("code"),
                    "Severity": f.get("severity") if f else None,
                    "What the check said": f.get("msg") if f else "(no longer raised)",
                    "Why overridden (user's note)": p.get("note"), "By": e["actor"],
                    "Bill status now": b.get("status")})
    return out


def item_rows(data: dict) -> list[dict]:
    out = []
    for b in data["bills"]:
        common = {"Bill": b["id"], "Status": b["status"], "Invoice no": b.get("invoice_no"),
                  "Seller": (b.get("seller") or {}).get("name")}
        for i, it in enumerate(b.get("items") or [], 1):
            s = it.get("sources") or {}
            out.append({**common, "Line": i, "Kind": "item", "Description": it.get("desc"), "HSN": it.get("hsn"),
                        "Qty": amount_q(it.get("qty")), "Unit": it.get("unit"), "Rate": amount(it.get("rate")),
                        "Discount": it.get("discount"), "Taxable": amount(it.get("taxable")),
                        "GST %": it.get("gst_rate"),
                        "Rate source": s.get("rate"), "Qty source": s.get("qty")})
        for j, c in enumerate(b.get("charges") or [], 1):
            out.append({**common, "Line": f"C{j}", "Kind": "charge", "Description": c.get("desc"),
                        "HSN": c.get("hsn"), "Qty": None, "Unit": None, "Rate": None, "Discount": None,
                        "Taxable": amount(c.get("amount")), "GST %": c.get("gst_rate"),
                        "Rate source": None, "Qty source": None})
    return out


def amount_q(v):
    if v in (None, ""):
        return None
    return money.dec(v)  # refuses floats


def profile_rows(st) -> list[dict]:
    p = st.profile or {"fields": {}}
    rows = [{"Field": k, "Value": v.get("value"), "Source": v.get("source")} for k, v in p["fields"].items()]
    rows.append({"Field": "locked_at", "Value": p.get("locked_at"), "Source": "session"})
    rows.append({"Field": "profile hash (in every log line)", "Value": st.profile_hash, "Source": "session"})
    return rows


def summary_rows(st, data: dict, files: dict) -> list[tuple[str, object]]:
    bills, ov = data["bills"], data["overview"]
    firm = (st.profile or {}).get("fields", {})

    def tot(status, key="total"):
        return amount(money.fmt(sum(money.to_paise(b[key]) for b in bills
                                    if b["status"] == status and b.get(key) not in (None, ""))))
    rows: list[tuple[str, object]] = [
        ("Company", (firm.get("company_name") or {}).get("value")),
        ("GSTIN", (firm.get("gstin") or {}).get("value")),
        ("Session", st.session), ("Firm profile hash", st.profile_hash),
        ("Report generated", datetime.now().isoformat(timespec="seconds")),
        ("", None),
        ("Bills", len(bills)),
    ]
    for s in ("posted", "approved", "review", "rejected", "skipped"):
        rows.append((f"  {s}", ov["by_status"].get(s, 0)))
    rows += [("", None), ("Still in review, by triage (a sorting aid, not an approval)", None)]
    for t, n in ov["by_triage"].items():
        rows.append((f"  {t}", n))
    rows += [("", None),
             ("Total of approved bills", tot("approved")), ("Total of posted bills", tot("posted")),
             ("Taxable of approved bills", tot("approved", "taxable_total")),
             ("", None),
             ("Skipped (duplicates)", ", ".join(f"{b['id']} = {b.get('duplicate_of')}" for b in bills
                                                if b["status"] == "skipped") or "none"),
             ("Rejected", ", ".join(b["id"] for b in bills if b["status"] == "rejected") or "none"),
             ("Fields changed in review", len(change_rows(data))),
             ("Checks overridden", len(override_rows(data))),
             ("Pending suggestions", ov["pending_suggestions"]),
             ("", None),
             ("Audit log", files["audit"]),
             ("Last Tally checks", ", ".join(f"{k} {v['at']} {'ok' if v['ok'] else 'FAILED'}"
                                             for k, v in ov["checks"].items()) or "none")]
    return rows


# ---------------------------------------------------------------- workbook

def _write_table(ws, rows: list[dict], *, money_cols=(), date_cols=(), qty_cols=(), widths=None,
                 empty="(none)"):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    if not rows:
        ws.append([empty])
        return
    hdr = list(rows[0].keys())
    ws.append(hdr)
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="DDE4EE")
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        ws.append([_cell_value(r.get(h)) for h in hdr])
    for i, h in enumerate(hdr, 1):
        col = get_column_letter(i)
        for cell in ws[col][1:]:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"  # scan text is never a formula
            if h in money_cols:
                cell.number_format = "#,##0.00"
            elif h in qty_cols:
                cell.number_format = "#,##0.000"
            elif h in date_cols and isinstance(cell.value, (date, datetime)):
                cell.number_format = "DD-MM-YYYY"
        w = (widths or {}).get(h) or min(45, max(len(h), *(len(str(c.value or "")) for c in ws[col][1:])) + 2)
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions


def _cell_value(v):
    if isinstance(v, float):  # cannot happen for money; guard anyway
        raise ReportError("FLOAT_IN_REPORT", f"float value {v!r} reached the report")
    if isinstance(v, (Decimal, int, date, datetime)) or v is None:
        return v
    return text(v)


def build(st, xlsx: Path, audit: Path) -> dict:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:  # pragma: no cover
        raise ReportError("OPENPYXL_MISSING", "pip install openpyxl") from None
    data = collect(st)
    files = {"xlsx": str(xlsx), "audit": str(audit)}
    wb = Workbook()

    ws = wb.active
    ws.title = "Summary"
    for k, v in summary_rows(st, data, files):
        ws.append([k, _cell_value(v)])
        if isinstance(v, Decimal):
            ws.cell(ws.max_row, 2).number_format = "#,##0.00"
    ws["A1"].font = Font(bold=True)
    ws.column_dimensions["A"].width = 58
    ws.column_dimensions["B"].width = 70

    inv = [invoice_row(b, data) for b in data["bills"]]
    ws = wb.create_sheet("Invoices")
    _write_table(ws, inv, money_cols=("Taxable", "CGST", "SGST", "IGST", "Cess", "Round off", "Total"),
                 date_cols=("Invoice date",), widths={f"FC {n}": 6 for n in FIRM_CHECKS})
    fills = {"approved": "E2F0D9", "posted": "C6E0B4", "rejected": "EDEDED", "skipped": "EDEDED",
             "blocked": "F8CBAD", "needs_review": "FFF2CC"}
    hdr = [c.value for c in ws[1]]
    for row in ws.iter_rows(min_row=2):
        r = dict(zip(hdr, (c.value for c in row)))
        key = r.get("Status") if r.get("Status") != "review" else r.get("Triage")
        if key in fills:
            for c in row[:4]:
                c.fill = PatternFill("solid", fgColor=fills[key])
    for col, h in enumerate(hdr, 1):
        if str(h).startswith("FC "):
            ws.cell(1, col).alignment = Alignment(text_rotation=90, vertical="bottom")
            for r in range(2, ws.max_row + 1):
                if ws.cell(r, col).value == "✗":
                    ws.cell(r, col).font = Font(color="C00000", bold=True)

    _write_table(wb.create_sheet("Line Items"), item_rows(data), money_cols=("Rate", "Taxable"),
                 qty_cols=("Qty",))
    _write_table(wb.create_sheet("Changes"), change_rows(data), empty="no field was changed in review")
    _write_table(wb.create_sheet("Overrides"), override_rows(data), empty="no check was overridden")
    _write_table(wb.create_sheet("Firm Profile"), profile_rows(st))

    xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(xlsx)
    with audit.open("w", encoding="utf-8") as fh:
        for e in data["events"]:
            fh.write(json.dumps({k: e.get(k) for k in ("id", "ts", "actor", "bill_id", "action", "payload",
                                                        "profile_hash")}, ensure_ascii=False) + "\n")
    ov = data["overview"]
    return {"xlsx": str(xlsx), "audit_log": str(audit), "bills": len(data["bills"]), "by_status": ov["by_status"],
            "changes": len(change_rows(data)), "overrides": len(override_rows(data)), "events": len(data["events"])}


def run(session: str, out: Path | None = None) -> dict:
    from .state import State
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    d = Path(out) if out else out_dir(session)
    with State(session) as st:
        return build(st, d / f"{session}_report_{stamp}.xlsx", d / f"{session}_audit_{stamp}.jsonl")
