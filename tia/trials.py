"""Copy-first posting (v0.4): the TRIAL COPY marker, trial posts per posting mode, and the live-posting gate.

A company restored from a backup keeps the live company's GUID, name and GSTIN, so Tally alone cannot tell the
copy from the live books. `tia setup copy` therefore creates one marker ledger, MARKER, in the restored copy only
(after the user's yes, with the copy loaded alone). A loaded company is:
- the TRIAL COPY  when it carries the marker and this install recorded the mark (setup.json "copies");
- the calibration test company (optional advanced check) when its GUID is the recorded test company;
- LIVE            otherwise.

Trial posts replace calibration. Per company GUID and posting mode (MODE_KEYS), the first bill posted on the copy
is posted ALONE, read back in depth (amounts, Dr/Cr, inventory and stock movement, GST status Included), and then
waits for the user to check it in the Day Book (`tia tally trial confirm --total <what they read>`). Passed: that
mode is proven for this install and this company, and the batch continues. Failed (read-back, import, or the user
says it is wrong): nothing else posts for that company until the user decides (`tia tally trial reset`).

Posting to LIVE needs a backup from the last 24 h AND a passed trial on the copy for every mode it posts.
State: <TIA_HOME>/state/trials.json (local).
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from . import money
from .session import SessionError, require_locked, state_dir, value

MARKER = "TIA TRIAL COPY - DO NOT USE"
MARKER_PARENT = "Suspense A/c"
MODE_KEYS = ("accounting_invoice", "accounting_blank_hsn", "item_invoice", "item_invoice_charges")
MODE_TEXT = {"accounting_invoice": "accounting invoice", "accounting_blank_hsn":
             "accounting invoice into a purchase ledger without HSN", "item_invoice": "item invoice (into stock)",
             "item_invoice_charges": "item invoice with freight/charges"}


class TrialError(SessionError):
    pass


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def path() -> Path:
    return state_dir() / "trials.json"


def load() -> dict:
    try:
        d = json.loads(path().read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        d = {}
    d.setdefault("companies", {})
    return d


def save(d: dict) -> None:
    path().parent.mkdir(parents=True, exist_ok=True)
    tmp = path().with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path())


# ------------------------------------------------------------------------------------------- classification

def mode_key(bill: dict, side: dict, L: dict) -> str:
    if side.get("mode") == "item_invoice":
        return "item_invoice_charges" if bill.get("charges") else "item_invoice"
    g = (L.get("gst") or {}).get(side.get("purchase_ledger") or "", {})
    return "accounting_blank_hsn" if g.get("has_details") and not g.get("hsn") else "accounting_invoice"


def target(guid: str, L: dict) -> dict:
    """Which kind of company is loaded: copy / test / live (see module doc)."""
    from .setup import copy_record, test_company_guid
    if guid and guid == test_company_guid():
        return {"kind": "test", "label": "calibration test company", "mark": "test"}
    rec = copy_record(guid)
    if MARKER in (L.get("ledgers") or {}):
        if not rec:
            raise TrialError("COPY_NOT_RECORDED", f"this company carries the {MARKER!r} ledger but this computer has "
                             "no record of marking it: run `tia setup copy` again with the copy loaded alone")
        return {"kind": "copy", "label": "TRIAL COPY", "mark": rec["marked_at"], "copy": rec}
    return {"kind": "live", "label": "LIVE company", "mark": None}


def records(guid: str) -> dict:
    return load()["companies"].get(guid, {})


def stopper(guid: str) -> dict | None:
    """A trial waiting for the user's check, or a failed one: nothing else posts for this company."""
    for key, r in records(guid).items():
        if r["status"] in ("awaiting_user", "failed"):
            return {"mode": key, **r}
    return None


def proven(guid: str, key: str) -> bool:
    return (records(guid).get(key) or {}).get("status") == "passed"


def raise_if_stopped(guid: str) -> None:
    s = stopper(guid)
    if not s:
        return
    if s["status"] == "awaiting_user":
        raise TrialError("TRIAL_AWAITING_CONFIRMATION", f"the trial post of {MODE_TEXT[s['mode']]} (bill {s['bill']}, "
                         f"ref {s['reference']}, total {s['total']}) waits for the user's check in the Day Book: "
                         "ask them, then `tia tally trial confirm` (or `trial fail`)", {"trial": s})
    raise TrialError("TRIAL_FAILED", f"the trial post of {MODE_TEXT[s['mode']]} (bill {s['bill']}) failed: "
                     f"{s.get('reason')}. Nothing else posts for this company until the user decides "
                     "(`tia tally trial reset` after their yes)", {"trial": s})


def ask_user_text(rec: dict) -> str:
    stock = "; ".join(f"{s['item']} {s['qty']} into {s['godown']}" for s in rec.get("stock_lines") or [])
    return (f"Trial post done. In TallyPrime (the {rec['target_label']}) open Day Book (Alt+G > Day Book) and find "
            f"the Purchase voucher dated {rec['date_human']}, supplier invoice no {rec['reference']}, party "
            f"{rec['party']}. Please check: total ₹{rec['total']}; the party is credited; the purchase/expense and "
            "tax lines are debited with the bill's amounts" + (f"; stock: {stock}" if stock else "")
            + ". Then tell me the total you see and whether everything is right.")


def record_trial(guid: str, key: str, rec: dict) -> dict:
    d = load()
    d["companies"].setdefault(guid, {})[key] = rec
    save(d)
    return rec


def _find(guid: str, bill_id: str) -> tuple[str, dict]:
    for key, r in records(guid).items():
        if r.get("bill") == bill_id:
            return key, r
    raise TrialError("NO_TRIAL", f"bill {bill_id} is not a trial post of this company")


def _log(session: str, action: str, bill_id: str, payload: dict) -> None:
    from .state import State
    with State(session) as st:
        with st.tx():
            # the AI runs the command; the decision is the user's, relayed from chat
            st._event("ai", action, bill_id, payload)


def confirm(session: str, bill_id: str, user_total: str) -> dict:
    """The user checked the trial voucher in the Day Book and read its total out: the mode is proven."""
    profile, _ = require_locked(session)
    guid = value(profile, "company_guid")
    key, r = _find(guid, bill_id)
    if r["status"] != "awaiting_user":
        raise TrialError("TRIAL_NOT_AWAITING", f"the trial of bill {bill_id} is {r['status']}, not waiting")
    try:
        said = money.to_paise(user_total)
    except (ValueError, ArithmeticError, TypeError):
        raise TrialError("BAD_ARGUMENTS", f"--total {user_total!r} is not an amount") from None
    if said != money.to_paise(r["total"]):
        raise TrialError("TRIAL_TOTAL_DIFFERS", f"the user read {money.fmt(said)} but tia posted {r['total']}: ask "
                         "them to look again at that voucher; if Tally really shows another total, record "
                         "`tia tally trial fail` with their words")
    r.update(status="passed", confirmed_at=_now(), user_total=money.fmt(said))
    record_trial(guid, key, r)
    _log(session, "trial_confirmed", bill_id, {"mode": key, "user_total": r["user_total"],
                                               "relayed": "user's check in the Day Book, from chat"})
    return {"ok": True, "mode": key, "mode_text": MODE_TEXT[key], "trial": r,
            "next": "this mode is proven for this company on this computer; ask the user before posting the rest "
                    "of the batch"}


def fail(session: str, bill_id: str, reason: str) -> dict:
    profile, _ = require_locked(session)
    guid = value(profile, "company_guid")
    if not (reason or "").strip():
        raise TrialError("BAD_ARGUMENTS", "say what the user found wrong (--reason, their words)")
    key, r = _find(guid, bill_id)
    r.update(status="failed", reason=f"the user found it wrong in the Day Book: {reason.strip()}", failed_at=_now())
    record_trial(guid, key, r)
    _log(session, "trial_failed", bill_id, {"mode": key, "reason": r["reason"]})
    return {"ok": True, "mode": key, "trial": r, "next": "nothing else posts for this company; explain to the user "
            "and let them decide (fix in Tally / restore a fresh copy, then `tia tally trial reset` after their yes)"}


def reset(session: str, mode: str, *, confirm: bool) -> dict:
    profile, _ = require_locked(session)
    guid = value(profile, "company_guid")
    r = records(guid).get(mode)
    if not r:
        raise TrialError("NO_TRIAL", f"no trial of {mode!r} for this company")
    if not confirm:
        return {"ok": False, "code": "CONFIRM_REQUIRED", "error": "resetting a trial lets that mode be tried again: "
                "only after the user said yes (e.g. they removed the wrong voucher from the copy themselves, or "
                "restored a fresh copy)", "trial": r}
    d = load()
    d["companies"][guid].pop(mode, None)
    save(d)
    _log(session, "trial_reset", r.get("bill"), {"mode": mode, "was": r})
    return {"ok": True, "mode": mode, "reset": r}


def status(session: str) -> dict:
    profile, _ = require_locked(session)
    guid = value(profile, "company_guid")
    from .setup import copy_record, test_company_guid
    recs = records(guid)
    return {"ok": True, "company": value(profile, "company_name"), "copy": copy_record(guid),
            "test_company": guid == test_company_guid(),
            "modes": {k: {"text": MODE_TEXT[k], **(recs.get(k) or {"status": "not tried yet"})} for k in MODE_KEYS},
            "stopped_by": stopper(guid)}


# ------------------------------------------------------------------------------------------- marking the copy

def mark_copy(company: str, folder: str, *, confirm: bool, ts) -> dict:
    """Step 6: the restored copy, loaded ALONE, gets the marker ledger (after the user's yes) and is recorded."""
    from .setup import SetupError, record_copy, restore_record
    from .tally import masters as M
    comps = ts.companies()
    if len(comps) != 1:
        raise SetupError("OTHER_COMPANIES_LOADED", "load ONLY the restored copy in TallyPrime (Alt+K > Shut for "
                         "the others, the live company above all), then run this again",
                         {"loaded": [c["name"] for c in comps]})
    c = comps[0]
    if c["name"] != company:
        raise SetupError("COMPANY_NOT_LOADED", f"{company!r} is not the loaded company ({c['name']!r})")
    guid = c["guid"]
    rr = restore_record(guid)
    if not rr:
        raise SetupError("RESTORE_NOT_RECORDED", "no restore of this company is recorded: do step 5 first "
                                                 "(`tia setup restore`)")
    if Path(folder).resolve() != Path(rr["folder"]):
        raise SetupError("COPY_FOLDER_MISMATCH", f"the copy was restored into {rr['folder']!r}, not {folder!r}: "
                         "check the data path shown in Tally's company list")
    if rr.get("source_folder"):                     # made by `tia copy-company`: never mark the live folder
        from .copycompany import check_loaded_copy
        check_loaded_copy(rr)
    has = MARKER in ts.ledgers(company)
    plan = {"company": company, "guid": guid, "folder": rr["folder"], "marker": {
        "ledger": MARKER, "under": MARKER_PARENT, "why": "only the copy carries it, so tia can tell the copy from "
                                                         "the live company (same GUID, name and GSTIN)"}}
    if has:
        rec = record_copy(company, guid, rr["folder"], MARKER)
        return {"ok": True, **plan, "created": False, "copy": rec, "note": "the marker was already there"}
    if not confirm:
        return {"ok": True, **plan, "writes": "none: tell the user this creates one ledger in the COPY only, and "
                                              "add --confirm after their yes"}
    r = ts.import_xml("mark_copy", M.import_envelope(company, "All Masters", M.plain_ledger(MARKER, MARKER_PARENT)))
    if MARKER not in ts.ledgers(company):
        raise SetupError("COPY_MARK_FAILED", "Tally did not create the marker ledger: "
                         + ("; ".join(r.get("line_errors") or []) or f"CREATED={r.get('created')}"))
    rec = record_copy(company, guid, rr["folder"], MARKER)
    return {"ok": True, **plan, "created": True, "copy": rec}
