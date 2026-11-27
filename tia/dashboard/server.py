"""Live dashboard: the human cross-checks and approves bills here; the AI reads the same state.

Security
- binds 127.0.0.1 only; random token in the URL (?t=...) and required on every API call
  (X-TIA-Token header); Host header must be 127.0.0.1/localhost:<port> (DNS-rebinding guard);
- writes additionally require same-origin browser headers (Origin + Sec-Fetch-Site) and
  X-TIA-Click, i.e. they come from a click on this page. That keeps scripts and the agent
  from approving by accident. It cannot stop a determined local program that forges
  headers; the rule that only the user approves is also enforced by CLAUDE.md and by
  tia/state.py (approve/reject/override/edit refuse any actor but "user", and no CLI or MCP
  command can approve).
- every request re-checks the firm-profile hash (FIRM_PROFILE_TAMPERED stops the page).
"""
from __future__ import annotations

import json
import mimetypes
import re
import secrets
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import checks, ledgermap, posting
from ..session import SessionError, session_dir, value
from ..state import State, StateError
from ..tally.calibrate import calibration_passed
from ..tally.client import DEFAULT_HOST, DEFAULT_PORT

STATIC = Path(__file__).parent / "static"
BILL_KEYS_LIST = ("id", "pages", "page_refs", "invoice_no", "invoice_date", "total", "taxable_total", "status", "rev",
                  "source", "duplicate_of")


def _firm(profile: dict) -> dict:
    f = profile["fields"]
    return {k: (f.get(k) or {}).get("value") for k in
            ("company_name", "gstin", "state", "state_code", "round_off_ledger", "default_purchase_voucher_type",
             "tally_host", "tally_port", "books_from", "current_period_from", "current_period_to")}


def _tally_ledgers(st: State) -> dict | None:
    c = st.checks().get("tally_ledgers")
    return c["result"]["ledgers"] if c and c["ok"] else None


def bill_row(st: State, b: dict) -> dict:
    blk = st.blockers(b)
    return {**{k: b.get(k) for k in BILL_KEYS_LIST},
            "seller": (b.get("seller") or {}).get("name"), "seller_gstin": (b.get("seller") or {}).get("gstin"),
            "blockers": [f["code"] for f in blk],
            "warnings": sum(1 for f in b.get("flags", []) if f.get("severity") == "warn"),
            "suggestions": sum(1 for s in st.suggestions(b["id"], "pending")),
            "in_tally": bool(b.get("in_tally")), "triage": b.get("triage")}


def duplicates(bills: list[dict]) -> list[dict]:
    by_id = {b["id"]: b for b in bills}
    groups: dict[str, dict] = {}
    for b in bills:
        if b.get("duplicate_of") and b["duplicate_of"] in by_id:
            g = groups.setdefault(b["duplicate_of"], {"kind": "in_batch", "original": by_id[b["duplicate_of"]]["id"],
                                                      "bills": [b["duplicate_of"]]})
            g["bills"].append(b["id"])
            g["reason"] = next((f["msg"] for f in b["flags"] if f["code"] == "DUPLICATE"), "")
    out = list(groups.values())
    seen: set[frozenset] = set()
    for b in bills:
        for other in b.get("conflict_with") or []:
            pair = frozenset((b["id"], other))
            if other in by_id and pair not in seen:
                seen.add(pair)
                out.append({"kind": "conflict", "bills": sorted(pair, key=lambda i: by_id[i].get("seq", 0) or i),
                            "reason": "same seller GSTIN + invoice no, different amounts: you decide"})
    for b in bills:
        if b.get("in_tally"):
            out.append({"kind": "in_tally", "bills": [b["id"]], "tally": b["in_tally"]})
    for g in out:
        g["detail"] = [{"id": i, "pages": by_id[i].get("pages"), "page_images": by_id[i].get("page_images"),
                        "invoice_no": by_id[i].get("invoice_no"), "invoice_date": by_id[i].get("invoice_date"),
                        "total": by_id[i].get("total"), "taxable_total": by_id[i].get("taxable_total"),
                        "irn": by_id[i].get("irn"), "status": by_id[i]["status"],
                        "seller": (by_id[i].get("seller") or {}).get("name")} for i in g["bills"]]
    return out


def ready_to_post(st: State) -> dict:
    """Read-only: approved bills whose approval still matches the bill (changed bills drop out until re-approved).
    Posting itself is started from chat (`tia tally plan`, then `tia tally post --confirm`)."""
    ready, out = [], []
    for b in st.bills():
        if b["status"] not in ("approved", "posted"):
            continue
        bad = posting.approval_problem(st, b) if b["status"] == "approved" else None
        row = {"id": b["id"], "invoice_no": b.get("invoice_no"), "seller": (b.get("seller") or {}).get("name"),
               "total": b.get("total"), "status": b["status"], "post": b.get("post"),
               "mode": ((b.get("review") or {}).get("tally") or {}).get("mode"),
               "problem": {"code": bad[0], "msg": bad[1]} if bad else None}
        out.append(row)
        if b["status"] == "approved" and not bad and (b.get("post") or {}).get("status") not in ("unknown",):
            ready.append(row)
    total = sum(posting._p(r["total"]) for r in ready)
    from .. import money
    return {"company": _firm(st.profile)["company_name"], "count": len(ready), "total": money.fmt(total),
            "by_mode": {m: sum(1 for r in ready if r["mode"] == m) for m in posting.MODES},
            "bills": out, "how": "Posting is started from chat: ask the AI to post. It shows the plan and asks "
                                 "'Post N vouchers to <company>?' before anything is sent."}


def tally_view(st: State, b: dict) -> dict:
    """The bill's Tally side as the user sees (and approves) it, with ledger details and the agreed warnings."""
    L = posting.stored_lists(st)
    r = posting.resolve(b, L, posting.firm_of(st.profile))
    names = set()
    s = r["side"]
    for k in ("party_ledger", "purchase_ledger", "round_off_ledger"):
        if s.get(k):
            names.add(s[k])
    names |= {v for v in (s.get("tax_ledgers") or {}).values() if v}
    names |= {v for v in (s.get("charge_ledgers") or []) if v}
    names |= {i.get("purchase_ledger") for i in (s.get("items") or []) if i.get("purchase_ledger")}
    r["info"] = {n: posting.ledger_info(n, L) for n in names} if L else {}
    r["lists_at"] = (L or {}).get("at")
    r["godowns"] = (L or {}).get("godowns", [])
    r["voucher_types"] = [v["name"] for v in (L or {}).get("voucher_types", []) if v["parent"] == "Purchase"]
    return r


def bulk_candidates(st: State, ref_id: str) -> dict:
    """Bills the user may approve in one click after reviewing `ref_id` on its own: same seller GSTIN, status
    review, zero flags of any kind, no pending suggestions, and a Tally side with zero warnings."""
    ref = st.bill(ref_id)
    g = ((ref.get("seller") or {}).get("gstin") or "").upper()
    ev = next((e for e in st.events(bill_id=ref_id) if e["id"] == (ref.get("review") or {}).get("event_id")), None)
    why = None
    if ref["status"] not in ("approved", "posted") or not g:
        why = "approve this bill on its own first"
    elif not ev or (ev.get("payload") or {}).get("via") != "dashboard":
        why = "this bill was itself bulk-approved; review one bill from this supplier on its own"
    elif ref["status"] == "approved" and posting.approval_problem(st, ref):
        why = "this bill changed after approval"
    out = []
    if not why:
        pend = {s["bill_id"] for s in st.suggestions(status="pending")}
        for b in st.bills():
            if b["id"] == ref_id or b["status"] != "review" or ((b.get("seller") or {}).get("gstin") or "").upper() != g:
                continue
            if b.get("flags") or b["id"] in pend:
                continue
            tv = tally_view(st, b)
            if tv["warnings"]:
                continue
            out.append({"id": b["id"], "rev": b["rev"], "invoice_no": b.get("invoice_no"), "date": b.get("invoice_date"),
                        "total": b.get("total"), "mode": tv["side"].get("mode"), "side_digest": tv["digest"]})
    return {"ref": ref_id, "supplier": g, "why_not": why, "bills": out}


def bulk_approve(st: State, ref_id: str, picks: list[dict]) -> dict:
    cand = bulk_candidates(st, ref_id)
    if cand["why_not"]:
        raise StateError("BULK_NOT_ALLOWED", cand["why_not"])
    ok = {c["id"]: c for c in cand["bills"]}
    for p in picks:
        c = ok.get(p.get("id"))
        if not c or c["rev"] != p.get("rev") or c["side_digest"] != p.get("side_digest"):
            raise StateError("BULK_CHANGED", f"bill {p.get('id')} changed or is no longer zero-flag; nothing approved. "
                                             "Look at the list again.")
    done = []
    for p in picks:
        tv = tally_view(st, st.bill(p["id"]))
        done.append(st.approve(p["id"], p["rev"], actor="user", via="bulk", tally=tv["side"],
                               note=f"bulk: zero flags, same supplier as {ref_id} (reviewed on its own)"))
    return {"approved": [d["bill"] for d in done]}


def reviewed_suppliers(st: State) -> set[str]:
    """Sellers the user has looked at on their own: a bill of theirs approved one at a time in this batch, or a
    ledger mapping learned (only ever from such a bill) for this company."""
    out = set()
    for b in st.bills():
        g = ((b.get("seller") or {}).get("gstin") or "").upper()
        if not g or b["status"] not in ("approved", "posted"):
            continue
        eid = (b.get("review") or {}).get("event_id")
        ev = next((e for e in st.events(bill_id=b["id"], limit=200) if e["id"] == eid), None)
        if ev and (ev.get("payload") or {}).get("via") == "dashboard":
            out.add(g)
    from .. import mapping
    guid = (st.firm or {}).get("company_guid")
    if guid:
        out |= {g.upper() for g, e in mapping.load(guid)["suppliers"].items() if e.get("fields")}
    return out


def clean_candidates(st: State) -> dict:
    """"Approve all N clean bills": bills to review with zero flags of any kind, every key field confirmed by a
    second reading (triage auto_ok), nothing pending, a Tally side with zero warnings, from a supplier the user
    has already checked on its own. Each is approved as its own user event (via clean_all)."""
    pend = {x["bill_id"] for x in st.suggestions(status="pending")}
    known = reviewed_suppliers(st)
    ok, waiting = [], {}
    for b in st.bills():
        if (b["status"] != "review" or b.get("flags") or b["id"] in pend or b.get("triage") != "auto_ok"
                or b.get("duplicate_of")):
            continue
        tv = tally_view(st, b)
        if tv["warnings"]:
            continue
        g = ((b.get("seller") or {}).get("gstin") or "").upper()
        row = {"id": b["id"], "rev": b["rev"], "invoice_no": b.get("invoice_no"), "date": b.get("invoice_date"),
               "seller": (b.get("seller") or {}).get("name"), "total": b.get("total"),
               "mode": tv["side"].get("mode"), "side_digest": tv["digest"]}
        if g in known:
            ok.append(row)
        else:
            w = waiting.setdefault(g, {"seller": row["seller"], "gstin": g, "bills": [], "open_first": b["id"]})
            w["bills"].append(b["id"])
    from .. import money
    return {"bills": ok, "count": len(ok), "total": money.fmt(sum(posting._p(r["total"]) for r in ok)),
            "waiting": list(waiting.values())}


def approve_clean(st: State, picks: list[dict]) -> dict:
    """One click, one user approval event per bill; refused (nothing approved) if the list changed."""
    cand = {c["id"]: c for c in clean_candidates(st)["bills"]}
    if not picks:
        raise StateError("CLEAN_CHANGED", "no bills given")
    for p in picks:
        c = cand.get(p.get("id"))
        if not c or c["rev"] != p.get("rev") or c["side_digest"] != p.get("side_digest"):
            raise StateError("CLEAN_CHANGED", f"bill {p.get('id')} changed or is no longer clean; nothing approved. "
                                              "Look at the list again.")
    done = []
    for p in picks:
        tv = tally_view(st, st.bill(p["id"]))
        done.append(st.approve(p["id"], p["rev"], actor="user", via="clean_all", tally=tv["side"],
                               note="approve all clean bills: zero flags, key fields read twice, Tally side without "
                                    "warnings, supplier checked before"))
    return {"approved": [d["bill"] for d in done]}


STATUS_RANK = {"review": 0, "rejected": 1, "approved": 2, "posted": 3, "skipped": 4}
TRIAGE_RANK = {"blocked": 0, "needs_review": 1, "auto_ok": 2}


def review_order(b: dict) -> tuple:
    """Flagged bills first, then the clean ones, then decided ones; invoice order within each."""
    return (STATUS_RANK.get(b["status"], 5), TRIAGE_RANK.get(b.get("triage"), 1) if b["status"] == "review" else 0,
            0 if b["status"] != "review" or b.get("flags") else 1, b.get("seq") or 0, b["id"])


def search(st: State, kind: str, q: str, refetch: bool) -> dict:
    """Search the session's Tally lists. Nothing found: re-fetch from Tally once, then say it is missing."""
    L = posting.stored_lists(st)
    refetched = False
    if L is None or (refetch and not _hits(L, kind, q)):
        try:
            L = posting.refresh_lists(st)
            refetched = True
        except Exception as e:  # noqa: BLE001
            return {"results": [], "error": f"could not read Tally: {getattr(e, 'message', e)}"}
    hits = _hits(L, kind, q)
    out = {"results": hits[:40], "refetched": refetched, "lists_at": L.get("at")}
    if not hits and q.strip():
        out["missing"] = ("Not in Tally: tia never creates stock items or godowns; create it in Tally or pick "
                          "another" if kind in ("stock", "godown") else
                          "Not in Tally: will be created (only after you confirm in chat)")
    return out


def _hits(L: dict, kind: str, q: str) -> list[dict]:
    words = [w for w in q.lower().split() if w]

    def match(name: str) -> bool:
        return all(w in name.lower() for w in words)
    if kind == "stock":
        return [{"name": n, "info": {"unit": x["unit"], "hsn": x["hsn"], "group": x["parent"],
                                     "gst_rates": x["gst_rates"], "closing": x["closing"]}}
                for n, x in sorted(L["stock"].items()) if match(n)]
    if kind == "godown":
        return [{"name": g, "info": {}} for g in L["godowns"] if match(g)]
    return [{"name": n, "info": posting.ledger_info(n, L)} for n in sorted(L["ledgers"]) if match(n)]


class Handler(BaseHTTPRequestHandler):
    server_version = "tia-dashboard"
    session: str = ""
    token: str = ""
    port: int = 0

    def log_message(self, fmt, *args):  # quiet; the events table is the log
        pass

    # ---------------------------------------------------------------- helpers

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; "
                                                    "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _err(self, code: int, err_code: str, msg: str, detail=None):
        self._json({"ok": False, "code": err_code, "error": msg, **({"detail": detail} if detail else {})}, code)

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in (f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    def _token_ok(self, query: dict) -> bool:
        given = self.headers.get("X-TIA-Token") or (query.get("t") or [""])[0]
        return bool(given) and secrets.compare_digest(given, self.token)

    def _click_ok(self) -> bool:
        origin_ok = self.headers.get("Origin") in (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}")
        site_ok = self.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin"
        return origin_ok and site_ok and self.headers.get("X-TIA-Click") == "1"

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    # ---------------------------------------------------------------- GET

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._host_ok():
            return self._err(403, "BAD_HOST", "unexpected Host header")
        if u.path.startswith("/static/"):
            name = u.path[len("/static/"):]
            f = (STATIC / name).resolve()
            if STATIC.resolve() not in f.parents or not f.is_file():
                return self._err(404, "NOT_FOUND", "no such file")
            return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
        if not self._token_ok(q):
            return self._err(401, "BAD_TOKEN", "missing or wrong token; open the URL printed by `tia dashboard`")
        try:
            if u.path == "/":
                return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            m = re.fullmatch(r"/page/(p\d{4}\.png)", u.path)
            if m:
                f = session_dir(self.session) / "pages" / m.group(1)
                return self._send(200, f.read_bytes(), "image/png") if f.is_file() else \
                    self._err(404, "NOT_FOUND", "no such page")
            with State(self.session) as st:
                if u.path == "/api/messages":
                    from ..messages import catalogue
                    return self._json({"ok": True, "messages": catalogue()})
                if u.path == "/api/version":
                    return self._json({"ok": True, "version": st.version()})
                if u.path == "/api/state":
                    return self._json(self._state(st))
                m = re.fullmatch(r"/api/bill/([\w\-]+)", u.path)
                if m:
                    b = st.bill(m.group(1))
                    return self._json({"ok": True, "bill": b, "blockers": st.blockers(b), "tally": tally_view(st, b),
                                       "events": st.events(bill_id=b["id"], limit=100),
                                       "bulk": bulk_candidates(st, b["id"]) if b["status"] in ("approved", "posted")
                                       else None})
                if u.path == "/api/events":
                    return self._json({"ok": True, "events": st.events(since=int((q.get("since") or ["0"])[0]),
                                                                        limit=1000)})
                if u.path == "/api/ready":
                    return self._json({"ok": True, **ready_to_post(st)})
                if u.path == "/api/search":
                    return self._json({"ok": True, **search(st, (q.get("kind") or ["ledger"])[0],
                                                            (q.get("q") or [""])[0],
                                                            (q.get("refetch") or ["0"])[0] == "1")})
            return self._err(404, "NOT_FOUND", "no such endpoint")
        except SessionError as e:
            return self._err(409, e.code, e.message, e.detail)

    def _state(self, st: State) -> dict:
        bills = sorted(st.bills(), key=review_order)
        firm = _firm(st.profile)
        led = _tally_ledgers(st)
        meta_hash = st.profile_hash
        return {"ok": True, "overview": st.overview(), "bills": [bill_row(st, b) for b in bills],
                "duplicates": duplicates(bills), "ledgers": ledgermap.mapping(bills, led, firm),
                "firm": {"profile": st.profile, "hash": meta_hash, "locked": True},
                "suggestions": st.suggestions(status="pending"), "clean": clean_candidates(st)}

    # ---------------------------------------------------------------- POST

    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        if not self._host_ok():
            return self._err(403, "BAD_HOST", "unexpected Host header")
        if not self._token_ok({}):
            return self._err(401, "BAD_TOKEN", "missing or wrong token")
        if not self._click_ok():
            return self._err(403, "NOT_A_CLICK", "changes are made by clicking in the dashboard page")
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError):
            return self._err(400, "BAD_REQUEST", "body must be JSON")
        try:
            with State(self.session) as st:
                return self._json({"ok": True, **self._post(st, u.path, body)})
        except SessionError as e:  # StateError too
            return self._err(409, e.code, e.message, e.detail)
        except ValueError as e:  # MoneyError: bad or float amount
            return self._err(400, "BAD_VALUE", str(e))
        except Exception as e:  # noqa: BLE001 - the page always gets JSON back
            return self._err(500, "INTERNAL_ERROR", f"{type(e).__name__}: {e}")

    def _post(self, st: State, path: str, body: dict) -> dict:
        m = re.fullmatch(r"/api/bill/([\w\-]+)/(approve|reject|reopen|override|edit)", path)
        if m:
            bid, act = m.groups()
            if act == "approve":
                tv = tally_view(st, st.bill(bid))
                if body.get("side_digest") != tv["digest"]:
                    raise StateError("TALLY_SIDE_CHANGED", "the Tally side changed since you looked at it; check it "
                                                           "again and approve")
                blocks = [w for w in tv["warnings"] if w["severity"] == "block"]
                if blocks:
                    raise StateError("TALLY_SIDE_BLOCKED", "fix the Tally side first: "
                                     + "; ".join(f"{w['code']}: {w['msg']}" for w in blocks))
                return st.approve(bid, body.get("rev"), actor="user", note=body.get("note"), tally=tv["side"])
            if act == "reject":
                return st.reject(bid, body.get("rev"), actor="user", note=body.get("note") or "")
            if act == "reopen":
                return st.reopen(bid, actor="user", note=body.get("note"))
            if act == "override":
                return st.override(bid, body.get("rev"), body.get("code", ""), actor="user", note=body.get("note", ""))
            return st.edit(bid, body.get("rev"), body.get("field", ""), body.get("value"), actor="user",
                           note=body.get("note"))
        m = re.fullmatch(r"/api/suggestion/(\d+)", path)
        if m:
            return st.decide_suggestion(int(m.group(1)), body.get("rev"), accept=bool(body.get("accept")),
                                        actor="user")
        m = re.fullmatch(r"/api/bill/([\w\-]+)/not_stock", path)
        if m:   # once per supplier and company: "these are expenses/consumables, not stock"
            return st.set_not_stock(m.group(1), confirm=bool(body.get("confirm")), actor="user")
        if path == "/api/approve_clean":
            return approve_clean(st, body.get("bills") or [])
        if path == "/api/bulk_approve":
            return bulk_approve(st, body.get("ref", ""), body.get("bills") or [])
        if path == "/api/help":
            ctx = body.get("context") or {}
            return st.help_requested(body.get("bill_id"), {k: ctx[k] for k in list(ctx)[:12]})
        # review only: no run/post/check actions here; everything else is started from chat
        raise StateError("NOT_FOUND", f"no such action {path}")


def make_server(session: str, port: int = 0, token: str | None = None) -> ThreadingHTTPServer:
    State(session).close()  # refuse to start on an unlocked / tampered session
    handler = type("BoundHandler", (Handler,), {"session": session, "token": token or secrets.token_urlsafe(24)})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    handler.port = httpd.server_address[1]
    httpd.daemon_threads = True
    return httpd


def url_of(httpd: ThreadingHTTPServer) -> str:
    h = httpd.RequestHandlerClass
    return f"http://127.0.0.1:{h.port}/?t={h.token}"


def serve(session: str, port: int = 0, open_browser: bool = True, ready=None) -> None:
    httpd = make_server(session, port)
    url = url_of(httpd)
    if ready:
        ready(url)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    print(f"Dashboard for session {session}: {url}\n(Ctrl+C to stop)", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
