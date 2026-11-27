"""`tia` command line. Contract: every command prints exactly ONE JSON object to stdout
({"ok": true, ...} or {"ok": false, "code": ..., "error": ...}); anything meant for a
human reading the terminal goes to stderr. Exit code 0 when ok, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .tally.client import DEFAULT_HOST, DEFAULT_PORT, home


def _emit(obj: dict) -> int:
    if not obj.get("ok") and obj.get("code") and "say" not in obj:
        from .messages import explain       # the plain sentence + exact fix steps to read to the user
        obj = {**obj, **explain(obj["code"], obj.get("error"))}
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return 0 if obj.get("ok") else 1


def cmd_version(args) -> dict:
    return {"ok": True, "command": "version", "version": __version__}


def cmd_tally_probe(args) -> dict:
    from .tally.probe import findings_table, probe
    out = Path(args.out) if args.out else home() / "tests" / "fixtures" / "tally_live"
    s = probe(out, company=args.company, month=args.month, host=args.host, port=args.port,
              timeout=args.timeout)
    if s.get("probes"):
        print(findings_table(s), file=sys.stderr)
        print(f"\nFull findings: {s['findings_md']}", file=sys.stderr)
    result = {"command": "tally probe", **{k: v for k, v in s.items() if k != "probes"}}
    result["probes"] = [{"key": r["key"], "ok": r["ok"], "error": r["error"], "objects": r["objects"]}
                        for r in s.get("probes", [])]
    if not s["ok"]:
        result.setdefault("code", "TALLY_PROBE_FAILED")
    return result


def _ts(args, capture: str | None = None, keep_company: str | None = None):
    from .tally.export import TallySession
    return TallySession(host=args.host, port=args.port, timeout=args.timeout,
                        capture_dir=Path(capture) if capture else None, capture_keep_company=keep_company)


def cmd_session_new(args) -> dict:
    from .session import build_profile, new_session, render_profile
    user_values = {}
    for kv in args.set or []:
        k, _, v = kv.partition("=")
        user_values[k.strip()] = v.strip()
    draft = build_profile(_ts(args), args.company, expect_name=args.expect_name, expect_gstin=args.expect_gstin,
                          registration=args.registration, user_values=user_values,
                          default_voucher_type=args.voucher_type)
    d = new_session(args.id, draft)
    print(render_profile(draft), file=sys.stderr)
    return {"ok": not draft["problems"], "command": "session new", "session": args.id,
            "status": "draft" if not draft["problems"] else "incomplete",
            "draft": str(d / "firm_profile.draft.json"), "problems": draft["problems"],
            "fields": {k: v for k, v in draft["fields"].items()},
            "next": f"show the profile to the user; on confirmation run: tia session lock --session {args.id} --confirm",
            **({"code": "PROFILE_INCOMPLETE"} if draft["problems"] else {})}


def cmd_session_lock(args) -> dict:
    from .session import lock, render_profile
    if not args.confirm:
        return {"ok": False, "code": "CONFIRM_REQUIRED", "error": "locking needs --confirm after the user has "
                "seen and confirmed the profile"}
    r = lock(args.session)
    print(render_profile(r["profile"], r["session"]), file=sys.stderr)
    return {"ok": True, "command": "session lock", **r["session"]}


def cmd_session_show(args) -> dict:
    from .session import render_profile, require_locked
    profile, meta = require_locked(args.session)
    print(render_profile(profile, meta), file=sys.stderr)
    return {"ok": True, "command": "session show", **meta, "fields": profile["fields"]}


def cmd_extract(args) -> dict:
    from .extract import run
    from .session import require_locked, short_hash
    _profile, meta = require_locked(args.session)  # FIRM_PROFILE_TAMPERED / not locked -> refuse
    summary = run(args.session, args.inputs, ocr=args.ocr, offline=args.offline, force=args.force)
    print(f"\n{summary['pages']} pages -> {summary['invoices']} invoices "
          f"({summary['duplicates']} duplicates, {summary['multi_page']} multi-page). "
          f"QR decoded on {summary['qr_decoded_pages']} pages.", file=sys.stderr)
    if summary.get("triage"):
        print("Triage: " + ", ".join(f"{v} {k}" for k, v in summary["triage"].items()), file=sys.stderr)
    return {"ok": True, "command": "extract", "session": args.session, "profile_hash": short_hash(meta),
            **summary, "next": "open the dashboard (tia dashboard --session S); agent vision pass on blocked bills"}


def cmd_validate(args) -> dict:
    from .state import State
    from .validate import run_session
    with State(args.session) as st:
        counts = run_session(st)
        sugg = len(st.suggestions(status="pending"))
    print("Triage: " + ", ".join(f"{v} {k}" for k, v in counts.items())
          + f"; {sugg} suggestion(s) pending in the dashboard", file=sys.stderr)
    return {"ok": True, "command": "validate", "session": args.session, "triage": counts,
            "pending_suggestions": sugg}


def cmd_report(args) -> dict:
    from .report import run
    r = run(args.session, args.out)
    print(f"Report: {r['xlsx']}", f"Audit log: {r['audit_log']}", sep="\n", file=sys.stderr)
    return {"ok": True, "command": "report", "session": args.session, **r}


def cmd_state_summary(args) -> dict:
    from .state import State
    with State(args.session) as st:
        s = st.summary(last=args.last)
    o = s
    print(f"Session {s['session']} (profile {s['profile_hash']}): {s['bills']} bills: "
          + ", ".join(f"{v} {k}" for k, v in s["by_status"].items() if v)
          + f"; {len(s['blockers'])} blockers; {s['pending_suggestions']} AI suggestions pending", file=sys.stderr)
    for e in o["recent_events"][-10:]:
        print(f"  #{e['id']} {e['ts'][11:]} {e['actor']:6} {e['bill_id'] or '':10} {e['action']}", file=sys.stderr)
    return {"ok": True, "command": "state summary", **s}


def cmd_state_events(args) -> dict:
    from .state import State
    with State(args.session) as st:
        return {"ok": True, "command": "state events", "events": st.events(since=args.since, limit=args.limit,
                                                                          bill_id=args.bill)}


def cmd_state_bill(args) -> dict:
    from .state import State
    with State(args.session) as st:
        b = st.bill(args.bill)
        return {"ok": True, "command": "state bill", "bill": b, "blockers": st.blockers(b)}


def cmd_state_suggest(args) -> dict:
    """The AI's write to a bill: the value goes into the field, highlighted as source "ai" with the reason. The
    user's Approve click confirms all shown values; a value the user set is never overwritten (USER_VALUE)."""
    from .state import State
    with State(args.session) as st:
        r = st.prefill(args.bill, args.field, args.value, args.reason, actor="ai", source=args.source)
    return {"ok": True, "command": "state suggest", **r,
            "next": "shown pre-filled in the dashboard; the user checks it against the scan and approves the bill"}


def cmd_gstin_check(args) -> dict:
    """For the agent: check every GSTIN it reads from a scan before suggesting it."""
    from . import gstin as G
    out = []
    for raw in args.values:
        c = G.check(raw)
        rep = None if c.ok else G.repair(raw)
        letter, holder = G.pan_holder_type(raw)
        out.append({"input": raw, "gstin": G.normalize(raw), "valid": c.ok, "problem": c.code,
                    "unique_repair": rep.gstin if rep and rep.changed else None,
                    "repair_changes": rep.changes if rep and rep.changed else [],
                    "state": G.state_name(raw), "pan_holder": holder or (f"unknown '{letter}'" if letter else None)})
    return {"ok": True, "command": "gstin check", "results": out}


def cmd_review_queue(args) -> dict:
    from .review import queue
    from .state import State
    with State(args.session) as st:
        q = queue(st, limit=args.limit)
    print(f"{q['count']} bill(s) need reading ({q['by_triage']}); vision reading "
          + ("ALLOWED" if q["vision_allowed"] else "NOT allowed (offline session)"), file=sys.stderr)
    return {"ok": True, "command": "review queue", **q}


def cmd_state_check(args) -> dict:
    from . import checks
    from .state import State
    with State(args.session) as st:
        fn = {"ledgers": checks.ledgers, "duplicates": checks.books_duplicates, "firm": checks.firm}[args.what]
        r = fn(st)
    return {"command": f"state check {args.what}", **r}


def cmd_dashboard(args) -> dict:
    from .dashboard.server import serve

    def ready(url):  # the one JSON line goes out first, then the server runs until Ctrl+C
        _emit({"ok": True, "command": "dashboard", "session": args.session, "url": url,
               "note": "open this URL in the browser on this computer; only the user approves bills there"})
        sys.stdout.flush()
    serve(args.session, port=args.port, open_browser=not args.no_browser, ready=ready)
    return {"ok": True, "command": "dashboard", "stopped": True, "_already_emitted": True}


def cmd_tally_calibrate(args) -> dict:
    from .session import require_locked, value
    from .tally.calibrate import BILLS, Calibration, results_table
    profile, _ = require_locked(args.session)  # FIRM_PROFILE_TAMPERED check before anything else
    if not args.confirm:
        return {"ok": False, "code": "CONFIRM_REQUIRED",
                "error": "calibration creates masters and posts vouchers in the TEST company; pass --confirm"}
    from datetime import datetime
    base = Path(args.capture) if args.capture else Path("tests") / "fixtures" / "tally_live" / "calibration"
    capture = str(base / f"{datetime.now():%Y%m%d-%H%M%S}_{args.step}")  # one folder per run: no overwrites
    cal = Calibration(args.session, _ts(args, capture, value(profile, "company_name")),
                      allow_other_companies=args.allow_other_companies)
    steps = {"masters": cal.masters,
             "a": lambda: cal.post_bill(BILLS[0]), "b": lambda: cal.post_bill(BILLS[1]),
             "c": lambda: cal.post_bill(BILLS[2]), "bills": cal.bills, "duplicate": cal.duplicate,
             "error-example": cal.error_example, "period": cal.period_trap}
    order = ["masters", "a", "b", "c", "bills", "duplicate", "error-example"] if args.step == "all" \
        else [args.step]
    ran, stopped = [], None
    for s in order:
        ran.append(s)
        if not steps[s]():
            stopped = s
            break
    fin = cal.finalize()
    print(results_table(cal.state["rows"]), file=sys.stderr)
    from .tally.caldates import human
    lo, hi = cal.window
    dates = {"window": [human(lo), human(hi)],
             "period_step": f"calibration vouchers are dated {human(lo)} to {human(hi)}. For --step period the user "
                            "moves Tally's current period (Alt+F2) to dates that do NOT include these (e.g. a later "
                            "month inside the financial year), then runs it; afterwards set the period back."}
    return {"ok": stopped is None, "command": "tally calibrate", "steps_run": ran, "stopped_at": stopped,
            "dates": dates,
            "calibration": fin, "results": cal.state["rows"], "observations": list(cal.state["observations"]),
            **({"code": "CALIBRATION_FAILED"} if stopped else {})}


ITEM_STEPS = ["guide", "probe", "freight", "show", "item001", "item002", "negative", "multi", "charges", "confirm-charges",
              "finalize"]
ITEM_WRITES = {"freight", "item001", "item002", "multi", "charges"}


def cmd_tally_calibrate_item(args) -> dict:
    """Item-invoice calibration, one step per run. probe / show / negative / finalize send no import."""
    from .session import require_locked, value
    from .tally.calibrate import results_table
    from .tally.calibrate_item import ItemCalibration
    profile, _ = require_locked(args.session)
    if args.step in ITEM_WRITES and not args.confirm:
        return {"ok": False, "code": "CONFIRM_REQUIRED",
                "error": f"step {args.step!r} writes to the TEST company; pass --confirm"}
    from datetime import datetime
    # item captures name the party ledger: they go under tally_live/, which is gitignored
    base = Path(args.capture) if args.capture else Path("tests") / "fixtures" / "tally_live" / "item_calibration"
    capture = base / f"{datetime.now():%Y%m%d-%H%M%S}_{args.step}"
    cal = ItemCalibration(args.session, _ts(args, str(capture), value(profile, "company_name")),
                          party=args.party, allow_other_companies=args.allow_other_companies)
    if args.step == "confirm-charges":
        if not args.taxable:
            return {"ok": False, "code": "TAXABLE_REQUIRED",
                    "error": "give the taxable value the user read in CAL-ITEM/005's tax analysis: --taxable 24461.00"}
        passed = cal.confirm_charges(args.taxable)
        rows = [r for r in cal.state["rows"] if r["test"].startswith("7 Tally tax analysis")]
        print(results_table(rows), file=sys.stderr)
        return {"ok": passed, "command": "tally calibrate-item", "step": args.step, "results": rows,
                **({} if passed else {"code": "CALIBRATION_FAILED"})}
    if args.step == "show":
        shown = cal.show(args.bill)
        capture.mkdir(parents=True, exist_ok=True)
        for tid, d in shown.items():
            if d["xml"]:
                (capture / f"{tid}.voucher.xml").write_text(d.pop("xml"), encoding="utf-8")
            else:
                d.pop("xml")
            print("", f"{tid}  ({d['gate']})", sep="\n", file=sys.stderr)
            for line, dr, cr in d["figures"]:
                print(f"  {line:<78} {dr:>12} {cr:>12}", file=sys.stderr)
        return {"ok": all(d["gate"].startswith("passes") for d in shown.values()), "command": "tally calibrate-item",
                "step": "show", "vouchers": shown, "xml_folder": str(capture)}
    if args.step == "guide":
        return {"ok": True, "command": "tally calibrate-item", "step": "guide", "hand_entry": cal.hand_entry()}
    if args.step == "finalize":
        fin = cal.finalize()
        print(results_table(cal.state["rows"]), file=sys.stderr)
        return {"ok": fin["passed"], "command": "tally calibrate-item", "step": "finalize", "calibration": fin,
                "results": cal.state["rows"]}
    fn = {"probe": cal.probe, "freight": cal.freight, "negative": cal.negative, "multi": cal.multi,
          "item001": lambda: cal.post_item("item001"), "item002": lambda: cal.post_item("item002"),
          "charges": cal.charges}[args.step]
    passed = fn()
    prefix = {"probe": ("1 ",), "freight": ("2 ",), "negative": ("5 ",), "multi": ("6 ",),
              "charges": ("7 ", "3 item005")}.get(args.step, (f"3 {args.step}",))
    rows = [r for r in cal.state["rows"] if r["test"].startswith(prefix)]
    print(results_table(rows), file=sys.stderr)
    return {"ok": passed, "command": "tally calibrate-item", "step": args.step, "results": rows,
            **({} if passed else {"code": "CALIBRATION_FAILED"})}


ACC_STEPS = ["guide", "probe", "ledger006", "show", "acc005", "acc007", "acc006", "confirm", "finalize", "blank-hsn"]
ACC_WRITES = {"ledger006", "acc005", "acc007", "acc006", "blank-hsn"}


def cmd_layout(args) -> dict:
    """Saved supplier layouts (state/layouts.json, local only): list, or forget one after the user's yes."""
    from . import layout
    if args.layout_cmd == "forget":
        if not args.confirm:
            return {"ok": False, "code": "CONFIRM_REQUIRED", "error": "forgetting a supplier's layout needs "
                    "--confirm, after the user said yes; the next approved bill of that supplier saves a new one"}
        return {"ok": layout.forget(args.supplier), "command": "layout forget", "supplier": args.supplier}
    data = layout.load()
    return {"ok": True, "command": "layout list", "file": str(layout.path()), "count": len(data),
            "suppliers": [{"gstin": g, "seller": v.get("seller"), "learned_at": v.get("learned_at"),
                           "from_bill": v.get("from_bill"), "session": v.get("session"),
                           "fields": sorted(v.get("fields") or {})} for g, v in sorted(data.items())]}


def cmd_tally_calibrate_masters(args) -> dict:
    """List the masters calibration needs on the TEST company; create the missing ones with --confirm."""
    from .session import require_locked, value
    from .tally.calmasters import plan_and_create
    profile, _ = require_locked(args.session)
    r = plan_and_create(args.session, confirm=args.confirm, ts=_ts(args, None, value(profile, "company_name")))
    for m in r["masters"]:
        mark = "exists" if m.get("exists") else "TO CREATE"
        print(f"{mark:>9}  {m['kind']:<10} {m['name']}" + (f"  ⚠ {m['problem']}" if m.get("problem") else ""),
              file=sys.stderr)
    return {"command": "tally calibrate-masters", **r}


def cmd_tally_calibrate_acc(args) -> dict:
    """Accounting-invoice GST calibration (CAL-ACC/005, 006), one step per run."""
    from .session import require_locked, value
    from .tally.calibrate import results_table
    from .tally.calibrate_acc import AccCalibration
    profile, _ = require_locked(args.session)
    if args.step in ACC_WRITES and not args.confirm:
        return {"ok": False, "code": "CONFIRM_REQUIRED",
                "error": f"step {args.step!r} writes to the TEST company; pass --confirm"}
    from datetime import datetime
    base = Path(args.capture) if args.capture else Path("tests") / "fixtures" / "tally_live" / "acc_calibration"
    capture = base / f"{datetime.now():%Y%m%d-%H%M%S}_{args.step}"
    cal = AccCalibration(args.session, _ts(args, str(capture), value(profile, "company_name")), party=args.party)
    if args.step == "show":
        shown = cal.show(args.bill)
        capture.mkdir(parents=True, exist_ok=True)
        for tid, d in shown.items():
            xml = d.pop("xml")
            if xml:
                (capture / f"{tid}.voucher.xml").write_text(xml, encoding="utf-8")
            print("", f"{tid}  ({d['gate']})", sep="\n", file=sys.stderr)
            for line, dr, cr in d["figures"]:
                print(f"  {line:<84} {dr:>12} {cr:>12}", file=sys.stderr)
        return {"ok": all(d["gate"].startswith("passes") for d in shown.values()), "command": "tally calibrate-acc",
                "step": "show", "vouchers": shown, "xml_folder": str(capture)}
    if args.step == "guide":
        return {"ok": True, "command": "tally calibrate-acc", "step": "guide", "hand_entry": cal.hand_entry()}
    if args.step == "blank-hsn":
        rec = cal.blank_hsn()
        print(results_table([r for r in cal.state["rows"] if r["test"].startswith("3 acc008 ")]), file=sys.stderr)
        return {"ok": rec["passed"], "command": "tally calibrate-acc", "step": "blank-hsn", "ledger_without_hsn": rec,
                **({} if rec["passed"] else {"code": "CALIBRATION_FAILED"})}
    if args.step == "finalize":
        fin = cal.finalize()
        print(results_table(cal.state["rows"]), file=sys.stderr)
        return {"ok": fin["gst_status"], "command": "tally calibrate-acc", "step": "finalize", "calibration": fin}
    if args.step == "confirm":
        if not (args.bill and len(args.bill) == 1 and args.taxable):
            return {"ok": False, "code": "TAXABLE_REQUIRED",
                    "error": "give one --bill (acc005/acc006/acc007) and the --taxable value the user read in Tally"}
        passed = cal.confirm(args.bill[0], args.taxable)
        prefix = (f"7 {args.bill[0]} ",)
    else:
        fn = {"probe": cal.probe, "ledger006": cal.ledger006, "acc005": lambda: cal.post_acc("acc005"),
              "acc007": lambda: cal.post_acc("acc007"), "acc006": lambda: cal.post_acc("acc006")}[args.step]
        passed = fn()
        prefix = {"probe": ("1 ",), "ledger006": ("2 ",)}.get(args.step, (f"3 {args.step} ", f"7 {args.step} "))
    rows = [r for r in cal.state["rows"] if r["test"].startswith(prefix)]
    print(results_table(rows), file=sys.stderr)
    return {"ok": passed, "command": "tally calibrate-acc", "step": args.step, "results": rows,
            **({} if passed else {"code": "CALIBRATION_FAILED"})}


def _tally_args(p: argparse.ArgumentParser, timeout: float = 60) -> None:
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--timeout", type=float, default=timeout, help=f"seconds per request (default {timeout:g})")


def _print_plan(p: dict) -> None:
    for v in p["vouchers"]:
        head = f"{v['bill']}  {v.get('invoice_no')}  {v.get('date')}  {v.get('seller')}  total {v.get('total')}"
        print(head + ("  [" + v.get("mode", "") + "]" if v.get("mode") else ""), file=sys.stderr)
        for ln in v.get("lines", []):
            print(f"    {ln['ledger'][:78]:<78} {ln['dr']:>12} {ln['cr']:>12}", file=sys.stderr)
        print("    -> " + ("READY" if v.get("ready") else f"REFUSED {v.get('code')}: {v.get('error')}"), file=sys.stderr)
    for m in p.get("masters_to_create", []):
        print(f"  master to create ({m['kind']}): {m['name']}  for {', '.join(m['bills'])}"
              + (f"  ✗ {m['error']}" if m.get("error") else ""), file=sys.stderr)
    print(f"\nReady: {p['ready']} voucher(s), ₹{p['ready_total']}, by mode {p['by_mode']}; refused {p['refused']}",
          file=sys.stderr)


def cmd_tally_trial(args) -> dict:
    """Trial posts (copy-first): status, the user's Day Book check (confirm / fail), reset after their yes."""
    from . import trials as TR
    if args.trial_cmd == "status":
        return {"command": "tally trial status", **TR.status(args.session)}
    if args.trial_cmd == "confirm":
        return {"command": "tally trial confirm", **TR.confirm(args.session, args.bill, args.total)}
    if args.trial_cmd == "fail":
        return {"command": "tally trial fail", **TR.fail(args.session, args.bill, args.reason)}
    return {"command": "tally trial reset", **TR.reset(args.session, args.mode, confirm=args.confirm)}


def cmd_tally_plan(args) -> dict:
    from .posting import plan
    p = plan(args.session, only=args.bill)
    _explained(p.get("vouchers") or [])
    _print_plan(p)
    return {"command": "tally plan", **p}


def _explained(rows):
    """Per-bill codes get the same plain sentence + fix steps as a failed command."""
    from .messages import explain
    items = rows.items() if isinstance(rows, dict) else enumerate(rows)
    for _, x in items:
        if isinstance(x, dict) and x.get("code") and "say" not in x:
            x.update(explain(x["code"], x.get("error") or x.get("note")))
    return rows


def cmd_copy_company(args) -> dict:
    """The TRIAL COPY from the SHUT company's data folder; then --mark once the user loaded the copy alone."""
    from . import copycompany as CC
    from .setup import status_report
    from .tally.export import TallySession
    ts = TallySession(host=args.host, port=args.port, timeout=20)
    if args.mark:
        r = CC.mark(args.company, ts=ts, confirm=args.confirm)
    else:
        r = CC.copy(args.company, ts=ts, data=args.data, to=args.to)
        print("\n".join(f"{i}. {x}" for i, x in enumerate(r["how_to_load"], 1)), file=sys.stderr)
    return {"command": "copy-company", **r, "setup": status_report()["checklist"]}


def cmd_start(args) -> dict:
    """One-sentence start: read the scans, pick the company by buyer GSTIN, one-line confirm, then the batch."""
    from . import start as ST
    from .tally.export import TallySession
    ts = TallySession(host=args.host, port=args.port, timeout=60)
    if args.confirm:
        if not args.session:
            return {"ok": False, "code": "BAD_ARGUMENTS", "error": "--confirm needs --session (from the first step)"}
        r = ST.confirm(args.session, ts=ts)
    else:
        if not args.inputs and not args.session:
            return {"ok": False, "code": "NO_INPUTS", "error": "name the folder or files with the scans"}
        inputs = args.inputs
        if not inputs:
            import json as _j
            from .session import session_dir
            info = session_dir(ST.scratch_name(args.session)) / "start.json"
            inputs = _j.loads(info.read_text("utf-8"))["inputs"] if info.exists() else []
        r = ST.begin(inputs, ts=ts, session=args.session, company=args.company, offline=args.offline, ocr=args.ocr,
                     voucher_type=args.voucher_type, gstin=args.gstin)
        if r.get("confirm_line"):
            print(r["confirm_line"], file=sys.stderr)
        elif r.get("ask"):
            print(r["ask"], file=sys.stderr)
    return {"command": "start", **r}


def cmd_tally_post(args) -> dict:
    from .posting import post
    r = post(args.session, confirm=args.confirm, only=args.bill, with_masters=args.with_masters)
    _explained(r.get("results") or {})
    for bid, x in r["results"].items():
        rb = x.get("readback") or {}
        print(f"{bid}: {x['status']}" + (f" {x.get('code')}: {x.get('error')}" if x.get("code") else "")
              + (" · read-back OK" if rb.get("ok") else f" · read-back FAILED: {rb.get('problems')}" if rb else ""),
              file=sys.stderr)
    return {"command": "tally post", **r}


def cmd_tally_verify(args) -> dict:
    from .posting import reverify
    r = reverify(args.session, args.bill or [])
    for bid, x in r["results"].items():
        rb = x.get("readback") or {}
        print(f"{bid}: " + ("read-back OK" if rb.get("ok") else f"{x.get('code') or 'read-back FAILED'}: "
                                                               f"{rb.get('problems') or x.get('error')}"), file=sys.stderr)
    return {"command": "tally verify", **r}


def cmd_tally_masters(args) -> dict:
    from .posting import create_masters
    return {"command": "tally masters", **create_masters(args.session, confirm=args.confirm)}


def cmd_tally_lists(args) -> dict:
    from .posting import refresh_lists
    from .state import State
    with State(args.session) as st:
        L = refresh_lists(st)
    return {"ok": True, "command": "tally lists", "ledgers": len(L["ledgers"]), "stock_items": len(L["stock"]),
            "godowns": L["godowns"], "inventory_on": L["features"].get("inventory_on")}


def cmd_tally_history(args) -> dict:
    from .history import history
    from .session import require_locked, value
    books_from = None
    if args.session:
        from .posting import _ts as profile_ts
        profile, _ = require_locked(args.session)
        ts, company = profile_ts(profile, timeout=args.timeout), args.company or value(profile, "company_name")
        books_from = (value(profile, "books_from") or "").replace("-", "") or None
    elif args.company:
        ts, company = _ts(args), args.company
    else:
        return {"ok": False, "code": "BAD_ARGUMENTS", "error": "give --session S or --company NAME"}
    h = history(ts, company, args.supplier, months=args.months, limit=args.limit, books_from=books_from)
    print(f"{h['company']}: {h['found']} purchase voucher(s) from {h['supplier']} in {h['window'][0]}..{h['window'][1]}"
          f" ({h['excluded_by_prefix']} excluded by prefix {h['exclude_prefixes']}); party ledger(s): "
          f"{h['party_ledgers'] or 'none'}", file=sys.stderr)
    for role, counts in h["summary"].items():
        print(f"  {role:<14} " + ("" if h["consistent"][role] else "DISAGREE  ")
              + "; ".join(f"{k} ×{n}" for k, n in counts.items()), file=sys.stderr)
    for v in h["vouchers"]:
        print(f"  {v['date']}  {v['type']} {v['number']}  ref {v['reference']}  [{v['mode']}]  freight: {v['freight']}",
              file=sys.stderr)
    return {"command": "tally history", **h}


def cmd_mapping(args) -> dict:
    from . import mapping
    from .session import require_locked, value
    if args.action == "show":
        profile, _ = require_locked(args.session)
        r = mapping.show(value(profile, "company_guid"), args.supplier)
    elif args.action == "learn":
        if not args.bill:
            return {"ok": False, "code": "BAD_ARGUMENTS", "error": "mapping learn needs --bill ID (an approved bill)"}
        r = mapping.learn(args.session, args.bill[0])
    else:
        if not args.supplier:
            return {"ok": False, "code": "BAD_ARGUMENTS", "error": "mapping apply needs --supplier GSTIN"}
        r = mapping.apply(args.session, args.supplier, bills=args.bill if args.bill else None)
    return {"command": f"mapping {args.action}", **r}


def cmd_portal(args) -> dict:
    from . import portal
    if args.action == "purge":
        return {"command": "portal purge", **portal.purge(args.session)}
    r = portal.check(args.session, timeout=args.timeout, refresh=args.refresh, keep_raw=args.keep_raw)
    for w in r["warnings"]:
        print("WARNING: " + w, file=sys.stderr)
    a = r.get("applied") or {}
    if a:
        print(f"2B: {a.get('matched', 0)} matched, {a.get('unmatched', 0)} not matched; periods "
              + ", ".join(f"{p}={v['status']}" for p, v in a.get("periods", {}).items()), file=sys.stderr)
    return {"command": "portal check", **r}


def cmd_2b(args) -> dict:
    from . import portal
    if args.action == "unmatched":
        return {"command": "2b unmatched", **portal.unmatched(args.session)}
    if not args.supplier:
        return {"ok": False, "code": "BAD_ARGUMENTS", "error": "2b show needs --supplier GSTIN"}
    return {"command": "2b show", **portal.show(args.session, args.supplier)}


def _print_setup(r: dict) -> None:
    for line in r.get("checklist", []):
        print(line, file=sys.stderr)
    if r.get("summary"):
        print(r["summary"], file=sys.stderr)


def cmd_setup(args) -> dict:
    from . import setup as SU
    act = args.setup_cmd or "status"
    if act == "status":
        r = SU.run_checks(host=args.host, port=args.port, recheck=args.recheck)
    elif act == "check":
        r = SU.run_checks(host=args.host, port=args.port, recheck=True, only=args.step)
    elif act == "backup":
        from .tally.export import TallySession
        ts = TallySession(host=args.host, port=args.port, timeout=20)
        cos = {c["name"]: c for c in ts.companies()}
        if args.company not in cos:
            from .session import SessionError
            raise SessionError("COMPANY_NOT_LOADED", f"{args.company!r} is not open in Tally; loaded: "
                               + (", ".join(sorted(cos)) or "none"))
        rec = SU.record_backup(args.company, cos[args.company]["guid"], args.path)
        r = {**SU.status_report(), "recorded": rec}
    elif act == "restore":
        rec = SU.record_restore(args.company, args.path, live_data=args.live_data)
        r = {**SU.status_report(), "recorded": rec}
    elif act == "copy":
        from .tally.export import TallySession
        from .trials import mark_copy
        rec = mark_copy(args.company, args.path, confirm=args.confirm,
                        ts=TallySession(host=args.host, port=args.port, timeout=20))
        r = {**SU.status_report(), "copy": rec}
    elif act == "done":
        r = SU.mark_done(args.step, args.note or "")
    elif act == "skip":
        r = SU.skip(args.step, args.reason)
    elif act == "privacy":
        if not args.acknowledge:
            from .session import SessionError
            raise SessionError("CONFIRM_REQUIRED", "add --acknowledge only after the user said they understood the "
                                                   "privacy notice (SETUP_FOR_AI.md, step 9)")
        r = SU.acknowledge_privacy(args.offline)
    _print_setup(r)
    return {"command": f"setup {act}", **r}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tia", description="Scanned GST purchase invoices -> TallyPrime")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("version", help="print the version").set_defaults(fn=cmd_version)

    su = sub.add_parser("setup", help="first-run checklist (state/setup.json); see SETUP_FOR_AI.md")
    su.add_argument("--recheck", action="store_true", help="re-run the automatic checks of steps already done")
    _tally_args(su, 20)
    su.set_defaults(fn=cmd_setup, setup_cmd=None)
    ssub = su.add_subparsers(dest="setup_cmd")
    x = ssub.add_parser("check", help="run one step's check again")
    x.add_argument("--step", required=True, help="1-7 or the step id")
    _tally_args(x, 20)
    x.set_defaults(fn=cmd_setup)
    x = ssub.add_parser("backup", help="record a Tally backup (Alt+Y > Backup) the user just took")
    x.add_argument("--company", required=True, help="company name exactly as in Tally (must be open)")
    x.add_argument("--path", required=True, help="the folder the backup was written to")
    _tally_args(x, 20)
    x.set_defaults(fn=cmd_setup)
    x = ssub.add_parser("restore", help="step 5: record that the backup was restored into a SEPARATE folder")
    x.add_argument("--company", required=True, help="company name exactly as in Tally (its backup is recorded)")
    x.add_argument("--path", required=True, help="the folder the copy was restored into")
    x.add_argument("--live-data", help="the live company's data folder (Tally's company list shows it)")
    x.set_defaults(fn=cmd_setup)
    x = ssub.add_parser("copy", help="step 6: mark the restored copy (loaded ALONE) as TRIAL COPY")
    x.add_argument("--company", required=True)
    x.add_argument("--path", required=True, help="the folder the copy was restored into (step 5)")
    x.add_argument("--confirm", action="store_true", help="create the marker ledger in the COPY: after the user's yes")
    _tally_args(x, 20)
    x.set_defaults(fn=cmd_setup)
    x = ssub.add_parser("done", help="record a step the user did")
    x.add_argument("--step", required=True)
    x.add_argument("--note")
    x.set_defaults(fn=cmd_setup)
    x = ssub.add_parser("skip", help="skip a RECOMMENDED step, with the user's reason")
    x.add_argument("--step", required=True)
    x.add_argument("--reason", required=True)
    x.set_defaults(fn=cmd_setup)
    x = ssub.add_parser("privacy", help="record that the user acknowledged the privacy notice")
    x.add_argument("--acknowledge", action="store_true")
    x.add_argument("--offline", action="store_true", help="the user wants scans to stay on this computer")
    x.set_defaults(fn=cmd_setup)

    cc = sub.add_parser("copy-company", help="make the TRIAL COPY from the SHUT company's data folder; "
                                             "--mark once the copy is loaded alone")
    cc.add_argument("--company", required=True, help="company name exactly as in Tally")
    cc.add_argument("--data", help="Tally's data folder (default: the Data= line of tally.ini)")
    cc.add_argument("--to", help="new folder for the copy (default: trial_copies/<company>-<time> in the tia folder)")
    cc.add_argument("--mark", action="store_true", help="the copy is loaded: check it and (with --confirm) mark it")
    cc.add_argument("--confirm", action="store_true", help="with --mark: create the marker ledger, after the user's yes")
    _tally_args(cc, 20)
    cc.set_defaults(fn=cmd_copy_company)

    sp = sub.add_parser("start", help="\"post the bills in <folder>\": read the scans, pick the company by buyer "
                                      "GSTIN, one-line confirm (--confirm after the yes)")
    sp.add_argument("inputs", nargs="*", help="folder(s) or files with the scans")
    sp.add_argument("--session", help="batch id (printed by the first step; new one if omitted)")
    sp.add_argument("--company", help="when none or several companies match: the one the user named")
    sp.add_argument("--gstin", help="when the bills name several registrations of the company: the one to use")
    sp.add_argument("--voucher-type", help="purchase voucher type when the company has several")
    sp.add_argument("--offline", action="store_true", help="scans must not leave this computer")
    sp.add_argument("--ocr", default="rapid")
    sp.add_argument("--confirm", action="store_true", help="after the user said yes to the one-line company check")
    _tally_args(sp, 60)
    sp.set_defaults(fn=cmd_start)

    tally = sub.add_parser("tally", help="TallyPrime commands")
    tsub = tally.add_subparsers(dest="tally_cmd", required=True)
    pr = tsub.add_parser("probe", help="READ-ONLY: capture real Tally responses and report which fields exist")
    pr.add_argument("--company", help="company name exactly as in Tally (needed when several are loaded)")
    pr.add_argument("--month", help="month of purchase vouchers to read, YYYY-MM (default: last month)")
    pr.add_argument("--out", help="output folder (default: tests/fixtures/tally_live)")
    _tally_args(pr, 120)
    pr.set_defaults(fn=cmd_tally_probe)

    ca = tsub.add_parser("calibrate", help="WRITES to the TEST company: prove import signs and duplicate guards")
    ca.add_argument("--session", required=True)
    ca.add_argument("--step", default="all", choices=["all", "masters", "a", "b", "c", "bills", "duplicate",
                                                      "error-example", "period"],
                    help="'all' runs everything except 'period', which needs the user to move "
                         "Tally's period with Alt+F2 first")
    ca.add_argument("--confirm", action="store_true")
    ca.add_argument("--allow-other-companies", action="store_true",
                    help="do not require the test company to be the only one loaded")
    ca.add_argument("--capture", help="folder for raw XML (default tests/fixtures/tally_live/calibration)")
    _tally_args(ca)
    ca.set_defaults(fn=cmd_tally_calibrate)

    ci = tsub.add_parser("calibrate-item", help="item-invoice calibration on the TEST company, one step at a time")
    ci.add_argument("--session", required=True)
    ci.add_argument("--step", required=True, choices=ITEM_STEPS)
    ci.add_argument("--party", help="existing Sundry Creditors ledger to bill from (its GSTIN is read from Tally)")
    ci.add_argument("--confirm", action="store_true", help="needed for steps that write: " + ", ".join(sorted(ITEM_WRITES)))
    ci.add_argument("--allow-other-companies", action="store_true", help="step 'multi' only")
    ci.add_argument("--bill", action="append", help="step 'show': only these bills (e.g. item005); repeatable")
    ci.add_argument("--taxable", help="step 'confirm-charges': the taxable value the user read in Tally's tax "
                                      "analysis of CAL-ITEM/005")
    ci.add_argument("--capture", help="folder for raw XML (default tests/fixtures/tally_live/item_calibration)")
    _tally_args(ci)
    ci.set_defaults(fn=cmd_tally_calibrate_item)

    cm = tsub.add_parser("calibrate-masters", help="TEST company only: list the masters calibration needs (unit, "
                                                   "godown, stock item, ledgers) and create the missing ones")
    cm.add_argument("--session", required=True)
    cm.add_argument("--confirm", action="store_true", help="create them: only after the user said yes to the list")
    _tally_args(cm)
    cm.set_defaults(fn=cmd_tally_calibrate_masters)

    cc = tsub.add_parser("calibrate-acc", help="accounting-invoice GST calibration on the TEST company, one step at a time")
    cc.add_argument("--session", required=True)
    cc.add_argument("--step", required=True, choices=ACC_STEPS)
    cc.add_argument("--party", help="existing Sundry Creditors ledger to bill from (its GSTIN is read from Tally)")
    cc.add_argument("--confirm", action="store_true", help="needed for steps that write: " + ", ".join(sorted(ACC_WRITES)))
    cc.add_argument("--bill", action="append", help="'show': only these bills; 'confirm': the one bill (acc005/acc006)")
    cc.add_argument("--taxable", help="'confirm': the taxable value the user read in Tally's tax analysis")
    cc.add_argument("--capture", help="folder for raw XML (default tests/fixtures/tally_live/acc_calibration)")
    _tally_args(cc)
    cc.set_defaults(fn=cmd_tally_calibrate_acc)

    tr = tsub.add_parser("trial", help="trial posts on the TRIAL COPY: status, the user's Day Book check, reset")
    trs = tr.add_subparsers(dest="trial_cmd", required=True)
    x = trs.add_parser("status", help="which posting modes are proven for this company")
    x.add_argument("--session", required=True)
    x.set_defaults(fn=cmd_tally_trial)
    x = trs.add_parser("confirm", help="the user checked the trial voucher in the Day Book and says it is right")
    x.add_argument("--session", required=True)
    x.add_argument("--bill", required=True)
    x.add_argument("--total", required=True, help="the total the USER read on that voucher in Tally (never typed "
                                                  "from the bill)")
    x.set_defaults(fn=cmd_tally_trial)
    x = trs.add_parser("fail", help="the user found the trial voucher wrong: nothing else posts")
    x.add_argument("--session", required=True)
    x.add_argument("--bill", required=True)
    x.add_argument("--reason", required=True, help="the user's words")
    x.set_defaults(fn=cmd_tally_trial)
    x = trs.add_parser("reset", help="let a failed/waiting mode be tried again (only after the user's yes)")
    x.add_argument("--session", required=True)
    x.add_argument("--mode", required=True,
                   choices=["accounting_invoice", "accounting_blank_hsn", "item_invoice", "item_invoice_charges"])
    x.add_argument("--confirm", action="store_true")
    x.set_defaults(fn=cmd_tally_trial)

    tp = tsub.add_parser("plan", help="DRY RUN: every approved bill's voucher (Dr/Cr, Σ = 0), gates, masters to create")
    tp.add_argument("--session", required=True)
    tp.add_argument("--bill", action="append", help="only these bills; repeatable")
    tp.set_defaults(fn=cmd_tally_plan)
    tq = tsub.add_parser("post", help="WRITES: post approved bills (firm re-check, duplicate check, batches, read-back)")
    tq.add_argument("--session", required=True)
    tq.add_argument("--bill", action="append", help="only these bills; repeatable")
    tq.add_argument("--confirm", action="store_true", help="only after the user answered yes to "
                                                           "'Post N vouchers to <Company>?'")
    tq.add_argument("--with-masters", action="store_true", help="TRIAL COPY only: create the plan's ledgers and post "
                                                                "under the one yes the plan's with_masters.question got")
    tq.set_defaults(fn=cmd_tally_post)
    tv = tsub.add_parser("verify", help="READ-ONLY: re-run the read-back of already-posted bills (never imports)")
    tv.add_argument("--session", required=True)
    tv.add_argument("--bill", action="append", required=True, help="posted bill to re-check; repeatable")
    tv.set_defaults(fn=cmd_tally_verify)
    tm = tsub.add_parser("masters", help="ledgers the plan needs; --confirm creates them (never stock items/godowns)")
    tm.add_argument("--session", required=True)
    tm.add_argument("--confirm", action="store_true", help="only after the user confirmed these masters")
    tm.set_defaults(fn=cmd_tally_masters)
    tl = tsub.add_parser("lists", help="READ-ONLY: refresh the session's Tally lists (ledgers, stock items, godowns)")
    tl.add_argument("--session", required=True)
    tl.set_defaults(fn=cmd_tally_lists)
    th = tsub.add_parser("history", help="READ-ONLY: how this company booked a supplier's past purchases "
                                         "(excludes CAL-/E2E- references)")
    th.add_argument("--supplier", required=True, help="seller GSTIN")
    th.add_argument("--session", help="use the session's locked company and Tally host")
    th.add_argument("--company", help="another loaded company (read-only); with --session, overrides its company")
    th.add_argument("--months", type=int, default=12, help="months back from the end of Tally's current period")
    th.add_argument("--limit", type=int, default=20, help="most recent vouchers to show")
    _tally_args(th)
    th.set_defaults(fn=cmd_tally_history)

    ly = sub.add_parser("layout", help="supplier layouts saved from approved bills (local state/layouts.json)")
    lys = ly.add_subparsers(dest="layout_cmd", required=True)
    lys.add_parser("list", help="suppliers with a saved layout").set_defaults(fn=cmd_layout)
    lf = lys.add_parser("forget", help="drop one supplier's layout (only after the user's yes)")
    lf.add_argument("--supplier", required=True, help="seller GSTIN")
    lf.add_argument("--confirm", action="store_true")
    lf.set_defaults(fn=cmd_layout)

    mp = sub.add_parser("mapping", help="per-company supplier mapping learned from bills the user approved")
    mp.add_argument("action", choices=["show", "learn", "apply"],
                    help="show: what is known; learn: record an APPROVED bill's Tally side; apply: suggestions on "
                         "this batch's bills from --supplier (the user still approves each)")
    mp.add_argument("--session", required=True)
    mp.add_argument("--supplier", help="seller GSTIN")
    mp.add_argument("--bill", action="append", help="learn: the approved bill; apply: only these bills")
    mp.set_defaults(fn=cmd_mapping)

    po = sub.add_parser("portal", help="GST portal via gstp: ONE human login for GSTR-2B + seller GSTIN lookups")
    po.add_argument("action", choices=["check", "purge"],
                    help="check: run gstp once (the user logs in in the window it opens); purge: delete this "
                         "session's 2B data")
    po.add_argument("--session", required=True)
    po.add_argument("--timeout", type=int, default=600, help="seconds the user has to log in (default 600)")
    po.add_argument("--refresh", action="store_true", help="look up every seller again (ignore the 7-day cache)")
    po.add_argument("--keep-raw", action="store_true", help="keep gstp's raw output file (only if the user opted in)")
    po.set_defaults(fn=cmd_portal)

    tb = sub.add_parser("2b", help="GSTR-2B rows for the agent (read-only)")
    tb.add_argument("action", choices=["unmatched", "show"],
                    help="unmatched: bills with no exact 2B match; show: one supplier's 2B rows and bills")
    tb.add_argument("--session", required=True)
    tb.add_argument("--supplier", help="seller GSTIN (show)")
    tb.set_defaults(fn=cmd_2b)

    se = sub.add_parser("session", help="sessions and the locked firm profile")
    ssub = se.add_subparsers(dest="session_cmd", required=True)
    sn = ssub.add_parser("new", help="build a DRAFT firm profile from Tally (read-only)")
    sn.add_argument("--company", required=True, help="company name exactly as in Tally")
    sn.add_argument("--id", required=True, help="session id, e.g. S2026-11-24 or calib")
    sn.add_argument("--expect-name", help="refuse unless the company name is exactly this")
    sn.add_argument("--expect-gstin", help="refuse unless the company GSTIN is exactly this")
    sn.add_argument("--registration", help="GST registration (name or GSTIN) when the company has several")
    sn.add_argument("--voucher-type", help="default purchase voucher type when there are several")
    sn.add_argument("--set", action="append", metavar="FIELD=VALUE",
                    help="user-entered value for a field Tally does not expose (source: user)")
    _tally_args(sn)
    sn.set_defaults(fn=cmd_session_new)
    sl = ssub.add_parser("lock", help="lock the confirmed profile (read-only file + SHA-256)")
    sl.add_argument("--session", required=True)
    sl.add_argument("--confirm", action="store_true")
    sl.set_defaults(fn=cmd_session_lock)
    ss = ssub.add_parser("show", help="show the locked profile (fails if tampered)")
    ss.add_argument("--session", required=True)
    ss.set_defaults(fn=cmd_session_show)

    ex = sub.add_parser("extract", help="PDFs/images -> state/<session>/invoices.json (QR > OCR)")
    ex.add_argument("inputs", nargs="+", help="PDF files, image files or folders")
    ex.add_argument("--session", required=True)
    ex.add_argument("--ocr", default="rapid", choices=["rapid", "paddle-vl", "none"],
                    help="local OCR engine (default rapid; none = QR only)")
    ex.add_argument("--offline", action="store_true",
                    help="local extraction only; records that no cloud/vision pass was used")
    ex.add_argument("--force", action="store_true", help="re-extract over an existing invoices.json (backed up)")
    ex.set_defaults(fn=cmd_extract)

    va = sub.add_parser("validate", help="re-run validation + Firm Check on every bill (system; never approves)")
    va.add_argument("--session", required=True)
    va.set_defaults(fn=cmd_validate)

    rp = sub.add_parser("report", help="write the Excel report and the audit log (read-only on the session)")
    rp.add_argument("--session", required=True)
    rp.add_argument("--out", help="folder (default <TIA_HOME>/out/<session>)")
    rp.set_defaults(fn=cmd_report)

    gs = sub.add_parser("gstin", help="GSTIN tools")
    gsub = gs.add_subparsers(dest="sub", required=True)
    gc = gsub.add_parser("check", help="check digit, unique OCR repair, state, PAN holder type")
    gc.add_argument("values", nargs="+")
    gc.set_defaults(fn=cmd_gstin_check)

    rv = sub.add_parser("review", help="what the agent should read from the scans (never approves anything)")
    rvsub = rv.add_subparsers(dest="sub", required=True)
    rq = rvsub.add_parser("queue", help="bills needing a vision reading: blocked first, then needs_review")
    rq.add_argument("--session", required=True)
    rq.add_argument("--limit", type=int, default=50)
    rq.set_defaults(fn=cmd_review_queue)

    st = sub.add_parser("state", help="the shared session state (same data the dashboard shows)")
    stsub = st.add_subparsers(dest="state_cmd", required=True)
    s1 = stsub.add_parser("summary", help="current position + recent events (run this first when asked for help)")
    s1.add_argument("--session", required=True)
    s1.add_argument("--last", type=int, default=20)
    s1.set_defaults(fn=cmd_state_summary)
    s2 = stsub.add_parser("events", help="the append-only events table")
    s2.add_argument("--session", required=True)
    s2.add_argument("--since", type=int, default=0)
    s2.add_argument("--limit", type=int, default=200)
    s2.add_argument("--bill")
    s2.set_defaults(fn=cmd_state_events)
    s3 = stsub.add_parser("bill", help="one bill with flags, sources, suggestions")
    s3.add_argument("--session", required=True)
    s3.add_argument("--bill", required=True)
    s3.set_defaults(fn=cmd_state_bill)
    s4 = stsub.add_parser("suggest", aliases=["fill"],
                          help="AI pre-fill of a field (highlighted; the user's Approve confirms it)")
    s4.add_argument("--session", required=True)
    s4.add_argument("--bill", required=True)
    s4.add_argument("--field", required=True)
    s4.add_argument("--value", required=True)
    s4.add_argument("--reason", required=True)
    s4.add_argument("--source", default="ai", choices=["ai", "agent_vision"],
                    help="agent_vision = read from the page image by the agent (refused in --offline sessions)")
    s4.add_argument("--replace", action="store_true", help="(kept for compatibility: a pre-fill replaces the "
                                                           "AI's own earlier value; never the user's)")
    s4.set_defaults(fn=cmd_state_suggest)
    s5 = stsub.add_parser("check", help="read-only Tally checks: firm, ledgers, duplicates (books)")
    s5.add_argument("what", choices=["firm", "ledgers", "duplicates"])
    s5.add_argument("--session", required=True)
    s5.set_defaults(fn=cmd_state_check)

    db = sub.add_parser("dashboard", help="live dashboard on 127.0.0.1 (the only place bills are approved)")
    db.add_argument("--session", required=True)
    db.add_argument("--port", type=int, default=0, help="default: a free port")
    db.add_argument("--no-browser", action="store_true")
    db.set_defaults(fn=cmd_dashboard)
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # ₹ and Hindi names on Windows consoles
        except (AttributeError, ValueError):
            pass
    ap = build_parser()
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        if e.code == 0:  # --help
            return 0
        return _emit({"ok": False, "code": "BAD_ARGUMENTS", "error": "invalid command line, see stderr"})
    from .session import SessionError
    from .tally.export import TallyError
    try:
        result = args.fn(args)
        if result.pop("_already_emitted", False):
            return 0
        return _emit(result)
    except (SessionError, TallyError) as e:
        return _emit({"ok": False, "code": e.code, "error": e.message, **({"detail": e.detail} if e.detail else {})})
    except Exception as e:  # noqa: BLE001 - the agent must always get JSON back
        code = {"ExtractError": getattr(e, "code", None), "IngestError": "INPUT_ERROR",
                "CalibrationGateError": getattr(e, "code", None), "MasterError": getattr(e, "code", None),
                "StateError": getattr(e, "code", None), "MappingError": getattr(e, "code", None),
                "PortalError": getattr(e, "code", None),
                "MoneyError": "BAD_AMOUNT", "InvalidOperation": "BAD_AMOUNT",
                "OcrUnavailable": "OCR_UNAVAILABLE", "ReportError": getattr(e, "code", None),
                "VoucherError": getattr(e, "code", None), "UnbalancedVoucher": "UNBALANCED_VOUCHER"}.get(type(e).__name__)
        if code:
            return _emit({"ok": False, "code": code, "error": getattr(e, "message", None) or str(e)})
        return _emit({"ok": False, "code": "INTERNAL_ERROR", "error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    sys.exit(main())
