"""Duplicate check against the books (docs/tally-integration.md, "Date filters" and
"Optional and cancelled vouchers").

- the bills' own date range must lie inside Tally's current period, else TALLY_PERIOD;
- fetch one calendar month per request, $$IsPurchase filter, window one month wider on each
  side (clipped to books-from and the current period end; clipping is reported);
- every chunk's returned dates must fall inside the requested month, else TALLY_PERIOD;
- optional / cancelled / deleted vouchers are excluded;
- the first failed chunk aborts the whole fetch (TallyError propagates).
"""
from __future__ import annotations

from datetime import date, timedelta

from .. import gstin as G
from .export import TallyError, TallySession

ALT_F2 = "Set Tally's current period with Alt+F2 so it covers these bills, then run this again."


def _d(s: str) -> date:
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def _s(d: date) -> str:
    return f"{d:%Y%m%d}"


def month_start(d: date) -> date:
    return d.replace(day=1)


def month_end(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def padded_window(bill_dates: list[str]) -> tuple[str, str]:
    lo, hi = _d(min(bill_dates)), _d(max(bill_dates))
    return _s(month_start(month_start(lo) - timedelta(days=1))), _s(month_end(month_end(hi) + timedelta(days=1)))


def month_chunks(frm: str, to: str) -> list[tuple[str, str]]:
    out, cur, end = [], _d(frm), _d(to)
    while cur <= end:
        out.append((_s(cur), _s(min(month_end(cur), end))))
        cur = month_end(cur) + timedelta(days=1)
    return out


def norm_ref(ref: str) -> str:
    return "".join((ref or "").upper().split())


def fetch_books(ts: TallySession, company: str, bill_dates: list[str], books_from: str | None = None,
                slug_prefix: str = "dupcheck") -> dict:
    """Live purchase vouchers around the bills, with both period guards. Raises TallyError."""
    p_from, p_to = ts.current_period(company)
    lo, hi = min(bill_dates), max(bill_dates)
    if not (p_from and p_to) or not (p_from <= lo and hi <= p_to):
        raise TallyError("TALLY_PERIOD",
                         f"Tally's current period is {p_from or '?'}..{p_to or '?'} but the bills run "
                         f"{lo}..{hi}. {ALT_F2}", {"period": [p_from, p_to], "bills": [lo, hi]})
    w_from, w_to = padded_window(bill_dates)
    clipped = []
    floor = max(p_from, books_from or p_from)
    if w_from < floor:
        clipped.append(f"start {w_from} -> {floor}")
        w_from = floor
    if w_to > p_to:
        clipped.append(f"end {w_to} -> {p_to}")
        w_to = p_to
    vouchers, chunks = [], []
    for f, t in month_chunks(w_from, w_to):
        vs = ts.purchase_vouchers(company, f, t, slug=f"{slug_prefix}_{f[:6]}")
        outside = sorted({v["date"] for v in vs if not (f <= v["date"] <= t)})
        chunks.append({"from": f, "to": t, "vouchers": len(vs), "outside": outside})
        if outside:
            raise TallyError("TALLY_PERIOD",
                             f"asked Tally for {f}..{t} but it returned vouchers dated {outside[0]}..{outside[-1]}. "
                             + ALT_F2, {"chunks": chunks})
        vouchers += vs
    live = [v for v in vouchers if not (v["optional"] or v["cancelled"] or v["deleted"])]
    return {"period": [p_from, p_to], "window": [w_from, w_to], "clipped": clipped, "chunks": chunks,
            "fetched": len(vouchers), "excluded": len(vouchers) - len(live), "vouchers": live}


def find_duplicates(books: list[dict], ledgers: dict[str, dict], reference: str, party_gstin: str) -> list[dict]:
    """Books vouchers with the same supplier invoice no (REFERENCE) and party GSTIN."""
    want_ref, want_gstin = norm_ref(reference), G.normalize(party_gstin)
    hits = []
    for v in books:
        gst = v["party_gstin"] or ledgers.get(v["party"], {}).get("gstin", "")
        if norm_ref(v["reference"]) == want_ref and G.normalize(gst) == want_gstin:
            hits.append({"date": v["date"], "number": v["number"], "reference": v["reference"],
                         "party": v["party"], "guid": v["guid"]})
    return hits
