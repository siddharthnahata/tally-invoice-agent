"""Route a page to a parser: QR fields first, then a seller-specific template, else generic.

Seller templates name a real supplier (GSTIN, name), so they are the user's data, not code:
they live in `state/templates.json` (gitignored, see docs/templates.example.json). A template
fills the seller GSTIN and name, so a wrong one stamps a wrong seller on every bill it routes.
"""
from __future__ import annotations

import json
from dataclasses import fields as dc_fields

from .. import gstin as G
from .. import money
from ..ocr import Word
from . import generic, tally_einvoice
from .tally_einvoice import Template

TEMPLATES: dict[str, Template] = {}   # built-in: none. Tests register synthetic ones here.
_cache: dict = {"key": None, "value": {}}


class TemplateError(ValueError):
    pass


def templates_path():
    from ..tally.client import home
    return home() / "state" / "templates.json"


def template_from_dict(d: dict) -> Template:
    known = {f.name for f in dc_fields(Template)}
    bad = set(d) - known
    if bad:
        raise TemplateError(f"unknown template keys {sorted(bad)}")
    d = dict(d)
    for k in ("qty_range", "rate_range", "taxable_range", "name_markers", "layout_markers"):
        if k in d:
            d[k] = tuple(d[k])
    d["seller_gstin"] = G.normalize(d.get("seller_gstin") or "")
    if not G.is_valid(d["seller_gstin"]):
        raise TemplateError(f"template {d.get('name')!r}: seller_gstin {d['seller_gstin']!r} is not a valid GSTIN")
    return Template(**d)


def load_local() -> dict[str, Template]:
    p = templates_path()
    try:
        st = p.stat()
    except FileNotFoundError:
        return {}
    key = (str(p), st.st_mtime_ns, st.st_size)
    if _cache["key"] != key:
        raw = json.loads(p.read_text("utf-8"))
        ts = [template_from_dict(d) for d in (raw.get("templates", []) if isinstance(raw, dict) else raw)]
        _cache.update(key=key, value={t.seller_gstin: t for t in ts})
    return _cache["value"]


def templates() -> dict[str, Template]:
    return {**TEMPLATES, **load_local()}


def route(words: list[Word], qr_fields: dict | None) -> tuple[Template | None, str | None]:
    """(template, how): how = qr | pan | name | layout. 'layout' is a weak guess (flagged)."""
    tpls = templates()
    if qr_fields and qr_fields.get("seller_gstin"):
        t = tpls.get(qr_fields["seller_gstin"])
        return (t, "qr") if t else (None, None)
    squashed = "".join(w.text for w in words).upper().replace(" ", "")
    for g, t in tpls.items():
        if g[2:12] in squashed:
            return t, "pan"
    for t in tpls.values():
        if any(m in squashed for m in t.name_markers):
            return t, "name"
    for t in tpls.values():
        if t.layout_markers and all(m in squashed for m in t.layout_markers):
            return t, "layout"
    return None, None


def parse_page(words: list[Word], qr_fields: dict | None, page_height: float) -> dict:
    base = generic.parse(words, page_height=page_height)
    tpl, how = route(words, qr_fields)
    if tpl and words:
        res = tally_einvoice.parse(words, tpl)
        res["route"] = how
        res["einvoice"] = tpl.einvoice
        if how == "layout":
            res["field_sources"]["seller.name"] = res["field_sources"]["seller.gstin"] = "layout_guess"
            res["flags"].append({"code": "SELLER_FROM_LAYOUT", "severity": "warn",
                                 "msg": f"seller name/GSTIN not readable; layout looks like {tpl.seller_name} "
                                        "(confirm against the scan)"})
        # generic fills what the template does not read (names, place of supply, ...)
        for k, v in base["fields"].items():
            if k in ("seller", "buyer", "consignee"):
                for kk, vv in v.items():
                    res["fields"][k].setdefault(kk, vv)
                    if f"{k}.{kk}" in base["field_sources"]:
                        res["field_sources"].setdefault(f"{k}.{kk}", base["field_sources"][f"{k}.{kk}"])
            elif res["fields"].get(k) in (None, "", []):
                res["fields"][k] = v
                if k in base["field_sources"]:
                    res["field_sources"][k] = base["field_sources"][k]
        res["flags"] += [f for f in base["flags"] if f["code"] in ("HANDWRITTEN", "NO_TEXT")]
    else:
        res = base
    if qr_fields:
        apply_qr(res, qr_fields)
        res["has_totals"] = res["has_totals"] or bool(res["fields"].get("total"))
        res["qr_complete"] = True  # a signed QR describes the whole invoice
    return res


def apply_qr(res: dict, q: dict) -> None:
    """The signed QR beats OCR for every field it carries. Differences are kept as flags."""
    f, src = res["fields"], res["field_sources"]
    pairs = [("seller.gstin", q.get("seller_gstin")), ("buyer.gstin", q.get("buyer_gstin")),
             ("invoice_no", q.get("invoice_no")), ("invoice_date", q.get("invoice_date")),
             ("irn", q.get("irn")), ("total", q.get("total"))]
    for key, val in pairs:
        if not val:
            continue
        if "." in key:
            role, sub = key.split(".")
            old = f.setdefault(role, {}).get(sub)
            f[role][sub] = val
            if sub == "gstin":
                f[role]["state_code"] = val[:2]
        else:
            old = f.get(key)
            f[key] = val
        if old and str(old).replace(" ", "").upper() != str(val).replace(" ", "").upper():
            res["flags"].append({"code": "QR_OCR_DIFFER", "severity": "info",
                                 "msg": f"{key}: QR says {val}, OCR read {old} (QR used)"})
        src[key] = "qr"
        if key == "total" and old and money.to_paise(old) != money.to_paise(val) and f.get("taxable_total"):
            # exact total from the QR: round-off is re-derived from the printed components
            ro = money.round_off(val, f.get("taxable_total"), f.get("cgst"), f.get("sgst"), f.get("igst"),
                                 f.get("cess"))
            f["round_off"], src["round_off"] = ro.amount, "derived"
    filled = {"INVOICE_NO_NOT_READ": f.get("invoice_no"), "INVOICE_DATE_NOT_READ": f.get("invoice_date"),
              "SELLER_GSTIN_UNREADABLE": src.get("seller.gstin") == "qr",
              "BUYER_GSTIN_UNREADABLE": src.get("buyer.gstin") == "qr"}
    res["flags"] = [x for x in res["flags"] if not filled.get(x["code"])]
    f["qr"] = {k: q.get(k) for k in ("doc_type", "item_count", "main_hsn", "irn_date", "total")}
