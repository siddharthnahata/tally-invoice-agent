"""Sessions and the locked firm profile (CLAUDE.md rule 9).

state/<session>/firm_profile.json  read-only once locked
state/<session>/session.json       holds the profile's SHA-256 and lock time
Every command calls `require_locked(session)` first: a changed profile -> FIRM_PROFILE_TAMPERED.
Changing firm or registration means a new session; the profile is never edited in place.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime
from pathlib import Path

from . import gstin as G
from .tally.client import home
from .tally.export import TallyError, TallySession


class SessionError(RuntimeError):
    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail or {}


MANDATORY = ["company_name", "company_guid", "gstin", "gst_registration_type", "state", "state_code",
             "pan", "fy_start", "books_from", "current_period_from", "current_period_to",
             "purchase_voucher_types", "default_purchase_voucher_type"]
OPTIONAL = ["legal_name", "trade_name", "address", "pincode", "gst_registration_name",
            "other_registrations", "round_off_ledger", "tax_ledger_map", "tally_version",
            "tally_host", "tally_port",
            # inventory (item-invoice mode): F11 features, godowns, Receipt Note types (detected, never linked)
            "inventory_on", "integrated_inventory", "discount_column_on", "cost_centres_on", "billwise_on",
            "batches_on", "godowns", "receipt_note_types"]


def state_dir() -> Path:
    return home() / "state"


def session_dir(session: str) -> Path:
    if not session or any(c in session for c in '\\/:*?"<>|') or session.startswith("."):
        raise SessionError("BAD_SESSION", f"invalid session id {session!r}")
    return state_dir() / session


def _f(value, source: str) -> dict:
    return {"value": value, "source": source if value not in (None, "", []) else "not set"}


def _canonical(profile: dict) -> bytes:
    return (json.dumps(profile, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ build

def build_profile(ts: TallySession, company: str, *, expect_name: str | None = None,
                  expect_gstin: str | None = None, registration: str | None = None,
                  user_values: dict | None = None, default_voucher_type: str | None = None) -> dict:
    """Fetch everything from Tally (read-only) and return a draft profile with sources."""
    comps = ts.companies()
    loaded = [c["name"] for c in comps]
    match = [c for c in comps if c["name"] == company]
    if not match:
        raise SessionError("COMPANY_NOT_LOADED", f"{company!r} is not loaded in Tally", {"loaded": loaded})
    c = match[0]
    if expect_name is not None and c["name"] != expect_name:
        raise SessionError("FIRM_MISMATCH", f"loaded company is {c['name']!r}, expected {expect_name!r}")

    regs = ts.gst_registrations(company)
    if registration:
        chosen = [r for r in regs if r["gstin"] == G.normalize(registration) or r["name"] == registration]
    elif expect_gstin:
        chosen = [r for r in regs if r["gstin"] == G.normalize(expect_gstin)]
    else:
        chosen = regs if len(regs) == 1 else []
    if regs and not chosen:
        raise SessionError("CHOOSE_REGISTRATION" if len(regs) > 1 and not expect_gstin else "FIRM_MISMATCH",
                           "the GST registration to use is ambiguous or does not match"
                           if not expect_gstin else
                           f"none of the company's GST registrations is {expect_gstin}",
                           {"registrations": [{"name": r["name"], "gstin": r["gstin"]} for r in regs]})
    reg = chosen[0] if chosen else None
    if expect_gstin and (reg is None or reg["gstin"] != G.normalize(expect_gstin)):
        raise SessionError("FIRM_MISMATCH", f"company GSTIN in Tally is "
                           f"{reg['gstin'] if reg else 'not set'}, expected {expect_gstin}")

    period_from, period_to = ts.current_period(company)
    vtypes = ts.voucher_types(company)
    purchase_types = [v["name"] for v in vtypes if v["parent"] == "Purchase"]
    default_vt = default_voucher_type or (purchase_types[0] if len(purchase_types) == 1 else None)
    if default_vt and default_vt not in purchase_types:
        raise SessionError("BAD_VOUCHER_TYPE", f"{default_vt!r} is not a voucher type with PARENT Purchase",
                           {"purchase_types": purchase_types})

    feats = ts.company_features(company)
    godowns = ts.godowns(company) if feats.get("inventory_on") else []
    receipt_note_types = [v["name"] for v in vtypes if v["parent"] == "Receipt Note"]

    gstin = reg["gstin"] if reg else None
    fields = {
        "company_name": _f(c["name"], "tally"),
        "company_guid": _f(c["guid"], "tally"),
        "gstin": _f(gstin, "tally"),
        "gst_registration_name": _f(reg["name"] if reg else None, "tally"),
        "gst_registration_type": _f(reg["registration_type"] if reg else None, "tally"),
        "state": _f((reg["state"] if reg else None) or c["state"], "tally"),
        "state_code": _f(G.state_code(gstin) if gstin else None, "derived"),
        "pan": _f(G.pan(gstin) if gstin else None, "derived"),
        "fy_start": _f(c["starting_from"], "tally"),
        "books_from": _f(c["books_from"], "tally"),
        "current_period_from": _f(period_from, "tally"),
        "current_period_to": _f(period_to, "tally"),
        "purchase_voucher_types": _f(purchase_types, "tally"),
        "default_purchase_voucher_type": _f(default_vt, "tally" if len(purchase_types) == 1 else "user"),
        "legal_name": _f(c["formal_name"], "tally"),
        "trade_name": _f(None, "tally"),
        "address": _f(c["address"], "tally"),
        "pincode": _f(c["pincode"], "tally"),
        "other_registrations": _f([{"name": r["name"], "gstin": r["gstin"]} for r in regs if r is not reg], "tally"),
        "round_off_ledger": _f(None, "tally"),
        "tax_ledger_map": _f(None, "tally"),
        "tally_version": _f(None, "tally"),
        "tally_host": _f(ts.host, "derived"),
        "tally_port": _f(ts.port, "derived"),
        **{k: _f(v, "tally") for k, v in feats.items()},
        "godowns": _f(godowns, "tally"),
        "receipt_note_types": _f(receipt_note_types, "tally"),
    }
    for k, v in (user_values or {}).items():
        if k not in fields:
            raise SessionError("BAD_FIELD", f"unknown profile field {k!r}")
        if fields[k]["source"] == "tally" and fields[k]["value"] not in (None, "", []):
            raise SessionError("BAD_FIELD", f"{k} came from Tally ({fields[k]['value']!r}); it cannot be overridden")
        fields[k] = _f(v, "user")

    problems = []
    for k in MANDATORY:
        if fields[k]["value"] in (None, "", []):
            problems.append(f"{k} is missing")
    if gstin:
        chk = G.check(gstin)
        if not chk.ok:
            problems.append(f"GSTIN fails validation: {chk.msg}")
        elif G.state_name(gstin) and fields["state"]["value"] and \
                G.state_name(gstin).lower() != str(fields["state"]["value"]).lower():
            problems.append(f"state {fields['state']['value']!r} does not match GSTIN state code "
                            f"{gstin[:2]} ({G.state_name(gstin)})")
    return {"schema": 1, "fields": fields, "problems": problems, "loaded_companies": loaded}


# ------------------------------------------------------------------ lock

def new_session(session: str, draft: dict) -> Path:
    d = session_dir(session)
    if (d / "session.json").exists():
        raise SessionError("SESSION_EXISTS", f"session {session!r} already exists; start a new one")
    d.mkdir(parents=True, exist_ok=True)
    (d / "firm_profile.draft.json").write_text(_canonical(draft).decode("utf-8"), encoding="utf-8")
    return d


def lock(session: str) -> dict:
    d = session_dir(session)
    draft_path = d / "firm_profile.draft.json"
    if (d / "session.json").exists():
        raise SessionError("SESSION_EXISTS", f"session {session!r} is already locked")
    if not draft_path.exists():
        raise SessionError("NO_DRAFT", f"no draft profile for session {session!r}; run `tia session new` first")
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    if draft.get("problems"):
        raise SessionError("PROFILE_INCOMPLETE", "the profile has problems and cannot be locked",
                           {"problems": draft["problems"]})
    locked_at = datetime.now().isoformat(timespec="seconds")
    profile = {"schema": draft["schema"], "fields": draft["fields"], "locked_at": locked_at}
    data = _canonical(profile)
    path = d / "firm_profile.json"
    path.write_bytes(data)
    os.chmod(path, stat.S_IREAD)
    f = profile["fields"]
    meta = {"session": session, "locked_at": locked_at, "firm_profile_sha256": sha256(data),
            "company_name": f["company_name"]["value"], "company_guid": f["company_guid"]["value"],
            "gstin": f["gstin"]["value"]}
    (d / "session.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    draft_path.unlink()
    return {"profile": profile, "session": meta}


def require_locked(session: str) -> tuple[dict, dict]:
    """Every command calls this first. Returns (profile, session meta)."""
    d = session_dir(session)
    try:
        meta = json.loads((d / "session.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SessionError("SESSION_NOT_LOCKED", f"session {session!r} has no locked firm profile; "
                           "run `tia session new` and `tia session lock` first") from None
    try:
        data = (d / "firm_profile.json").read_bytes()
    except FileNotFoundError:
        raise SessionError("FIRM_PROFILE_TAMPERED", "firm_profile.json is missing") from None
    if sha256(data) != meta.get("firm_profile_sha256"):
        raise SessionError("FIRM_PROFILE_TAMPERED",
                           "firm_profile.json changed after it was locked; start a new session "
                           "(`tia session new`) instead of editing it")
    return json.loads(data), meta


def value(profile: dict, key: str):
    return profile["fields"][key]["value"]


def short_hash(meta: dict) -> str:
    return meta["firm_profile_sha256"][:12]


def firm_in_tally(ts: TallySession, profile: dict) -> dict:
    """Re-fetch from Tally before every post batch. Raises FIRM_CHANGED_IN_TALLY on any difference."""
    name, guid, gstin = value(profile, "company_name"), value(profile, "company_guid"), value(profile, "gstin")
    problems = []
    comps = ts.companies()
    by_guid = [c for c in comps if c["guid"] == guid]
    if not by_guid:
        problems.append(f"company with GUID {guid} is no longer loaded")
    elif by_guid[0]["name"] != name:
        problems.append(f"company name changed: {by_guid[0]['name']!r} (locked: {name!r})")
    if by_guid and by_guid[0]["name"] == name:
        regs = ts.gst_registrations(name)
        if gstin not in [r["gstin"] for r in regs]:
            problems.append(f"GSTIN {gstin} is no longer a registration of {name!r}")
        cur = ts.current_company(name)
        if cur != name:
            problems.append(f"SVCURRENTCOMPANY resolves to {cur!r}, not {name!r}")
    if problems:
        raise SessionError("FIRM_CHANGED_IN_TALLY", "; ".join(problems),
                           {"loaded": [c["name"] for c in comps]})
    return {"ok": True, "company": name, "guid": guid, "gstin": gstin,
            "loaded_companies": [c["name"] for c in comps]}


def render_profile(profile: dict, meta: dict | None = None) -> str:
    """Human card for the terminal / chat."""
    f = profile["fields"]
    badge = f"Locked 🔒 since {meta['locked_at']} · sha256 {meta['firm_profile_sha256'][:12]}" if meta \
        else "DRAFT (not locked)"
    lines = [f"Firm profile · {badge}", ""]
    for group, keys in (("Mandatory", MANDATORY), ("Optional", OPTIONAL)):
        lines.append(group)
        for k in keys:
            v = f[k]["value"]
            shown = ", ".join(map(str, v)) if isinstance(v, list) and v and not isinstance(v[0], dict) else \
                (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) and v else
                 ("not set" if v in (None, "", []) else str(v)))
            lines.append(f"  {k:<30} {shown:<40} [{f[k]['source']}]")
        lines.append("")
    for p in profile.get("problems", []):
        lines.append(f"  ✗ {p}")
    return "\n".join(lines).rstrip() + "\n"
