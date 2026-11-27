"""One-sentence start: "post the bills in <folder>".

`tia start <folder>` reads the scans first (into a scratch area, `state/_start-<S>/`), then picks the company: the
bills' buyer GSTIN is matched against the GST registrations of the companies open in TallyPrime. One match: a draft
firm profile is made and ONE line is shown for the user to confirm. None or several: the user is asked.

`tia start --session <S> --confirm` (after the user's yes): locks the firm profile, reads the scans into the batch
(the OCR is reused from the scratch area, so it is quick), validates, loads Tally's lists and says what the AI does
next: read hard scans (pre-fill), propose ledgers from precedent, then `tia dashboard` opens the review page in the
default browser. Every event of the batch carries the locked profile hash: the scratch reading is thrown away.
"""
from __future__ import annotations

import json
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import gstin as G
from .session import SessionError, build_profile, lock, new_session, session_dir, state_dir


def extract_run(session: str, inputs: list[str], **kw) -> dict:   # replaced in tests
    from .extract import run
    return run(session, inputs, **kw)


def scratch_name(session: str) -> str:
    return f"_start-{session}"


def new_id(now: datetime | None = None) -> str:
    now = now or datetime.now()
    base = f"B{now:%Y%m%d-%H%M}"
    sid, n = base, 1
    while (state_dir() / sid).exists() or (state_dir() / scratch_name(sid)).exists():
        n += 1
        sid = f"{base}-{n}"
    return sid


def _buyers(bills: list[dict]) -> Counter:
    c: Counter = Counter()
    for b in bills:
        if b.get("duplicate_of"):
            continue
        g = G.normalize((b.get("buyer") or {}).get("gstin") or "")
        c[g if g and G.is_valid(g) else None] += 1
    return c


def match_companies(ts, buyers: Counter) -> list[dict]:
    """Open companies whose GST registrations are the buyer on at least one bill, most bills first."""
    out = []
    for c in ts.companies():
        regs = {r["gstin"]: r for r in ts.gst_registrations(c["name"])}
        hits = {g: n for g, n in buyers.items() if g and g in regs}
        if hits:
            out.append({"company": c["name"], "guid": c["guid"], "bills": sum(hits.values()),
                        "gstins": sorted(hits, key=lambda g: -hits[g])})
    return sorted(out, key=lambda m: -m["bills"])


def one_line(draft: dict, m: dict, total: int, unread: int) -> str:
    f = {k: v["value"] for k, v in draft["fields"].items()}
    rest = total - m["bills"]
    extra = f"; {rest} other bill(s), {unread} of them without a readable buyer GSTIN" if rest else ""
    return (f"Company: {f['company_name']} · GSTIN {f['gstin']} ({f['state']}, {f['gst_registration_type']}) · "
            f"voucher type {f['default_purchase_voucher_type']} · {m['bills']} of {total} bills addressed to it"
            f"{extra}. Start this batch? (yes/no)")


def begin(inputs: list[str], *, ts, session: str | None = None, company: str | None = None, offline: bool = False,
          ocr: str = "rapid", voucher_type: str | None = None, gstin: str | None = None) -> dict:
    """Read the scans (scratch), pick the company, make the draft profile. Writes nothing to Tally."""
    session = session or new_id()
    if (session_dir(session) / "session.json").exists():
        raise SessionError("SESSION_EXISTS", f"batch {session!r} already exists")
    scratch = scratch_name(session)
    sdir = session_dir(scratch)
    info_path = sdir / "start.json"
    if info_path.exists():
        info = json.loads(info_path.read_text("utf-8"))
    else:
        if sdir.exists():
            shutil.rmtree(sdir)
        summary = extract_run(scratch, inputs, ocr=ocr, offline=offline, check_profile=False)
        info = {"session": session, "inputs": [str(Path(i).resolve()) for i in inputs], "offline": offline,
                "ocr": ocr, "pages": summary.get("pages"), "bills": summary.get("invoices")}
        info_path.write_text(json.dumps(info, indent=1), encoding="utf-8")
    from .state import State
    with State(scratch, check_profile=False) as st:
        bills = st.bills()
    if not bills:
        raise SessionError("NO_BILLS", "no bills were found in those files")
    buyers = _buyers(bills)
    total, unread = sum(buyers.values()), buyers.get(None, 0)
    matches = match_companies(ts, buyers)
    loaded = [c["name"] for c in ts.companies()]
    if company:
        m = next((x for x in matches if x["company"] == company), None)
        if company not in loaded:
            raise SessionError("COMPANY_NOT_LOADED", f"{company!r} is not open in TallyPrime", {"loaded": loaded})
        m = m or {"company": company, "bills": 0, "gstins": []}
    elif len(matches) == 1:
        m = matches[0]
    else:
        code = "NO_COMPANY_MATCH" if not matches else "SEVERAL_COMPANIES_MATCH"
        return {"ok": True, "session": session, "status": "choose_company", "code": code, "bills": total,
                "buyer_gstins": {g or "unreadable": n for g, n in buyers.items()}, "matches": matches,
                "loaded": loaded,
                "ask": ("None of the open companies is the buyer on these bills. Which company are they for? (open it "
                        "in TallyPrime first)" if not matches else
                        "These bills are addressed to " + " and ".join(f"{x['company']} ({x['bills']})"
                                                                     for x in matches) + ". Which company?"),
                "then": f"tia start --session {session} --company \"<name>\""}
    if gstin:
        g = G.normalize(gstin)
        m = {**m, "gstins": [g], "bills": buyers.get(g, 0)}
    if len(m["gstins"]) > 1:
        return {"ok": True, "session": session, "status": "choose_registration", "code": "CHOOSE_REGISTRATION",
                "company": m["company"], "gstins": m["gstins"],
                "ask": f"Bills for {m['company']} name {len(m['gstins'])} of its GST registrations. Which GSTIN?",
                "then": f"start a batch per registration: tia start <folder> --company \"{m['company']}\" "
                        "--gstin <GSTIN>"}
    draft = build_profile(ts, m["company"], registration=(m["gstins"] or [None])[0],
                          default_voucher_type=voucher_type)
    d = session_dir(session)
    if (d / "firm_profile.draft.json").exists():
        (d / "firm_profile.draft.json").unlink()
    new_session(session, draft)
    info.update(company=m["company"])
    info_path.write_text(json.dumps(info, indent=1), encoding="utf-8")
    if draft["problems"]:
        return {"ok": True, "session": session, "status": "profile_incomplete", "code": "PROFILE_INCOMPLETE",
                "company": m["company"], "problems": draft["problems"],
                "purchase_voucher_types": draft["fields"]["purchase_voucher_types"]["value"],
                "ask": "Some firm details are missing: " + "; ".join(draft["problems"]),
                "then": f"tia start --session {session} --company \"{m['company']}\" --voucher-type \"<type>\" "
                        "(or fix it in Tally first)"}
    return {"ok": True, "session": session, "status": "confirm", "company": m["company"],
            "confirm_line": one_line(draft, m, total, unread), "pages": info.get("pages"), "bills": total,
            "then": f"on yes: tia start --session {session} --confirm"}


def confirm(session: str, *, ts) -> dict:
    """After the user's yes: lock, read the scans into the batch, validate, load Tally's lists."""
    scratch = scratch_name(session)
    info_path = session_dir(scratch) / "start.json"
    if not info_path.exists():
        raise SessionError("START_NOT_FOUND", f"batch {session!r} was not started with `tia start <folder>`")
    info = json.loads(info_path.read_text("utf-8"))
    if not info.get("company"):
        raise SessionError("SESSION_NOT_LOCKED", "no company chosen yet: run `tia start` with --company")
    meta = lock(session)["session"]
    cache = session_dir(scratch) / "ocr_cache"
    if cache.is_dir():
        shutil.copytree(cache, session_dir(session) / "ocr_cache", dirs_exist_ok=True)
    summary = extract_run(session, info["inputs"], ocr=info["ocr"], offline=info["offline"])
    from .posting import refresh_lists
    from .review import queue
    from .state import State
    with State(session) as st:
        L = refresh_lists(st, ts)
        q = queue(st, limit=200)
        sellers = sorted({(b.get("seller") or {}).get("gstin") for b in st.bills() if (b.get("seller") or {})
                          .get("gstin")})
    shutil.rmtree(session_dir(scratch), ignore_errors=True)
    steps = []
    if q["vision_allowed"] and q["count"]:
        steps.append(f"read the {q['count']} bill(s) in `tia review queue --session {session}` and pre-fill what you "
                     "can read (`tia state suggest … --source agent_vision`)")
    elif q["count"]:
        steps.append(f"offline batch: tell the user which {q['count']} bill(s) need values typed in the dashboard")
    steps.append(f"ledgers: for each supplier, `tia mapping apply` if known, else `tia tally history` (cite)")
    steps.append(f"open the review page: `tia dashboard --session {session}` (opens the default browser)")
    return {"ok": True, "session": session, "company": meta["company_name"], "gstin": meta["gstin"],
            "profile_hash": meta["firm_profile_sha256"][:12], "pages": summary.get("pages"),
            "bills": summary.get("invoices"), "triage": summary.get("triage"), "to_read": q["count"],
            "suppliers": len(sellers), "tally_ledgers": len(L["ledgers"]), "ai_next": steps}
