"""Step 3b: the agent's reading queue.

`tia review queue --session S` lists the bills a human-or-agent reading of the scan would
help: blocked first, then needs_review (auto_ok, skipped, decided and posted bills are left
out). For each bill: the page images, the current values with their sources, and the exact
fields that are missing, flagged or not confirmed by a second reading.

The agent reads the page image(s) itself and writes ONE suggestion per field:
    tia state suggest --session S --bill ID --field F --value V --source agent_vision --reason "..."
Suggestions never approve and never change a bill or its status. Validation re-runs only
when the user accepts a suggestion in the dashboard. In an --offline session no vision
reading is allowed (scans must not leave the machine); `vision_allowed` says so and
`state suggest --source agent_vision` refuses.
"""
from __future__ import annotations

from typing import Any

from .session import session_dir
from .state import State

# which field a flag asks the reader to look at
FLAG_FIELDS: dict[str, list[str]] = {
    "MISSING_INVOICE_NO": ["invoice_no"], "INVOICE_NO_NOT_READ": ["invoice_no"],
    "INVOICE_NO_AMBIGUOUS": ["invoice_no"],
    "MISSING_INVOICE_DATE": ["invoice_date"], "INVOICE_DATE_NOT_READ": ["invoice_date"],
    "INVOICE_DATE_AMBIGUOUS": ["invoice_date"], "FUTURE_DATE": ["invoice_date"], "OUTSIDE_FY": ["invoice_date"],
    "BEFORE_BOOKS": ["invoice_date"],
    "MISSING_TAXABLE_TOTAL": ["taxable_total", "items"], "MISSING_TOTAL": ["total"],
    "TAX_NOT_READ": ["cgst", "sgst", "igst"], "AMOUNTS_NOT_FOUND": ["taxable_total", "cgst", "sgst", "total"],
    "BILL_ARITH_ERROR": ["taxable_total", "cgst", "sgst", "igst", "round_off", "total"],
    "WORDS_MISMATCH": ["total"], "ROUND_OFF_MISMATCH": ["round_off"], "CGST_SGST_DIFFER": ["cgst", "sgst"],
    "QTY_RATE_MISMATCH": ["items"], "QTY_RATE_UNCONFIRMED": ["items"],
    "MISSING_SELLER_GSTIN": ["seller.gstin"], "SELLER_GSTIN_INVALID": ["seller.gstin"],
    "SELLER_GSTIN_UNREADABLE": ["seller.gstin"], "SELLER_FROM_LAYOUT": ["seller.gstin", "seller.name"],
    "SELLER_PAN_HOLDER_TYPE": ["seller.gstin"],
    "BUYER_GSTIN_UNREADABLE": ["buyer.gstin"], "BUYER_GSTIN_INVALID": ["buyer.gstin"],
    "BUYER_GSTIN_DOUBTFUL": ["buyer.gstin"], "BUYER_GSTIN_OCR_DISAGREE": ["buyer.gstin"],
    "BUYER_NOT_FIRM": ["buyer.gstin"], "BUYER_PAN_HOLDER_TYPE": ["buyer.gstin"],
    "BUYER_NAME_MISMATCH": ["buyer.name"], "CONSIGNEE_OTHER": ["consignee.gstin"],
    "ITEMS_SUM_MISMATCH": ["items", "charges", "taxable_total"],
    "BUYER_GSTIN_WAS_SELLER": ["buyer.gstin"], "BUYER_GSTIN_IS_SELLER": ["buyer.gstin"],
    "POSSIBLE_DUPLICATE_CONFLICT": ["invoice_no", "taxable_total", "total"],
}
UNCONFIRMED_FIELDS = {"tax_in_words": ["cgst", "sgst"], "taxable_total": ["taxable_total", "items"]}
CORE = ("invoice_no", "invoice_date", "seller.gstin", "buyer.gstin", "taxable_total", "cgst", "sgst", "igst",
        "round_off", "total")


def _get(b: dict, field: str) -> Any:
    if "." in field:
        role, sub = field.split(".")
        return (b.get(role) or {}).get(sub)
    return b.get(field)


def needs(b: dict) -> list[dict]:
    """[{field, why}] in reading order; one entry per field, reasons joined."""
    why: dict[str, list[str]] = {}
    ov = b.get("overrides") or {}
    for f in b.get("flags", []):
        if f.get("severity") in ("warn", "block") and f["code"] not in ov:
            for field in FLAG_FIELDS.get(f["code"]) or ([f["field"]] if f.get("field") else []):
                why.setdefault(field, []).append(f["code"])
    if any(f["code"] == "HANDWRITTEN" for f in b.get("flags", [])):
        for field in CORE:
            why.setdefault(field, []).append("HANDWRITTEN")
    from .layout import agreed_now
    by_layout = agreed_now(b)   # read the same at the supplier's saved positions: the AI checks flagged fields only
    for r in b.get("triage_reasons") or []:
        if r.startswith("unconfirmed:"):
            k = r.split(":", 1)[1]
            if k in by_layout:
                continue
            for field in UNCONFIRMED_FIELDS.get(k, [k]):
                why.setdefault(field, []).append("not confirmed by a second reading")
    for field in ("invoice_no", "invoice_date", "taxable_total", "total", "seller.gstin", "buyer.gstin"):
        if _get(b, field) in (None, ""):
            why.setdefault(field, []).append("not read")
    items = b.get("items") or []
    if not items or any(not (i.get("qty") and i.get("rate")) for i in items):
        if "items" in why or not items:
            why.setdefault("items", []).append("line items missing or incomplete")
    order = list(CORE) + ["items", "seller.name", "buyer.name", "consignee.gstin"]
    return [{"field": k, "why": sorted(set(why[k]))} for k in sorted(why, key=lambda k: order.index(k)
                                                                        if k in order else 99)]


def queue(st: State, limit: int = 50) -> dict:
    sdir = session_dir(st.session)
    pending = st.suggestions(status="pending")
    out = []
    for b in st.bills():
        if b["status"] != "review" or b.get("triage") == "auto_ok":
            continue
        n = needs(b)
        if not n:
            continue
        srcs = b.get("field_sources") or {}
        out.append({
            "bill": b["id"], "triage": b.get("triage") or "not_validated", "pages": b.get("pages"),
            "page_images": [str(sdir / p) for p in b.get("page_images") or []],
            "seller": (b.get("seller") or {}).get("name"),
            "current": {f: {"value": _get(b, f), "source": srcs.get(f)} for f in CORE},
            "items": b.get("items") or [],
            "need": n,
            "pending_suggestions": sorted({s["field"] for s in pending if s["bill_id"] == b["id"]}),
            "flags": [f["code"] for f in b.get("flags", []) if f.get("severity") in ("warn", "block")],
        })
    rank = {"blocked": 0, "needs_review": 1}
    out.sort(key=lambda x: (rank.get(x["triage"], 2), x["bill"]))
    by: dict[str, int] = {}
    for x in out:
        by[x["triage"]] = by.get(x["triage"], 0) + 1
    vision = not st.offline()
    return {
        "session": st.session, "vision_allowed": vision,
        "why_not": None if vision else "session extracted with --offline: scans must not leave this machine",
        "count": len(out), "by_triage": by, "bills": out[:limit],
        "how": ("read each page image; for every field in 'need' that you can read, run ONE "
                "`tia state suggest --session S --bill ID --field F --value V --source agent_vision "
                "--reason \"...\"` (items: JSON list of {desc,hsn,qty,unit,rate,discount,taxable,gst_rate}; "
                "charges such as freight/cartage: JSON list of {desc,hsn,amount,gst_rate}, not items). "
                "Run `tia gstin check` on every GSTIN you read; if it fails, look again, and if a unique "
                "repair exists and the scan allows it, suggest that and say so. "
                "Say in the reason what you saw (handwritten, faded, read as ...). Skip a field you cannot "
                "read and report it; never guess. Suggestions do not approve anything.")
        if vision else "no vision reading in this session; the user enters values in the dashboard",
    }
