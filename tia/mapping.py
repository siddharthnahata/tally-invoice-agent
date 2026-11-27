"""Per-company supplier mapping: supplier GSTIN -> the Tally side the user approved for its bills.

File: state/mappings/<company GUID>.json (local, gitignored with state/). Per company only, never across clients.
- `learn` writes ONLY from a bill the user approved (a user approval event for its current content) or posted;
  never from an AI suggestion that was not accepted, never from a bill with an overridden ✗.
- every field records the bills it came from (session, bill, invoice no, approval time, event id);
- a new approval that disagrees with the stored value marks the field DISPUTED: `apply` leaves it out and the
  agent must ask the user.
- `apply` writes suggestions (source "mapping") on the batch's bills from that supplier; each bill still needs
  the user's Approve in the dashboard.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from . import gstin as G
from .posting import approval_problem, firm_of, resolve, stored_lists
from .session import SessionError, require_locked, state_dir, value
from .state import State, StateError

FIELDS = ("mode", "voucher_type", "party_ledger", "purchase_ledger", "tax_ledgers", "round_off_ledger",
          "cost_centre")


class MappingError(SessionError):
    pass


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def path_for(guid: str) -> Path:
    return state_dir() / "mappings" / f"{guid}.json"


def load(guid: str) -> dict:
    p = path_for(guid)
    return json.loads(p.read_text("utf-8")) if p.exists() else {"company_guid": guid, "suppliers": {}}


def save(guid: str, data: dict) -> None:
    p = path_for(guid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _set(entry: dict, key: str, val, src: dict) -> None:
    cur = entry.setdefault("fields", {}).get(key)
    if cur is None:
        entry["fields"][key] = {"value": val, "from": [src]}
    elif cur["value"] == val:
        if src["bill"] not in [f["bill"] for f in cur["from"] if f["session"] == src["session"]]:
            cur["from"].append(src)
    else:
        cur.setdefault("disputed", []).append({"value": val, "from": src})


def learn(session: str, bill_id: str) -> dict:
    profile, _ = require_locked(session)
    guid, company = value(profile, "company_guid"), value(profile, "company_name")
    with State(session) as st:
        b = st.bill(bill_id)
        if b["status"] != "posted":
            bad = approval_problem(st, b)
            if bad:
                raise MappingError(bad[0], f"learn only from a bill the user approved: {bad[1]}")
        if b.get("overrides"):
            raise MappingError("OVERRIDDEN_BILL", f"bill {bill_id} has overridden ✗ ({', '.join(b['overrides'])}): "
                                                  "overrides never become precedents")
        side = (b.get("review") or {}).get("tally")
        if not side:
            raise MappingError("NO_TALLY_SIDE_APPROVED", f"bill {bill_id} was approved without a Tally side")
        ev = (b.get("review") or {}).get("event_id")
        e = next((x for x in st.events(bill_id=bill_id, limit=200) if x["id"] == ev), None)
        if e and (e.get("payload") or {}).get("via") not in (None, "dashboard"):
            raise MappingError("NOT_REVIEWED_ALONE", f"bill {bill_id} was approved together with others "
                               f"({e['payload']['via']}): learn from a bill the user reviewed on its own")
    g = G.normalize((b.get("seller") or {}).get("gstin") or "")
    src = {"session": session, "bill": bill_id, "invoice_no": b.get("invoice_no"), "date": b.get("invoice_date"),
           "approved_at": (b.get("review") or {}).get("at"), "event_id": ev, "note": (b.get("review") or {}).get("note")}
    data = load(guid)
    entry = data["suppliers"].setdefault(g, {"seller": (b.get("seller") or {}).get("name"), "fields": {},
                                             "charges": {}, "items": []})
    for k in FIELDS:
        if side.get(k) not in (None, "", {}, []):
            _set(entry, k, side[k], src)
    for c, led in zip(b.get("charges") or [], side.get("charge_ledgers") or []):
        if led:
            key = next((w for w in ("freight", "cartage", "packing", "transport", "loading")
                        if w in (c.get("desc") or "").lower()), _norm(c.get("desc")) or "charge")
            _set(entry["charges"].setdefault(key, {}), "ledger", led, src)
    if side.get("mode") == "item_invoice":
        for bi, it in zip(b.get("items") or [], side.get("items") or []):
            key = {"desc": _norm(bi.get("desc")), "hsn": str(bi.get("hsn") or "")}
            row = next((r for r in entry["items"] if r["match"] == key), None)
            if row is None:
                row = {"match": key, "example": bi.get("desc"), "fields": {}}
                entry["items"].append(row)
            for k in ("stock_item", "godown", "purchase_ledger"):
                if it.get(k):
                    _set(row, k, it[k], src)
    entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
    data["company"] = company
    save(guid, data)
    return {"ok": True, "company": company, "supplier": g, "learned_from": src, "entry": entry,
            "file": str(path_for(guid))}


def stock_treatment(guid: str, gstin: str) -> dict | None:
    """The user's one-time answer for this supplier in this company: {"value": "not_stock", ...} or None."""
    if not guid or not gstin:
        return None
    return ((load(guid)["suppliers"].get(G.normalize(gstin)) or {}).get("stock_treatment"))


def set_stock_treatment(guid: str, company: str, gstin: str, seller: str | None, rec: dict | None) -> None:
    """Written only through State.set_not_stock (a user click in the dashboard)."""
    data = load(guid)
    entry = data["suppliers"].setdefault(G.normalize(gstin), {"seller": seller, "fields": {}, "charges": {},
                                                              "items": []})
    if rec is None:
        entry.pop("stock_treatment", None)
    else:
        entry["stock_treatment"] = rec
    data["company"] = company
    save(guid, data)


def show(guid: str, supplier: str | None = None) -> dict:
    data = load(guid)
    if supplier:
        g = G.normalize(supplier)
        e = data["suppliers"].get(g)
        return {"ok": True, "supplier": g, "entry": e, "known": bool(e and e.get("fields"))}
    return {"ok": True, "suppliers": {g: {"seller": e.get("seller"),
                                          "bills": len({(f["session"], f["bill"]) for x in e["fields"].values()
                                                        for f in x["from"]})}
                                      for g, e in data["suppliers"].items()}}


def _val(f: dict | None):
    return None if f is None or f.get("disputed") else f["value"]


def proposal(entry: dict, bill: dict) -> tuple[dict, list[str]]:
    """Tally-side values the mapping gives for this bill, and what it cannot answer (agent/user decide)."""
    out, open_ = {}, []
    for k in FIELDS:
        v = _val(entry["fields"].get(k))
        if k in entry["fields"] and v is None:
            open_.append(f"{k}: precedents disagree")
        if v is None:
            continue
        if k == "tax_ledgers":
            heads = {h for h, key in (("CGST", "cgst"), ("SGST/UTGST", "sgst"), ("IGST", "igst"), ("Cess", "cess"))
                     if bill.get(key) not in (None, "", "0.00", "0")}
            v = {h: v.get(h) for h in heads}
            if any(x is None for x in v.values()):
                open_.append("tax_ledgers: a duty head this supplier has not billed before")
                continue
        out[k] = v
    ch = []
    for c in bill.get("charges") or []:
        key = next((w for w in ("freight", "cartage", "packing", "transport", "loading")
                    if w in (c.get("desc") or "").lower()), _norm(c.get("desc")) or "charge")
        ch.append(_val(entry["charges"].get(key, {}).get("fields", {}).get("ledger")))
    if ch:
        if all(ch):
            out["charge_ledgers"] = ch
        else:
            open_.append("charge_ledgers: a charge not seen before")
    if out.get("mode") == "item_invoice":
        items = []
        for bi in bill.get("items") or []:
            key = {"desc": _norm(bi.get("desc")), "hsn": str(bi.get("hsn") or "")}
            row = next((r for r in entry["items"] if r["match"] == key), None) or next(
                (r for r in entry["items"] if r["match"]["desc"] == key["desc"]), None)
            vals = {k: _val(row["fields"].get(k)) for k in ("stock_item", "godown", "purchase_ledger")} if row else {}
            items.append(vals if row and all(vals.values()) else None)
        if items and all(items):
            out["items"] = items
        elif items:
            open_.append("items: a line this supplier has not billed before")
    return out, open_


def cite(entry: dict) -> str:
    srcs = {(f["session"], f["bill"]): f for x in entry["fields"].values() for f in x["from"]}
    parts = [f"{f['invoice_no']} ({f['bill']}, approved {(f['approved_at'] or '')[:10]})" for f in srcs.values()]
    return f"learned from {len(srcs)} approved bill(s): " + ", ".join(parts[:5]) + (" …" if len(parts) > 5 else "")


def apply(session: str, supplier: str, *, bills: list[str] | None = None) -> dict:
    """Suggestions on the batch's bills (status review) from this supplier. Never approves."""
    profile, _ = require_locked(session)
    g = G.normalize(supplier)
    entry = load(value(profile, "company_guid"))["suppliers"].get(g)
    if not entry:
        raise MappingError("NO_MAPPING", f"no mapping for {g} in this company yet: use `tia tally history` and ask "
                                         "the user; it is learned after they approve a bill")
    reason = "company mapping for " + g + ": " + cite(entry)
    out = {}
    with State(session) as st:
        L, firm = stored_lists(st), firm_of(profile)
        for b in st.bills():
            if b["status"] != "review" or G.normalize((b.get("seller") or {}).get("gstin") or "") != g:
                continue
            if bills and b["id"] not in bills:
                continue
            vals, open_ = proposal(entry, b)
            made = []
            side = resolve(b, L, firm)["side"]          # what the user sees in the dashboard now
            for k, v in vals.items():
                if side.get(k) == v:
                    continue
                try:
                    st.prefill(b["id"], f"tally.{k}", v, reason, actor="ai", source="mapping")
                except StateError as e:
                    if e.code != "USER_VALUE":
                        raise
                    open_.append(f"{k}: you set {side.get(k)!r}; the mapping says {v!r}")
                    continue
                made.append(k)
            out[b["id"]] = {"suggested": made, "needs_decision": open_}
    return {"ok": True, "supplier": g, "bills": out, "citation": reason,
            "next": "pre-filled in the dashboard; the user checks and approves each bill"}
