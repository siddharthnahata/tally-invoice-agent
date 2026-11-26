"""GST portal checks through GSTPilot's `gstp` sidecar (GSTR-2B + seller GSTIN lookup), minimal.

`tia portal check --session S` runs `gstp run` ONCE, so the user logs in (and solves one captcha) once:
  gstp run --expect-gstin <locked firm GSTIN> --fetch-2b --periods <bill months + next 2> --lookup <sellers> --out F
gstp opens a visible Chromium; the user types username, password, captcha and OTP there. tia never sees them.

Contract: GSTPilot branch feat/gstp-cli, docs/gstp-output.schema.json (schema "gstp/1"). The --out file is written
on every exit; `exit_code` equals the process exit code: 0 ok, 1 error, 3 window closed, 4 login timed out,
5 wrong client, 6 session expired, 7 portal blocked, 8 partial result. `logout_confirmed: false` means the portal
session may still be open.

What tia does with the result (mechanical only; the agent resolves everything else):
  - seller GSTIN: status_class -> b["seller_status"] (validation maps it: active ok; cancelled on/before the bill
    date = block; suspended/other = warn). A failed lookup is "Couldn't check", never "Invalid". Cached 7 days.
  - GSTR-2B: a bill is "Matched" only on an EXACT match in its window (bill month + next 2): same supplier GSTIN,
    and the same normalised invoice no or the same IRN, and total, taxable and tax each within ₹1, with exactly
    one such 2B row and that row matching no other bill. Everything else: `tia 2b unmatched` / `tia 2b show`.
  - 2B results are warnings/badges only; they never block.
Data kept: the session's 2B rows in state/<S>/portal/2b.json (needed by `tia 2b show`), removed by
`tia portal purge`; the raw gstp output is deleted after reading unless --keep-raw (the user opted in).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import gstin as G
from . import money
from .session import SessionError, require_locked, session_dir, state_dir, value
from .state import State

CACHE_DAYS = 7
WINDOW_AHEAD = 2
TOL = 100  # paise: ₹1
LOGOUT_WARNING = "Portal session may still be open — log out on the GST portal or wait for it to expire."
EXIT = {
    0: (None, None),
    1: ("GSTP_ERROR", "gstp failed: {message}"),
    3: ("PORTAL_WINDOW_CLOSED", "The portal window was closed before gstp finished. Run `tia portal check` again "
                                "and leave the window open; it closes by itself."),
    4: ("PORTAL_LOGIN_TIMEOUT", "Login on the GST portal was not completed in time. Run it again and log in "
                                "(username, password, captcha) within the time shown."),
    5: ("PORTAL_WRONG_CLIENT", "The portal login was for a different GSTIN than this session's firm ({firm}). "
                               "Nothing from that login was used. Log in with {firm}'s credentials."),
    6: ("PORTAL_SESSION_EXPIRED", "The portal session expired during the run. What was fetched before is used; "
                                  "run it again for the rest."),
    7: ("PORTAL_BLOCKED", "The GST portal refused access (access denied / blocked). Wait a while and try again; "
                          "what was fetched before is used."),
    8: ("PORTAL_PARTIAL", "Some items failed (see each one's message); the rest is used."),
}


class PortalError(SessionError):
    pass


# ------------------------------------------------------------------ gstp command

def gstp_command() -> list[str]:
    """TIA_GSTP (a path to gstp / gstp.js, or a JSON list), else state/portal.json {"gstp": [...]}, else PATH."""
    env = os.environ.get("TIA_GSTP")
    cfg = state_dir() / "portal.json"
    cmd = None
    if env:
        cmd = json.loads(env) if env.strip().startswith("[") else [env]
    elif cfg.exists():
        cmd = json.loads(cfg.read_text("utf-8")).get("gstp")
        cmd = [cmd] if isinstance(cmd, str) else cmd
    elif shutil.which("gstp"):
        cmd = [shutil.which("gstp")]
    if not cmd:
        raise PortalError("GSTP_NOT_INSTALLED",
                          "gstp (GSTPilot's portal sidecar, branch feat/gstp-cli) is not installed or not configured. "
                          "Ask the user before installing gstp, Node or Chromium; then set TIA_GSTP or "
                          'state/portal.json {"gstp": ["node", "<path>/cli/gstp.js"]}.')
    if len(cmd) == 1 and cmd[0].lower().endswith(".js"):
        cmd = ["node", cmd[0]]
    return cmd


# ------------------------------------------------------------------ periods / lookups

def _month(d: str | None) -> date | None:
    try:
        return date.fromisoformat(d).replace(day=1) if d else None
    except ValueError:
        return None


def _add(m: date, n: int) -> date:
    y, mo = divmod(m.month - 1 + n, 12)
    return date(m.year + y, mo + 1, 1)


def _p(m: date) -> str:
    return f"{m.month:02d}{m.year}"


def window(invoice_date: str | None) -> list[str]:
    m = _month(invoice_date)
    return [_p(_add(m, i)) for i in range(WINDOW_AHEAD + 1)] if m else []


def periods_for(bills: list[dict], today: date) -> list[str]:
    """Bill months + next 2, earliest bill month FIRST (gstp opens the 2B page with it), no future months."""
    months = sorted({m for b in bills if (m := _month(b.get("invoice_date")))})
    if not months:
        return []
    cur = today.replace(day=1)
    rest = sorted({_add(m, i) for m in months for i in range(WINDOW_AHEAD + 1)} - {months[0]})
    return [_p(months[0])] + [_p(m) for m in rest if m <= cur]


def _active(st: State) -> list[dict]:
    return [b for b in st.bills() if b["status"] not in ("rejected", "skipped")]


def _seller(b: dict) -> str:
    return G.normalize((b.get("seller") or {}).get("gstin") or "")


def cache_path() -> Path:
    return state_dir() / "portal_gstin_cache.json"


def load_cache() -> dict:
    p = cache_path()
    return json.loads(p.read_text("utf-8")) if p.exists() else {}


def fresh(entry: dict | None, now: datetime) -> bool:
    try:
        return bool(entry) and now - datetime.fromisoformat(entry["fetched_at"][:19]) < timedelta(days=CACHE_DAYS)
    except (KeyError, ValueError):
        return False


def gstin_summary(r: dict) -> dict:
    """Only what tia uses from a gstp gstinResult (no raw record, no personal data)."""
    d = r.get("details") or {}
    return {"status": r.get("status"), "reason": r.get("reason"), "message": r.get("message"),
            "fetched_at": r.get("fetched_at") or datetime.now().isoformat(timespec="seconds"),
            "status_class": d.get("status_class"), "portal_status": d.get("status"),
            "cancellation_date": d.get("cancellation_date"), "legal_name": d.get("legal_name"),
            "trade_name": d.get("trade_name"), "state": d.get("state"), "taxpayer_type": d.get("taxpayer_type"),
            "filing_frequency": r.get("filing_frequency") or d.get("filing_frequency")}


# ------------------------------------------------------------------ 2B rows

def _amt(v) -> int | None:
    if v is None:
        return None
    return money.to_paise(Decimal(str(v)).quantize(Decimal("0.01")))


def rows_from(out: dict) -> tuple[dict, list[dict]]:
    periods, rows = {}, []
    for p, per in (out.get("gstr2b") or {}).items():
        periods[p] = {"status": per.get("status"), "message": per.get("message"),
                      "generated_on": per.get("generated_on")}
        if per.get("status") != "ok":
            continue
        for sec in ("b2b", "b2ba", "cdnr", "cdnra"):
            for i, d in enumerate(per.get(sec) or []):
                rows.append({"row": f"{p}/{sec}/{i + 1}", "period": p, "section": sec,
                             "supplier_gstin": G.normalize(d.get("supplier_gstin") or ""),
                             "supplier_name": d.get("supplier_name"), "doc_type": d.get("doc_type"),
                             "doc_number": d.get("doc_number"), "doc_date": d.get("doc_date"),
                             "irn": d.get("irn"), "note_type": d.get("note_type"),
                             "original_doc_number": d.get("original_doc_number"),
                             "reverse_charge": d.get("reverse_charge"), "itc_available": d.get("itc_available"),
                             "itc_unavailable_reason": d.get("itc_unavailable_reason"),
                             "supplier_filed_on": d.get("supplier_filed_on"),
                             **{k: money.fmt(_amt(d.get(k))) if d.get(k) is not None else None
                                for k in ("doc_value", "taxable_value", "igst", "cgst", "sgst", "cess")}})
    return periods, rows


def norm_no(s: str | None) -> str:
    return "".join((s or "").upper().split())


def _tax(x: dict, keys=("igst", "cgst", "sgst", "cess")) -> int:
    return sum(money.to_paise(x[k]) for k in keys if x.get(k) not in (None, ""))


def exact(b: dict, r: dict) -> bool:
    if r["section"] not in ("b2b", "b2ba") or r["doc_type"] != "invoice" or r["supplier_gstin"] != _seller(b):
        return False
    same_no = norm_no(r["doc_number"]) and norm_no(r["doc_number"]) == norm_no(b.get("invoice_no"))
    same_irn = r.get("irn") and b.get("irn") and r["irn"].strip().lower() == str(b["irn"]).strip().lower()
    if not (same_no or same_irn):
        return False
    try:
        pairs = [(money.to_paise(b["total"]), money.to_paise(r["doc_value"])),
                 (money.to_paise(b["taxable_total"]), money.to_paise(r["taxable_value"])),
                 (_tax(b), _tax(r))]
    except (KeyError, TypeError, ValueError):
        return False
    return all(abs(x - y) <= TOL for x, y in pairs)


def match(bills: list[dict], periods: dict, rows: list[dict]) -> dict[str, dict]:
    hits = {b["id"]: [r for r in rows if r["period"] in window(b.get("invoice_date")) and exact(b, r)] for b in bills}
    used: dict[str, list[str]] = {}
    for bid, rs in hits.items():
        for r in rs:
            used.setdefault(r["row"], []).append(bid)
    out = {}
    for b in bills:
        rs, w = hits[b["id"]], window(b.get("invoice_date"))
        missing = [p for p in w if (periods.get(p) or {}).get("status") != "ok"]
        if len(rs) == 1 and used[rs[0]["row"]] == [b["id"]]:
            out[b["id"]] = {"status": "matched", "row": rs[0]["row"], "period": rs[0]["period"], "window": w}
        else:
            why = ("2 or more 2B rows match exactly" if len(rs) > 1 else
                   "the matching 2B row also matches another bill" if rs else
                   "no exact match in the fetched periods")
            out[b["id"]] = {"status": "unmatched", "why": why, "window": w, "not_fetched": missing}
    return out


def badges(gst: dict | None, m: dict | None) -> list[dict]:
    out = []
    if gst:
        cls = gst.get("status_class")
        if gst.get("status") == "error" or (gst.get("status") == "ok" and not cls):
            out.append({"label": "GSTIN: couldn't check", "kind": "info"})
        elif gst.get("status") == "not_found":
            out.append({"label": "GSTIN not found on the portal", "kind": "warn"})
        elif cls == "active":
            out.append({"label": "GSTIN active", "kind": "ok"})
        elif cls == "cancelled":
            out.append({"label": f"GSTIN cancelled {gst.get('cancellation_date') or '(date unknown)'}", "kind": "bad"})
        else:
            out.append({"label": f"GSTIN {cls}", "kind": "warn"})
    if m:
        if m["status"] == "matched":
            out.append({"label": f"2B: Matched {m['period'][:2]}-{m['period'][2:]}", "kind": "ok"})
        elif m.get("not_fetched"):
            out.append({"label": "2B: not found yet (" + ", ".join(f"{p[:2]}-{p[2:]}" for p in m["not_fetched"])
                        + " not available)", "kind": "info"})
        else:
            out.append({"label": "2B: not matched", "kind": "warn"})
    return out


def seller_status(gst: dict | None) -> dict | None:
    """For validate.registration_status. None (no change) when the lookup could not check."""
    if not gst or gst.get("status") == "error":
        return None
    if gst.get("status") == "not_found":
        return {"status_class": "not_found", "checked_at": gst["fetched_at"], "source": "gstp"}
    if not gst.get("status_class"):
        return None
    return {"status_class": gst["status_class"], "cancelled_on": gst.get("cancellation_date"),
            "portal_status": gst.get("portal_status"), "checked_at": gst["fetched_at"], "source": "gstp"}


# ------------------------------------------------------------------ store

def store_path(session: str) -> Path:
    return session_dir(session) / "portal" / "2b.json"


def load_2b(session: str) -> dict:
    p = store_path(session)
    return json.loads(p.read_text("utf-8")) if p.exists() else {"periods": {}, "rows": []}


def apply_results(session: str, periods: dict, rows: list[dict], gst: dict[str, dict]) -> dict:
    """Merge fetched periods into the session's 2B store, then badge / match every active bill."""
    store = load_2b(session)
    for p, per in periods.items():
        if per["status"] == "ok" or p not in store["periods"] or store["periods"][p]["status"] != "ok":
            store["periods"][p] = per
            if per["status"] == "ok":
                store["rows"] = [r for r in store["rows"] if r["period"] != p]
    store["rows"] += [r for r in rows if store["periods"][r["period"]]["status"] == "ok"
                      and r["row"] not in {x["row"] for x in store["rows"]}]
    store["at"] = datetime.now().isoformat(timespec="seconds")
    p = store_path(session)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(store, indent=1, ensure_ascii=False), encoding="utf-8")
    counts = {"matched": 0, "unmatched": 0, "status_changed": 0}
    with State(session) as st:
        bills = _active(st)
        m = match(bills, store["periods"], store["rows"]) if store["periods"] else {}
        for b in bills:
            g = gst.get(_seller(b))
            mm = m.get(b["id"])
            if mm:
                counts[mm["status"]] += 1
            portal = {"gstin": g, "2b": mm, "at": store["at"]}
            if st.portal_update(b["id"], portal, badges(g, mm), seller_status(g)):
                counts["status_changed"] += 1
        st.record_check("portal", True, {"periods": store["periods"], **counts},
                        summary={k: v for k, v in counts.items()})
    return {"periods": store["periods"], "rows": len(store["rows"]), **counts}


# ------------------------------------------------------------------ run

def check(session: str, *, timeout: int = 600, refresh: bool = False, keep_raw: bool = False,
          today: date | None = None, runner=subprocess.run) -> dict:
    profile, _ = require_locked(session)
    firm = G.normalize(value(profile, "gstin") or "")
    if not G.is_valid(firm):
        raise PortalError("FIRM_GSTIN_MISSING", "the locked firm profile has no valid GSTIN for --expect-gstin")
    today = today or date.today()
    now = datetime.now()
    with State(session) as st:
        bills = _active(st)
    if not bills:
        raise PortalError("NO_BILLS", "no bills to check in this session")
    periods = periods_for(bills, today)
    cache = load_cache()
    sellers = sorted({g for b in bills if G.is_valid(g := _seller(b))})
    lookup = [g for g in sellers if refresh or not fresh(cache.get(g), now)]
    cmd = gstp_command()
    pdir = session_dir(session) / "portal"
    pdir.mkdir(parents=True, exist_ok=True)
    out_file = pdir / f"gstp_{now:%Y%m%d_%H%M%S}.json"
    args = ["run", "--expect-gstin", firm, "--out", str(out_file), "--timeout", str(timeout)]
    if periods:
        args += ["--fetch-2b", "--periods", ",".join(periods)]
    if lookup:
        args += ["--lookup", ",".join(lookup)]
    log = pdir / f"gstp_{now:%Y%m%d_%H%M%S}.log"
    with open(log, "w", encoding="utf-8") as lf:
        try:
            proc = runner(cmd + args, stdout=lf, stderr=subprocess.STDOUT, timeout=timeout + 900)
            rc = proc.returncode
        except FileNotFoundError as e:
            raise PortalError("GSTP_NOT_INSTALLED", f"could not start gstp ({cmd[0]}): {e}") from e
        except subprocess.TimeoutExpired as e:
            raise PortalError("GSTP_TIMEOUT", f"gstp did not finish within {timeout + 900}s") from e
    if not out_file.exists():
        raise PortalError("GSTP_NO_OUTPUT", f"gstp exited {rc} without writing {out_file.name}; see {log}")
    out = json.loads(out_file.read_text("utf-8"), parse_float=Decimal)
    if not keep_raw:
        out_file.unlink()
    if out.get("schema") != "gstp/1":
        raise PortalError("GSTP_BAD_OUTPUT", f"unexpected gstp output schema {out.get('schema')!r} (need gstp/1)")
    code = out.get("exit_code", rc)
    warnings = list(out.get("warnings") or [])
    if out.get("logout_confirmed") is False and not any("may still be open" in w for w in warnings):
        warnings.append(LOGOUT_WARNING)
    logged = G.normalize(out.get("logged_in_gstin") or "")
    wrong = code == 5 or (logged and logged != firm)
    err_code, msg = EXIT.get(code, ("GSTP_ERROR", "gstp exited with an unknown code {code}: {message}"))
    result = {"ok": code == 0 and not wrong, "exit_code": code, "logout_confirmed": out.get("logout_confirmed"),
              "periods_asked": periods, "lookups_asked": lookup, "from_cache": [g for g in sellers if g not in lookup],
              "warnings": warnings, "log": str(log), "raw_kept": str(out_file) if keep_raw else None}
    if wrong:
        err_code, msg = EXIT[5]
        result.update(code=err_code, error=msg.format(firm=firm), used="nothing")
        return result
    if err_code:
        result.update(code=err_code, error=msg.format(firm=firm, message=out.get("message"), code=code))
    # GSTIN results: ok / not_found are answers (cached); error = couldn't check (not cached, never "invalid")
    for g, r in (out.get("gstin") or {}).items():
        s = gstin_summary(r)
        if s["status"] in ("ok", "not_found"):
            cache[G.normalize(g)] = s
        result.setdefault("lookups", {})[G.normalize(g)] = s["status"]
    cp = cache_path()
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps(cache, indent=1, ensure_ascii=False), encoding="utf-8")
    gst = {g: cache[g] for g in sellers if g in cache and fresh(cache[g], now)}
    for g, r in (out.get("gstin") or {}).items():
        if (s := gstin_summary(r))["status"] == "error":
            gst[G.normalize(g)] = s
    per, rows = rows_from(out)
    result["applied"] = apply_results(session, per, rows, gst)
    return result


def purge(session: str) -> dict:
    d = session_dir(session) / "portal"
    gone = []
    if d.exists():
        for f in d.iterdir():
            if f.name == "2b.json" or f.name.startswith("gstp_"):
                f.unlink()
                gone.append(f.name)
    return {"ok": True, "deleted": gone}


# ------------------------------------------------------------------ agent views

def unmatched(session: str) -> dict:
    store = load_2b(session)
    with State(session) as st:
        bills = _active(st)
    out = []
    for b in bills:
        m = ((b.get("portal") or {}).get("2b")) or None
        if m and m.get("status") == "matched":
            continue
        g = _seller(b)
        cands = [r for r in store["rows"] if r["supplier_gstin"] == g and r["period"] in window(b.get("invoice_date"))]
        out.append({"bill": b["id"], "status": b["status"], "seller": (b.get("seller") or {}).get("name"),
                    "seller_gstin": g, "invoice_no": b.get("invoice_no"), "date": b.get("invoice_date"),
                    "irn": b.get("irn"), "total": b.get("total"), "taxable": b.get("taxable_total"),
                    "tax": money.fmt(_tax(b)), "window": window(b.get("invoice_date")),
                    "why": (m or {}).get("why", "portal check not run for this bill"),
                    "not_fetched": (m or {}).get("not_fetched", window(b.get("invoice_date"))),
                    "same_supplier_rows_in_window": len(cands)})
    return {"ok": True, "unmatched": out, "count": len(out), "periods": store["periods"],
            "next": "for each, run `tia 2b show --supplier <GSTIN>` and cite the 2B row (its `row` id) when you "
                    "tell the user what it is; tia never marks these Matched"}


def show(session: str, supplier: str) -> dict:
    g = G.normalize(supplier)
    store = load_2b(session)
    with State(session) as st:
        bills = [{"bill": b["id"], "invoice_no": b.get("invoice_no"), "date": b.get("invoice_date"),
                  "total": b.get("total"), "taxable": b.get("taxable_total"), "tax": money.fmt(_tax(b)),
                  "irn": b.get("irn"), "2b": ((b.get("portal") or {}).get("2b"))}
                 for b in _active(st) if _seller(b) == g]
    rows = [r for r in store["rows"] if r["supplier_gstin"] == g]
    matched = {(x["2b"] or {}).get("row") for x in bills if (x["2b"] or {}).get("status") == "matched"}
    for r in rows:
        r["matched_bill"] = next((x["bill"] for x in bills if (x["2b"] or {}).get("row") == r["row"]), None) \
            if r["row"] in matched else None
    gst = load_cache().get(g)
    return {"ok": True, "supplier": g, "gstin_lookup": gst, "periods": store["periods"], "rows": rows,
            "bills": bills}
