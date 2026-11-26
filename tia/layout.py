"""Supplier layout memory: where a seller prints its invoice no, date and totals.

Learned once, from the first bill of a seller GSTIN that the user approved after reviewing it on its own
(dashboard, not bulk; no overridden ✗). For each key field the approved value is looked up among the OCR words of
that bill's pages and its position is stored, normalised to the page size, in `state/layouts.json` (local, never
released: it names real suppliers).

On a later extraction, a bill whose seller GSTIN has a layout is read at those positions too. The reading only
ever *compares* or *fills an empty field*:
- same as the parser's value  -> `agreed`: the AI need not re-read that field (review.needs skips it);
- different                   -> LAYOUT_OCR_DIFFER (warn, from validation), the parser's value is kept;
- nothing at the position     -> LAYOUT_FIELD_NOT_FOUND (warn);
- parser found nothing        -> filled with source "layout" and LAYOUT_FILLED (warn).
A layout reading is the same OCR as the parser's, so it is never a second, independent reading: "layout" is not a
printed source for auto_ok, and an agreement never makes a bill auto_ok.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from . import gstin as G
from . import money
from .ocr import Word, line_text, lines
from .parsers.common import norm_invoice_no, num, parse_date, spaced
from .session import session_dir, state_dir

HEADER = ("invoice_no", "invoice_date")
AMOUNTS = ("taxable_total", "cgst", "sgst", "igst", "total")
FIELDS = HEADER + AMOUNTS
KEYWORDS = {"taxable_total": ("TAXABLE", "ASSESS", "SUB"), "cgst": ("CGST", "CENTRAL"), "sgst": ("SGST", "STATE", "UTGST"),
            "igst": ("IGST", "INTEGRATED"), "total": ("TOTAL", "GRAND", "NET", "AMOUNT")}
LABELS = {"invoice_no": "Invoice no", "invoice_date": "Date", "taxable_total": "Taxable value", "cgst": "CGST",
          "sgst": "SGST", "igst": "IGST", "total": "Total"}
TOL_X, TOL_Y = 0.04, 0.025          # how far (share of page width / height) a scan may shift
MIN_FIELDS = 3                      # a layout needs the total and at least two more fields


def path() -> Path:
    return state_dir() / "layouts.json"


def load() -> dict:
    try:
        return json.loads(path().read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _save(data: dict) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def get(gstin: str | None) -> dict | None:
    g = G.normalize(gstin or "")
    return load().get(g) if g else None


# --------------------------------------------------------------------- page words (saved by extract)

def words_path(sdir: Path, page: int) -> Path:
    return sdir / "words" / f"p{page:04d}.json"


def save_words(sdir: Path, page: int, width: int, height: int, words: list[Word]) -> None:
    p = words_path(sdir, page)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"w": width, "h": height, "words": [w.to_json() for w in words]}, ensure_ascii=False),
                 encoding="utf-8")


def load_words(sdir: Path, page: int) -> tuple[int, int, list[Word]] | None:
    try:
        d = json.loads(words_path(sdir, page).read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return d["w"], d["h"], [Word.from_json(v) for v in d["words"]]


# --------------------------------------------------------------------- reading a value from words

def _amount(text: str) -> tuple[str | None, str]:
    """The last amount in an OCR token and the text printed before it in the same token: OCR often returns a
    whole line as one token ('CGST@9%383.22', 'GrandTotal5,024.00')."""
    toks = spaced(text).split()
    for j in range(len(toks) - 1, -1, -1):
        v = num(toks[j])
        if v is not None:
            return money.fmt(money.to_paise(v)), " ".join(toks[:j])
    return None, ""


def _value(field: str, text: str, prefix: str = "") -> str | None:
    t = text.strip()
    if field in AMOUNTS:
        return _amount(t)[0]
    if field == "invoice_date":
        return parse_date(t)
    if prefix and norm_invoice_no(t).startswith(prefix):
        t = norm_invoice_no(t)[len(prefix):]
    t = norm_invoice_no(t).strip(":.#-")
    return t or None


def same(field: str, a, b) -> bool:
    if a in (None, "") or b in (None, ""):
        return False
    if field in AMOUNTS:
        return money.to_paise(a) == money.to_paise(b)
    if field == "invoice_no":
        return norm_invoice_no(str(a)) == norm_invoice_no(str(b))
    return str(a) == str(b)


def _spans(words: list[Word], n: int = 3):
    """Every run of 1..n neighbouring words on one printed line: (text, x0, y0, x1, y1)."""
    for row in lines(words):
        for i in range(len(row)):
            for k in range(1, n + 1):
                part = row[i:i + k]
                if len(part) < k:
                    break
                yield (line_text(part), min(w.x0 for w in part), min(w.y0 for w in part),
                       max(w.x1 for w in part), max(w.y1 for w in part), row, i, k)


def _label(row: list[Word], i: int, field: str = "", text: str = "") -> str:
    inline = _amount(text)[1] if field in AMOUNTS else ""
    return (line_text(row[max(0, i - 4):i]) + " " + inline).strip()[-40:]


def _letters(s: str) -> str:
    return re.sub(r"[^A-Z]", "", (s or "").upper())


def _find(field: str, value, words: list[Word]) -> list[dict]:
    """Places on a page where the approved value is printed."""
    out = []
    target = norm_invoice_no(str(value)) if field == "invoice_no" else None
    for text, x0, y0, x1, y1, row, i, k in _spans(words, 1 if field in AMOUNTS else 3):
        prefix = ""
        if field == "invoice_no":
            t = norm_invoice_no(text)
            if t != target:
                if not (t.endswith(target) and t[-len(target) - 1:-len(target)] in (":", ".", "#", "-")):
                    continue
                prefix = t[:-len(target)]
            ok = True
        else:
            ok = same(field, _value(field, text), value)
        if ok:
            out.append({"box": (x0, y0, x1, y1), "prefix": prefix, "label": _label(row, i, field, text), "words": k})
    return out


def _pick(field: str, cands: list[dict], taken: set) -> dict | None:
    cands = [c for c in cands if c["box"] not in taken]
    if not cands:
        return None
    kw = [c for c in cands if any(k in c["label"].upper() for k in KEYWORDS.get(field, ()))]
    pool = kw or cands
    if field == "cgst":                  # CGST is printed before SGST (left of it, or above it)
        return min(pool, key=lambda c: (c["box"][1] // 10, c["box"][0]))
    if field in AMOUNTS:                 # totals block: the lowest, then the rightmost
        return max(pool, key=lambda c: (c["box"][1], c["box"][0]))
    return min(pool, key=lambda c: (c["box"][1], c["box"][0]))       # header: the first one


# --------------------------------------------------------------------- learn

def learn(session: str, bill: dict) -> dict:
    """Store the layout of an approved bill's seller, if none is stored yet. Never raises for a bad bill."""
    g = G.normalize((bill.get("seller") or {}).get("gstin") or "")
    if not G.is_valid(g):
        return {"learned": False, "why": "seller GSTIN not valid"}
    if g in load():
        return {"learned": False, "why": "a layout is already saved for this supplier", "gstin": g}
    if bill.get("overrides"):
        return {"learned": False, "why": "bill has an overridden ✗: never a layout source"}
    pages = bill.get("pages") or []
    sdir = session_dir(session)
    first, last = (load_words(sdir, pages[0]), load_words(sdir, pages[-1])) if pages else (None, None)
    if not first or not last:
        return {"learned": False, "why": "no OCR words saved for this bill's pages"}
    fields, taken = {}, set()
    for f in FIELDS:
        v = bill.get(f)
        if v in (None, "") or (f in AMOUNTS and money.to_paise(v) == 0):
            continue
        w, h, words = first if f in HEADER else last
        c = _pick(f, _find(f, v, words), taken)
        if c is None:
            continue
        taken.add(c["box"])
        x0, y0, x1, y1 = c["box"]
        fields[f] = {"page": "first" if f in HEADER else "last",
                     "box": [round(x0 / w, 4), round(y0 / h, 4), round(x1 / w, 4), round(y1 / h, 4)],
                     "prefix": c["prefix"], "label": c["label"], "words": c["words"]}
    if "total" not in fields or len(fields) < MIN_FIELDS:
        return {"learned": False, "why": f"only {sorted(fields)} found on the scan (needs total + {MIN_FIELDS - 1})"}
    rec = {"gstin": g, "seller": (bill.get("seller") or {}).get("name"), "fields": fields,
           "learned_at": datetime.now().isoformat(timespec="seconds"), "from_bill": bill["id"],
           "from_invoice_no": bill.get("invoice_no"), "session": session, "pages": len(pages)}
    data = load()
    data[g] = rec
    _save(data)
    return {"learned": True, "gstin": g, "fields": sorted(fields)}


def forget(gstin: str) -> bool:
    data = load()
    g = G.normalize(gstin)
    if g not in data:
        return False
    data.pop(g)
    _save(data)
    return True


# --------------------------------------------------------------------- apply (during extraction)

def read_at(field: str, spec: dict, w: int, h: int, words: list[Word]) -> str | None:
    bx0, by0, bx1, by1 = spec["box"]
    cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
    n, lab = spec.get("words", 1), _letters(spec.get("label"))
    best = None
    for text, x0, y0, x1, y1, row, i, k in _spans(words, n):
        if k != n:                       # as many words as the learned value had
            continue
        dx, dy = abs((x0 + x1) / 2 / w - cx), abs((y0 + y1) / 2 / h - cy)
        if dx > TOL_X or dy > TOL_Y:
            continue
        here = _letters(_label(row, i, field, text))
        if lab and not (here and (lab in here or here in lab)):
            continue                     # learned next to a label: never take a neighbouring row's value
        v = _value(field, text, spec.get("prefix", ""))
        if v is None:
            continue
        key = (0 if here == lab else 1, round(dx + dy, 4))
        if best is None or key < best[0]:
            best = (key, v)
    return best[1] if best else None


def apply(rec: dict, sdir: Path, layouts: dict | None = None) -> dict | None:
    """Read a freshly extracted record at its seller's saved positions (see module doc)."""
    layouts = load() if layouts is None else layouts
    g = G.normalize((rec.get("seller") or {}).get("gstin") or "")
    lay = layouts.get(g) if G.is_valid(g) else None
    pages = rec.get("pages") or []
    if not lay or not pages:
        return None
    first, last = load_words(sdir, pages[0]), load_words(sdir, pages[-1])
    if not first or not last:
        return None
    readings, filled, agreed = {}, [], []
    src = rec.setdefault("field_sources", {})
    for f, spec in lay["fields"].items():
        w, h, words = first if spec["page"] == "first" else last
        r = read_at(f, spec, w, h, words)
        readings[f] = r
        if r is None:
            continue
        if rec.get(f) in (None, ""):
            rec[f] = r
            src[f] = "layout"
            filled.append(f)
        elif same(f, rec[f], r):
            agreed.append(f)
    rec["layout"] = {"gstin": g, "learned_at": lay["learned_at"], "from_bill": lay["from_bill"],
                     "from_session": lay.get("session"), "readings": readings, "filled": filled, "agreed": agreed}
    return rec["layout"]


def apply_all(records: list[dict], sdir: Path) -> int:
    layouts = load()
    return sum(1 for r in records if layouts and apply(r, sdir, layouts))


# --------------------------------------------------------------------- validation + review

def agreed_now(b: dict) -> set[str]:
    """Fields whose current value still equals the layout reading (the parser's own OCR value)."""
    L = b.get("layout") or {}
    src = b.get("field_sources") or {}
    return {f for f, r in (L.get("readings") or {}).items()
            if r is not None and src.get(f) not in ("layout",) and same(f, b.get(f), r)}


def flags(b: dict) -> list[dict]:
    """Validation flags for a layout-read bill (recomputed on every run, so a user's fix clears them)."""
    L = b.get("layout")
    if not L:
        return []
    src = b.get("field_sources") or {}
    out = []
    day = (L.get("learned_at") or "")[:10]
    for f, r in (L.get("readings") or {}).items():
        s, n = src.get(f), LABELS.get(f, f)
        if s in ("user", "ai", "qr"):
            continue                       # a person, the AI's reading of the image or the signed QR decided
        cur = b.get(f)
        if s == "layout":
            out.append((f, "LAYOUT_FILLED", f"{n} {r} was read only where this supplier usually prints it "
                        f"(layout saved {day}): check it against the scan"))
        elif r is None:
            out.append((f, "LAYOUT_FIELD_NOT_FOUND", f"{n}: nothing readable where this supplier usually prints it "
                        f"(layout saved {day}); read elsewhere as {cur or 'nothing'}. Check it against the scan"))
        elif not same(f, cur, r):
            out.append((f, "LAYOUT_OCR_DIFFER", f"{n}: read as {cur or 'nothing'}, but where this supplier usually "
                        f"prints it (layout saved {day}) it reads {r}. Check it against the scan"))
    return [{"code": c, "severity": "warn", "msg": m, "field": f, "src": "validate"} for f, c, m in out]
