"""Read-only Tally checks the dashboard and CLI can run. Each result lands in the shared state
(checks table + a system event), so the dashboard and the agent see the same thing."""
from __future__ import annotations

from .session import SessionError, firm_in_tally, value
from .state import State
from .tally.client import DEFAULT_HOST, DEFAULT_PORT
from .tally.dupcheck import fetch_books, find_duplicates
from .tally.export import TallyError, TallySession


def _ts(st: State, timeout: int = 30) -> TallySession:
    f = st.profile["fields"] if st.profile else {}
    host = (f.get("tally_host") or {}).get("value") or DEFAULT_HOST
    port = int((f.get("tally_port") or {}).get("value") or DEFAULT_PORT)
    return TallySession(host=host, port=port, timeout=timeout)


def _fail(st: State, name: str, e: Exception) -> dict:
    code = getattr(e, "code", type(e).__name__)
    msg = getattr(e, "message", str(e))
    st.record_check(name, False, {"code": code, "error": msg}, summary={"code": code})
    return {"ok": False, "code": code, "error": msg}


def firm(st: State, ts: TallySession | None = None) -> dict:
    try:
        r = firm_in_tally(ts or _ts(st), st.profile)
    except (SessionError, TallyError) as e:
        return _fail(st, "firm", e)
    st.record_check("firm", True, r)
    return {"ok": True, **r}


def ledgers(st: State, ts: TallySession | None = None) -> dict:
    try:
        led = (ts or _ts(st)).ledgers(value(st.profile, "company_name"))
    except TallyError as e:
        return _fail(st, "tally_ledgers", e)
    st.record_check("tally_ledgers", True, {"ledgers": led}, summary={"ledgers": len(led)})
    return {"ok": True, "ledgers": len(led)}


def books_duplicates(st: State, ts: TallySession | None = None) -> dict:
    """Already-in-Tally check for every live bill: same REFERENCE + party GSTIN in the books."""
    bills = [b for b in st.bills() if b["status"] in ("review", "approved") and b.get("invoice_date")
             and b.get("invoice_no")]
    if not bills:
        return {"ok": True, "checked": 0, "hits": {}}
    ts = ts or _ts(st)
    company = value(st.profile, "company_name")
    try:
        books = fetch_books(ts, company, [b["invoice_date"].replace("-", "") for b in bills],
                            books_from=(value(st.profile, "books_from") or "").replace("-", "") or None)
        led = ts.ledgers(company)
    except TallyError as e:
        return _fail(st, "tally_duplicates", e)
    hits = {}
    for b in bills:
        h = find_duplicates(books["vouchers"], led, b["invoice_no"], (b.get("seller") or {}).get("gstin") or "")
        if h:
            hits[b["id"]] = h
    result = {"window": books["window"], "period": books["period"], "clipped": books["clipped"],
              "fetched": books["fetched"], "excluded": books["excluded"], "checked": len(bills), "hits": hits}
    st.record_check("tally_duplicates", True, result, summary={"checked": len(bills), "in_tally": len(hits)})
    for bid, h in hits.items():
        b = st.bill(bid)
        if any(f["code"] == "ALREADY_IN_TALLY" for f in b.get("flags", [])):
            continue
        data = {k: v for k, v in b.items() if k not in ("status", "rev", "updated_at", "suggestions")}
        data["flags"] = data.get("flags", []) + [{
            "code": "ALREADY_IN_TALLY", "severity": "block",
            "msg": "Tally already has " + "; ".join(f"{x['date']} voucher {x['number']} ref {x['reference']} "
                                                    f"({x['party']})" for x in h)}]
        data["in_tally"] = h
        st.update_from_system(bid, data, "flagged_in_tally", {"vouchers": h})
    return {"ok": True, **{k: v for k, v in result.items() if k != "hits"}, "in_tally": len(hits)}
