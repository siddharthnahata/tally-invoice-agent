"""`tia extract`: pages -> QR -> OCR -> parse -> merge multi-page invoices -> mark duplicates
-> state/<session>/invoices.json (one record per invoice, amounts as strings).

Order of trust: e-invoice QR (exact) > the agent's own reading of the image (vision pass,
recorded later via `tia review answer`) > local OCR + rules.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import gstin as G
from . import money
from .ingest import load_pages, save_png
from .ocr import Word, get_engine
from .parsers.common import flag, norm_invoice_no
from .parsers.registry import parse_page
from .qr import einvoice_fields, read_einvoice_qr
from .session import session_dir

SCHEMA_VERSION = 1
AMOUNT_KEYS = ("taxable_total", "cgst", "sgst", "igst", "cess", "round_off", "total",
               "total_in_words_value", "tax_in_words_value")


class ExtractError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ---------------------------------------------------------------- per page

def _ocr_cached(engine, img, cache_dir: Path) -> list[Word]:
    key = hashlib.sha1(img.tobytes() + str(img.shape).encode() + engine.name.encode()).hexdigest()
    path = cache_dir / f"{key}.json"
    if path.exists():
        return [Word.from_json(v) for v in json.loads(path.read_text("utf-8"))]
    words = engine(img)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([w.to_json() for w in words], ensure_ascii=False), encoding="utf-8")
    return words


def _looks_einvoice(res: dict, words: list[Word]) -> bool:
    if res.get("einvoice"):
        return True
    squashed = "".join(w.text for w in words).upper().replace(" ", "")
    return ("IRN" in squashed and ("ACKNO" in squashed or "ACKDATE" in squashed)) or "E-INVOICE" in squashed


def printed_amounts(words: list[Word]) -> list[str]:
    """Every two-decimal amount OCR saw on the page (tokens and re-spaced lines), as strings.
    Used to prove a value tagged 'ocr' really is on the page (provenance check)."""
    from .ocr import line_text, lines
    from .parsers.common import amounts_in, num, spaced
    seen = {money.fmt(money.to_paise(v)) for w in words for v in [num(w.text)] if v is not None}
    for row in lines(words):
        seen |= {money.fmt(money.to_paise(v)) for v in amounts_in(spaced(line_text(row)))}
    return sorted(seen | {money.fmt(-money.to_paise(x)) for x in seen})


def process_page(page, engine, sdir: Path) -> dict:
    img_path = save_png(page.image, sdir / "pages" / f"p{page.index:04d}.png")
    qr = read_einvoice_qr(page.image)
    qf = einvoice_fields(qr.payload) if qr.payload else None
    words = _ocr_cached(engine, page.image, sdir / "ocr_cache")
    from .layout import save_words
    save_words(sdir, page.index, page.width, page.height, words)   # for the supplier layout memory
    res = parse_page(words, qf, page_height=page.height)
    res["printed_amounts"] = printed_amounts(words)
    res["digit_tokens"] = sorted({d for w in words for d in [re.sub(r"\D", "", w.text)] if 5 <= len(d) <= 12})
    if qr.status == "unreadable":
        res["flags"].append(flag("QR_UNREADABLE", "info", qr.message))
    elif qr.status != "decoded" and _looks_einvoice(res, words):
        res["flags"].append(flag("QR_UNREADABLE", "info",
                                 f"e-invoice QR not readable on this scan ({page.width} px wide"
                                 + (f", ~{page.dpi:.0f} dpi" if page.dpi else "") + "). "
                                 "Rescan this bill at 300 DPI to read the signed QR (IRN, totals) exactly."))
    if qr.status == "decoded" and qf and qf.get("doc_type") not in (None, "INV"):
        res["flags"].append(flag("NOT_AN_INVOICE", "warn", f"e-invoice document type is {qf['doc_type']}"))
    res.update(page=page.index, source_file=page.source, page_no=page.page_no,
               image=str(img_path.relative_to(sdir)), method=page.method, dpi=page.dpi,
               qr={"status": qr.status, "px_per_module": qr.px_per_module, "message": qr.message})
    res.pop("gstin_candidates", None)
    return res


# ---------------------------------------------------------------- merge

def _key(p: dict) -> tuple | None:
    f = p["fields"]
    s, n = (f.get("seller") or {}).get("gstin"), norm_invoice_no(f.get("invoice_no"))
    return (s, n) if s and n else None


def _is_continuation(p: dict) -> bool:
    m = p.get("page_marker") or {}
    return bool(m.get("n") and m["n"] > 1)


def _order(p: dict) -> tuple:
    m = p.get("page_marker") or {}
    return (m.get("n") or (1 if not _is_continuation(p) else 99), p["page"])


def _amounts(p: dict) -> tuple:
    f = p.get("fields", p)
    return (f.get("taxable_total"), f.get("total"))


def _same_amounts(a: dict, b: dict) -> bool:
    ta, tb = _amounts(a), _amounts(b)
    return all(ta) and ta == tb


def _both_qr(a: dict, b: dict) -> bool:
    return all((p.get("field_sources") or {}).get("invoice_no") == "qr" for p in (a, b))


def group_pages(pages: list[dict]) -> list[dict]:
    """Return documents: {"pages": [...ordered page results], "duplicate_pages": [...], "notes": [...]}"""
    docs: list[dict] = []
    by_key: dict[tuple, list[dict]] = {}
    loose: list[dict] = []
    for p in pages:
        k = _key(p)
        (by_key.setdefault(k, []) if k else loose).append(p)

    for k, group in by_key.items():
        starts = [p for p in group if not _is_continuation(p)]
        conts = [p for p in group if _is_continuation(p)]
        if not starts:
            starts, conts = [conts[0]], conts[1:]
        # several unmarked start pages: one without totals + one with totals = one 2-page invoice;
        # two complete pages = the same invoice twice (duplicate).
        same_irn = len({(p["fields"].get("irn") or "").lower() for p in starts} - {""}) == 1 and             all(p["fields"].get("irn") for p in starts)
        if len(starts) > 1 and not conts and not same_irn and not any(p.get("qr_complete") for p in starts):
            with_totals = [p for p in starts if p["has_totals"]]
            without = [p for p in starts if not p["has_totals"]]
            if len(with_totals) <= 1 and without:
                docs.append({"pages": sorted(without, key=lambda p: p["page"]) + with_totals,
                             "notes": ["pages joined: same seller and invoice no, only one carries totals"]})
                continue
        first, *dups = starts
        docs.append({"pages": sorted([first] + conts, key=_order), "notes": []})
        for d in dups:
            if _same_amounts(first, d) or _both_qr(first, d):
                docs.append({"pages": [d], "notes": [], "duplicate_of_page": first["page"]})
            else:  # same invoice no read on two different bills: one number is misread
                docs.append({"pages": [d], "notes": [], "conflict_with_page": first["page"]})

    loose_done: set[int] = set()
    for p in sorted(loose, key=lambda q: not _is_continuation(q)):  # continuations first
        if p["page"] in loose_done:
            continue
        if _is_continuation(p):
            seller = (p["fields"].get("seller") or {}).get("gstin")
            target = next((d for d in docs if seller and (d["pages"][0]["fields"].get("seller") or {}).get("gstin")
                           == seller and (d["pages"][0].get("page_marker") or {}).get("of")), None)
            if target:
                target["pages"] = sorted(target["pages"] + [p], key=_order)
                target["notes"].append(f"page {p['page']} attached by seller + 'page {p['page_marker']['n']}' marker")
                continue
            # a page-2 marker with no seller/invoice no: join it to the ONE document that says
            # "continued" and has no totals yet (sellers must not conflict). Several = ambiguous: leave alone.
            open_docs = [d for d in docs + [{"pages": [q], "notes": [], "_loose": True} for q in loose if q is not p]
                         if (d["pages"][-1].get("page_marker") or {}).get("continued")
                         and not any(x["has_totals"] for x in d["pages"])
                         and (not seller or (d["pages"][0]["fields"].get("seller") or {}).get("gstin") in (None, seller))]
            if len(open_docs) == 1 and p["has_totals"]:
                t = open_docs[0]
                if t.get("_loose"):  # the open page is itself loose: make it a document now
                    t.pop("_loose")
                    docs.append(t)
                    loose_done.add(t["pages"][0]["page"])
                t["pages"] = sorted(t["pages"] + [p], key=_order)
                t["notes"].append(f"page {p['page']} ('page {p['page_marker']['n']}', totals) joined to page "
                                  f"{t['pages'][0]['page']} ('continued', no totals)")
                loose_done.add(p["page"])
                continue
        if p["page"] in loose_done:
            continue
        docs.append({"pages": [p], "notes": []})
        loose_done.add(p["page"])
    docs.sort(key=lambda d: min(p["page"] for p in d["pages"]))
    return docs


def merge_document(doc: dict) -> dict:
    pages = doc["pages"]
    base = json.loads(json.dumps(pages[0]))  # deep copy
    f, src = base["fields"], base["field_sources"]
    flags = [dict(x, page=pages[0]["page"]) for x in base["flags"]]
    for p in pages[1:]:
        pf = p["fields"]
        for role in ("seller", "buyer", "consignee"):
            for kk, vv in (pf.get(role) or {}).items():
                f.setdefault(role, {}).setdefault(kk, vv)
        for k, v in pf.items():
            if k in ("seller", "buyer", "consignee"):
                continue
            if k == "items" and v:
                f["items"] = (f.get("items") or []) + v
            elif k in AMOUNT_KEYS and p["has_totals"] and v not in (None, ""):
                f[k] = v  # totals come from the page that prints them (usually the last)
                if k in p["field_sources"]:
                    src[k] = p["field_sources"][k]
            elif f.get(k) in (None, "", []) and v not in (None, "", []):
                f[k] = v
                if k in p["field_sources"]:
                    src[k] = p["field_sources"][k]
        flags += [dict(x, page=p["page"]) for x in p["flags"]]
    if len(pages) > 1 and [p["page"] for p in pages] != sorted(p["page"] for p in pages):
        flags.append(flag("PAGES_OUT_OF_ORDER", "info",
                          "pages of this invoice are out of order in the PDF: " +
                          ", ".join(str(p["page"]) for p in pages)))
    for n in doc.get("notes", []):
        flags.append(flag("PAGES_JOINED", "info", n))
    base["flags"] = flags
    base["pages"] = [p["page"] for p in pages]
    base["page_refs"] = [{"file": p["source_file"], "page": p["page_no"]} for p in pages]
    base["page_images"] = [p["image"] for p in pages]
    base["parsers"] = sorted({p["parser"] for p in pages})
    base["qr_status"] = [p["qr"]["status"] for p in pages]
    base["digit_tokens"] = sorted({t for p in pages for t in p.get("digit_tokens", [])})
    return base


def to_record(m: dict, rid: str) -> dict:
    f = m["fields"]
    seller, buyer, cons = f.get("seller") or {}, f.get("buyer") or {}, f.get("consignee") or {}
    rec = {
        "id": rid, "pages": m["pages"], "page_refs": m["page_refs"], "page_images": m["page_images"],
        "source": "qr" if "decoded" in m["qr_status"] else ("ocr" if m.get("words") else "none"),
        "seller": {"name": seller.get("name"), "gstin": seller.get("gstin"),
                   "state_code": seller.get("state_code"), "address": seller.get("address")},
        "buyer": {"name": buyer.get("name"), "gstin": buyer.get("gstin"), "state_code": buyer.get("state_code")},
        "consignee": {"name": cons.get("name"), "gstin": cons.get("gstin")},
        "invoice_no": f.get("invoice_no"), "invoice_date": f.get("invoice_date"), "irn": f.get("irn"),
        "ack_no": f.get("ack_no"), "eway_bill_no": f.get("eway_bill_no"), "vehicle_no": f.get("vehicle_no"),
        "place_of_supply": f.get("place_of_supply"),
        "items": f.get("items") or [], "charges": f.get("charges") or [],
        **{k: f.get(k) for k in AMOUNT_KEYS},
        "flags": m["flags"], "confidence": None, "duplicate_of": None, "conflict_with": [],
        "field_sources": m["field_sources"], "field_conf": m.get("field_conf", {}), "qr": f.get("qr"),
        "ack_date": f.get("ack_date"),
        "extraction": {"parsers": m["parsers"], "qr_status": m["qr_status"], "digit_tokens": m.get("digit_tokens", []),
                       "ocr_mean_conf": m.get("ocr_mean_conf"), "method": m.get("method")},
        "review": {"decision": None, "note": None, "patch": None, "by": None, "at": None},
    }
    for k in AMOUNT_KEYS:  # normalise every amount to a 2-dp string; floats can't get here
        if rec[k] not in (None, ""):
            rec[k] = money.fmt(money.to_paise(rec[k]))
    clear_buyer_if_seller(rec)
    return rec


def clear_buyer_if_seller(rec: dict) -> None:
    """A bill's buyer can never be its seller. If extraction put the seller's GSTIN in the buyer
    field (OCR picked up the letterhead twice), the buyer GSTIN is cleared and reported unread."""
    s, b = (rec["seller"].get("gstin") or ""), (rec["buyer"].get("gstin") or "")
    if not b or G.normalize(b) != G.normalize(s):
        return
    rec["buyer"]["gstin"] = rec["buyer"]["state_code"] = None
    rec["field_sources"].pop("buyer.gstin", None)
    about_buyer = {"BUYER_GSTIN_OCR_DISAGREE", "BUYER_GSTIN_OCR_NOISE", "BUYER_GSTIN_UNREADABLE"}
    rec["flags"] = [f for f in rec["flags"] if f["code"] not in about_buyer
                    and not (f["code"] == "GSTIN_OCR_REPAIRED" and f["msg"].startswith("buyer"))]
    rec["flags"].append(flag("BUYER_GSTIN_WAS_SELLER", "warn",
                             f"the buyer GSTIN was read as {b}, which is the seller's GSTIN: cleared, "
                             "read the buyer GSTIN from the scan"))


def mark_duplicates(records: list[dict], dup_pages: dict[int, int]) -> None:
    """Same IRN, or same (seller GSTIN, invoice no) -> later record is duplicate_of the first.
    Same amount with a different invoice no/date is NOT a duplicate."""
    first_by_irn: dict[str, str] = {}
    first_by_key: dict[tuple, str] = {}
    by_page = {p: r["id"] for r in records for p in r["pages"]}
    by_id = {r["id"]: r for r in records}
    for r in records:
        reason = None
        if r["pages"][0] in dup_pages:
            r["duplicate_of"] = by_page.get(dup_pages[r["pages"][0]])
            reason = "same seller GSTIN, invoice no and amounts as page " + str(dup_pages[r["pages"][0]])
        irn = (r.get("irn") or "").lower()
        key = (r["seller"]["gstin"], norm_invoice_no(r["invoice_no"])) if r["seller"]["gstin"] and r["invoice_no"] else None
        if not r["duplicate_of"] and irn and irn in first_by_irn:
            r["duplicate_of"], reason = first_by_irn[irn], "same IRN"
        elif not r["duplicate_of"] and key and key in first_by_key:
            o = by_id[first_by_key[key]]
            if _same_amounts(o, r) or _both_qr(o, r):
                r["duplicate_of"], reason = o["id"], "same seller GSTIN, invoice no and amounts"
            else:
                # The duplicate key is (seller GSTIN, invoice no). Same key, different (or unread)
                # amounts: NOT silently two bills and NOT silently a duplicate. Both go to review,
                # shown side by side in the Duplicates tab; the user decides.
                for x, y in ((r, o), (o, r)):
                    if y["id"] not in x["conflict_with"]:
                        x["conflict_with"].append(y["id"])
                    x["flags"].append(flag("POSSIBLE_DUPLICATE_CONFLICT", "warn",
                                           f"same seller GSTIN and invoice no {y['invoice_no']} as {y['id']} "
                                           f"(pages {'+'.join(map(str, y['pages']))}) but the amounts differ: "
                                           f"taxable {x.get('taxable_total') or '?'} vs {y.get('taxable_total') or '?'}"
                                           f", total {x.get('total') or '?'} vs {y.get('total') or '?'}. Either one "
                                           "invoice no is misread or the supplier re-used a number: compare both "
                                           "scans (Duplicates tab), then reject one or approve both with a note"))
                continue
        if r["duplicate_of"]:
            r["flags"].append(flag("DUPLICATE", "block", f"duplicate of {r['duplicate_of']} ({reason}); "
                                                         "skipped by default"))
            continue
        if irn:
            first_by_irn[irn] = r["id"]
        if key:
            first_by_key[key] = r["id"]
    _mark_probable_duplicates(records)


def _digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def _near(a: str, b: str) -> bool:
    """Same length and at most one differing digit (OCR misread of one character)."""
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 1


def _mark_probable_duplicates(records: list[dict]) -> None:
    """A copy whose invoice no / IRN could not be read is a PROBABLE duplicate only with
    positive evidence: same seller, identical printed taxable and total, no conflicting date,
    and a number on its page within one digit of the other bill's invoice no.
    Identical amounts alone are NOT enough (different loads can weigh the same)."""
    live = [r for r in records if not r["duplicate_of"]]
    for r in live:
        if r["invoice_no"] or r["duplicate_of"]:
            continue
        for o in live:
            if o is r or o["duplicate_of"] or not o["invoice_no"]:
                continue
            same = (r["seller"]["gstin"] and r["seller"]["gstin"] == o["seller"]["gstin"]
                    and r.get("taxable_total") and r.get("taxable_total") == o.get("taxable_total")
                    and r.get("total") and r.get("total") == o.get("total")
                    and (not r.get("invoice_date") or not o.get("invoice_date")
                         or r["invoice_date"] == o["invoice_date"]))
            want = _digits(o["invoice_no"])
            hit = next((t for t in r["extraction"].get("digit_tokens", []) if len(want) >= 6 and _near(t, want)),
                       None)
            if same and hit:
                r["duplicate_of"] = o["id"]
                r["flags"].append(flag("DUPLICATE", "block",
                                       f"probable duplicate of {o['id']} ({o['invoice_no']}): same seller, taxable "
                                       f"{o['taxable_total']} and total {o['total']}; invoice no not readable here but "
                                       f"'{hit}' on this page is within one digit of {want}. Skipped by default; "
                                       "compare the scans."))
                break


# ---------------------------------------------------------------- run

def run(session: str, inputs: list[str], *, ocr: str = "rapid", offline: bool = False, force: bool = False,
        progress: Callable[[str], None] | None = None, check_profile: bool = True) -> dict:
    from .state import State
    sdir = session_dir(session)
    with State(session, check_profile=check_profile) as st:
        existing = st.bills()
        if existing and not force:
            decided = sum(1 for b in existing if b["status"] in ("approved", "rejected"))
            raise ExtractError("EXTRACT_EXISTS", f"session {session} already has {len(existing)} bills "
                                                 f"({decided} decided). Use --force to re-extract.")
        if existing:
            if any(b["status"] in ("approved", "posted") for b in existing):
                raise ExtractError("HAS_DECISIONS", "bills in this session are already approved/posted; "
                                                    "start a new session to re-extract")
            snap = st.export_invoices_json()
            shutil.copy2(snap, sdir / f"invoices.{datetime.now():%Y%m%d-%H%M%S}.bak.json")
        engine = get_engine(ocr)
        say = progress or (lambda s: print(s, file=sys.stderr))
        page_results = []
        for page in load_pages(inputs):
            r = process_page(page, engine, sdir)
            page_results.append(r)
            f = r["fields"]
            say(f"page {page.index} ({Path(page.source).name} p{page.page_no}): QR {r['qr']['status']}, "
                f"{r['parser']}, inv {f.get('invoice_no') or '?'}, total {f.get('total') or '?'}")
        docs = group_pages(page_results)
        dup_pages = {d["pages"][0]["page"]: d["duplicate_of_page"] for d in docs if "duplicate_of_page" in d}
        records = [to_record(merge_document(d), f"{session}-{i:03d}") for i, d in enumerate(docs, start=1)]
        from .layout import apply_all
        n_layout = apply_all(records, sdir)       # suppliers with a saved layout: read at their positions too
        mark_duplicates(records, dup_pages)
        info = {"inputs": [str(Path(i)) for i in inputs], "files": sorted({p["source_file"] for p in page_results}),
                "ocr_engine": engine.name, "offline": offline, "pages": len(page_results),
                "read_with_saved_layout": n_layout}
        st.import_extraction(records, info)
        triage = None
        if st.firm:  # locked session: validate + Firm Check straight away (step 3)
            from .validate import run_session
            triage = run_session(st)
        out = st.export_invoices_json()
    (sdir / "pages.json").write_text(json.dumps(page_results, indent=1, ensure_ascii=False, default=str),
                                     encoding="utf-8")
    return {**summarise({"pages": len(page_results), "offline": offline, "files": len(info["files"]),
                         "invoices": records}, out), "triage": triage}


def summarise(data: dict, out: Path) -> dict:
    recs = data["invoices"]
    from collections import Counter
    return {
        "pages": data["pages"], "invoices": len(recs),
        "duplicates": sum(1 for r in recs if r["duplicate_of"]),
        "multi_page": sum(1 for r in recs if len(r["pages"]) > 1),
        "qr_decoded_pages": sum(s == "decoded" for r in recs for s in r["extraction"]["qr_status"]),
        "qr_unreadable_pages": sum(s == "unreadable" for r in recs for s in r["extraction"]["qr_status"]),
        "by_parser": dict(Counter(p for r in recs for p in r["extraction"]["parsers"])),
        "inferred_amounts": sum(1 for r in recs if "inferred" in r["field_sources"].values()),
        "flag_counts": dict(Counter(f["code"] for r in recs for f in r["flags"])),
        "invoices_json": str(out),
        "offline": data["offline"], "files": data.get("files"),
    }
