"""First-run setup: a resumable checklist in <TIA_HOME>/state/setup.json, and the backup gate for posting.

Standard library only (plus tia's own stdlib-only modules), so `python -m tia setup` runs before the
dependencies are installed. The agent's script for these steps is SETUP_FOR_AI.md.

Steps are MANDATORY (never skipped: the tool checks them itself, or records what the user did) or
RECOMMENDED (the user may skip with a reason, which the final summary repeats).

Backup gate (`require_backup`): posting to, or creating masters in, any company other than the calibration test
company is refused unless a backup of that company (by GUID) was recorded in the last 24 hours.
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .session import SessionError, state_dir
from .tally.client import DEFAULT_HOST, DEFAULT_PORT, ping

BACKUP_MAX_AGE = timedelta(hours=24)


class SetupError(SessionError):
    pass


@dataclass(frozen=True)
class Step:
    n: int
    id: str
    level: str          # MANDATORY | RECOMMENDED
    title: str
    kind: str           # check: the tool verifies it · record: the tool records what the user did
    why: str


STEPS = [
    Step(1, "environment", "MANDATORY", "Environment: Windows, same PC as TallyPrime, Python 3.10+", "check",
         "tia talks to TallyPrime at 127.0.0.1 (this computer) and shows the review page only on this computer."),
    Step(2, "dependencies", "MANDATORY", "Install the Python libraries tia needs", "check",
         "PDF reading, QR codes, OCR and the Excel report each need a library."),
    Step(3, "tally", "MANDATORY", "Tally connection: TallyPrime open, HTTP server on port 9000, a company loaded",
         "check", "Every read and every posted voucher goes through Tally's HTTP server."),
    Step(4, "test_company", "MANDATORY", "Empty TEST company + calibration of both voucher modes", "check",
         "Proves how this Tally install stores imported vouchers before anything touches real books. Posting "
         "stays blocked until it passes."),
    Step(5, "backup", "MANDATORY", "Backup of the real company (recorded, less than 24 hours old)", "record",
         "If anything goes wrong, the books can be restored. Posting to a real company is refused without it."),
    Step(6, "restore_copy", "RECOMMENDED", "Restore the backup into a SEPARATE folder; first real batch on the copy",
         "record", "The first real batch can be checked in Tally without touching the live books."),
    Step(7, "gstp", "RECOMMENDED", "GSTPilot's gstp for GSTIN status and GSTR-2B checks (optional)", "check",
         "Adds the seller's GSTIN status from the GST portal and matches bills with your GSTR-2B."),
    Step(8, "scan_quality", "RECOMMENDED", "Scan quality: 300 DPI; one bill per page or one PDF per bill is fine",
         "record", "Clear scans mean fewer values to type in by hand."),
    Step(9, "privacy", "MANDATORY", "Privacy notice acknowledged (scans are read by Claude; --offline exists)",
         "record", "The user decides, knowing where scan images go."),
]
BY_ID = {s.id: s for s in STEPS}

# pyproject.toml [project] dependencies: (requirement, import name, why). tests/test_setup.py keeps them in sync.
REQUIREMENTS = [
    ("pymupdf>=1.24", "fitz", "opens the scanned PDFs and turns each page into an image"),
    ("opencv-python-headless>=4.9", "cv2", "cleans up page images (straighten, contrast) before reading"),
    ("numpy>=1.26", "numpy", "image arrays for OpenCV and OCR"),
    ("zxing-cpp>=2.2", "zxingcpp", "reads the e-invoice QR code printed on the bill"),
    ("rapidocr_onnxruntime>=1.3", "rapidocr_onnxruntime", "OCR: reads the printed text on this computer"),
    ("pillow>=10", "PIL", "image files (JPG/PNG scans)"),
    ("openpyxl>=3.1", "openpyxl", "writes the Excel report"),
]

SYMBOL = {"done": "✓", "failed": "✗", "pending": "·", "skipped": "–"}


def _now() -> datetime:
    return datetime.now().astimezone()


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def path() -> Path:
    return state_dir() / "setup.json"


def load() -> dict:
    try:
        d = json.loads(path().read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        d = {}
    d.setdefault("version", 1)
    d.setdefault("steps", {})
    d.setdefault("backups", {})
    return d


def save(d: dict) -> None:
    path().parent.mkdir(parents=True, exist_ok=True)
    tmp = path().with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path())


def _step(ref: str | int) -> Step:
    for s in STEPS:
        if str(ref) in (s.id, str(s.n)):
            return s
    raise SetupError("SETUP_UNKNOWN_STEP", f"no setup step {ref!r}; steps are 1-9 or "
                                           + ", ".join(s.id for s in STEPS))


def _set(d: dict, s: Step, status: str, detail: str, **extra) -> dict:
    rec = {"status": status, "at": _iso(_now()), "detail": detail, **extra}
    d["steps"][s.id] = rec
    return rec


# ------------------------------------------------------------------------------------------- the checks

def check_environment(env: dict | None = None, system: str | None = None,
                      version: tuple[int, int] | None = None) -> tuple[str, str]:
    env = os.environ if env is None else env
    system = system or platform.system()
    version = version or sys.version_info[:2]
    if env.get("CLAUDE_CODE_REMOTE", "").lower() in ("1", "true", "yes"):
        return "failed", ("This is a Claude Code session running in the cloud, not on your computer. tia must run on "
                          "the Windows PC where TallyPrime is installed: it talks to Tally at 127.0.0.1 (that same "
                          "PC) and your scans stay on it. Install Claude Code on that PC and start again there.")
    if system != "Windows":
        return "failed", (f"This session runs on {system}, not Windows. TallyPrime runs on Windows and tia reaches it "
                          "only at 127.0.0.1, so tia must run on that same Windows PC (not in WSL, a container, a "
                          "cloud machine or another computer). Install it on the PC where TallyPrime is installed.")
    if env.get("SSH_CONNECTION") or env.get("SSH_CLIENT"):
        return "failed", ("This session is connected over SSH. The review page opens only on the PC that runs tia "
                          "(127.0.0.1), so you could not open it from where you are. Sit at the PC with TallyPrime "
                          "(or use Remote Desktop to it) and start Claude Code there.")
    if version < (3, 10):
        return "failed", (f"Python {version[0]}.{version[1]} is too old: tia needs Python 3.10 or newer. Install a "
                          "current Python from python.org (tick 'Add python.exe to PATH').")
    return "done", f"Windows, Python {version[0]}.{version[1]}, running on this computer"


def missing_requirements() -> list[dict]:
    out = []
    for req, module, why in REQUIREMENTS:
        if importlib.util.find_spec(module) is None:
            out.append({"package": req, "why": why, "install": f'python -m pip install "{req}"'})
    return out


def check_dependencies() -> tuple[str, str, dict]:
    miss = missing_requirements()
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    extra = {"missing": miss, "virtual_env": in_venv}
    if miss:
        return "failed", f"{len(miss)} of {len(REQUIREMENTS)} libraries missing: " + ", ".join(
            m["package"] for m in miss), extra
    return "done", "all libraries installed" + ("" if in_venv else " (not in a virtual environment)"), extra


def check_tally(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, ts=None) -> tuple[str, str, dict]:
    from .tally.export import TallyError, TallySession
    if ts is None:
        p = ping(host=host, port=port, timeout=5)
        if not p["ok"]:
            return "failed", (f"TallyPrime does not answer at {host}:{port}. Open TallyPrime, then F1 (Help) > "
                              "Settings > Connectivity > Client/Server configuration: 'TallyPrime acts as' = Both, "
                              f"Port = {port}; save, restart TallyPrime and open a company."), {}
        ts = TallySession(host=host, port=port, timeout=20)
    try:
        cos = ts.companies()
    except TallyError as e:
        return "failed", f"Tally answers but the company list failed: {e.message}", {}
    if not cos:
        return "failed", "TallyPrime is running but no company is open: open one (Alt+F3 / F3) and check again.", {}
    return "done", f"{len(cos)} compan{'y' if len(cos) == 1 else 'ies'} loaded", {
        "companies": [{"name": c["name"], "guid": c["guid"]} for c in cos]}


def _calibration() -> dict:
    try:
        return json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def check_test_company(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> tuple[str, str, dict]:
    c = _calibration()
    if not c:
        return "pending", ("no calibration yet: create an empty TEST company (SETUP_FOR_AI.md, step 4) and run "
                           "`tia tally calibrate` on it"), {}
    if not c.get("passed") or (c.get("tally_host"), c.get("tally_port")) != (host, port):
        return "failed", (f"calibration has not passed for Tally at {host}:{port} "
                          f"(recorded: {c.get('tally_host')}:{c.get('tally_port')}, passed={bool(c.get('passed'))})"), {}
    modes = c.get("modes") or {}
    todo = []
    for mode, cmd in (("accounting_invoice", "tia tally calibrate-acc"), ("item_invoice", "tia tally calibrate-item")):
        m = modes.get(mode) or {}
        if not m.get("passed"):
            todo.append(f"{mode} not calibrated ({cmd})")
        elif not (m.get("gst_status") or {}).get("passed"):
            todo.append(f"{mode}: GST status 'Included' not proven yet ({cmd})")
    extra = {"test_company": c.get("test_company"), "test_company_guid": c.get("test_company_guid")}
    nohsn = ((modes.get("accounting_invoice") or {}).get("ledger_without_hsn") or {}).get("passed")
    extra["blank_hsn_ledgers"] = bool(nohsn)
    if todo:
        return "pending", "; ".join(todo), extra
    return "done", (f"both modes calibrated on test company {c.get('test_company')!r}; purchase ledgers with blank "
                    "HSN: " + ("proven" if nohsn else "not proven yet, such bills are refused "
                               "(optional: `tia tally calibrate-acc --step blank-hsn`)")), extra


def check_gstp() -> tuple[str, str, dict]:
    try:
        from .portal import PortalError, gstp_command
        cmd = gstp_command()
    except PortalError:
        return "pending", ("gstp is not installed (optional). It needs Node.js and a browser; ask the user before "
                           "installing anything, or skip this step."), {}
    except Exception as e:  # noqa: BLE001 - an optional step never breaks setup
        return "pending", f"could not check gstp: {type(e).__name__}", {}
    return "done", "gstp found", {"command": cmd[0]}


AUTO = {"environment": lambda h, p: check_environment(), "dependencies": lambda h, p: check_dependencies(),
        "tally": check_tally, "test_company": check_test_company, "gstp": lambda h, p: check_gstp()}


# ------------------------------------------------------------------------------------------- backups

def test_company_guid() -> str:
    return _calibration().get("test_company_guid") or ""


def record_backup(company: str, guid: str, folder: str, *, now: datetime | None = None) -> dict:
    """Record a Tally backup the user took (Alt+Y > Backup). The folder must exist and hold a file written today."""
    now = now or _now()
    if not guid:
        raise SetupError("COMPANY_NOT_LOADED", f"no GUID for company {company!r}: open it in Tally and try again")
    p = Path(folder)
    if not p.is_dir():
        raise SetupError("BACKUP_FOLDER_MISSING", f"the backup folder {folder!r} does not exist")
    files = [f for f in p.iterdir() if f.is_file()] + [f for d in p.iterdir() if d.is_dir() for f in d.iterdir()
                                                       if f.is_file()]
    if not files:
        raise SetupError("BACKUP_NOT_TODAY", f"the backup folder {folder!r} is empty: take the backup in Tally "
                                             "(Alt+Y > Backup) into this folder, then record it")
    newest = max(files, key=lambda f: f.stat().st_mtime)
    written = datetime.fromtimestamp(newest.stat().st_mtime).astimezone()
    if written.date() != now.date():
        raise SetupError("BACKUP_NOT_TODAY", f"nothing in {folder!r} was written today (newest file "
                                             f"{newest.name}, {written:%Y-%m-%d %H:%M}): take a new backup today")
    d = load()
    rec = {"company": company, "guid": guid, "folder": str(p.resolve()), "newest_file": newest.name,
           "file_written_at": _iso(written), "recorded_at": _iso(now)}
    d["backups"][guid] = rec
    if guid != test_company_guid():
        _set(d, BY_ID["backup"], "done", f"backup of {company!r} recorded", company=company)
    save(d)
    return rec


def backup_status(guid: str, *, now: datetime | None = None) -> dict:
    """{'ok': bool, 'code': ..., 'message': ..., 'backup': record|None}. The test company never needs one."""
    now = now or _now()
    if guid and guid == test_company_guid():
        return {"ok": True, "code": None, "message": "calibration test company: no backup needed", "backup": None}
    rec = load()["backups"].get(guid)
    if not rec:
        return {"ok": False, "code": "BACKUP_REQUIRED", "backup": None,
                "message": "no backup of this company is recorded. Take one in Tally (Alt+Y > Backup) into a folder, "
                           "then `tia setup backup --company \"<name>\" --path \"<folder>\"`"}
    age = now - datetime.fromisoformat(rec["recorded_at"])
    if age > BACKUP_MAX_AGE:
        return {"ok": False, "code": "BACKUP_TOO_OLD", "backup": rec,
                "message": f"the last recorded backup of this company is from {rec['recorded_at'][:16]} "
                           f"({age.total_seconds() / 3600:.0f} h ago, limit 24 h). Take today's backup in Tally "
                           "(Alt+Y > Backup) and record it again"}
    return {"ok": True, "code": None, "backup": rec,
            "message": f"backup recorded {rec['recorded_at'][:16]} in {rec['folder']}"}


def require_backup(company: str, guid: str, *, now: datetime | None = None) -> None:
    """Gate before any write to a real company (post, masters). Raises SetupError BACKUP_REQUIRED / BACKUP_TOO_OLD."""
    s = backup_status(guid, now=now)
    if not s["ok"]:
        raise SetupError(s["code"], f"{company}: {s['message']}", {"company": company})


# ------------------------------------------------------------------------------------------- checklist

def run_checks(*, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, recheck: bool = False,
               only: str | int | None = None) -> dict:
    d = load()
    steps = [_step(only)] if only is not None else STEPS
    for s in steps:
        if s.id not in AUTO:
            continue
        old = d["steps"].get(s.id) or {}
        if old.get("status") in ("done", "skipped") and not recheck and only is None:
            continue
        r = AUTO[s.id](host, port)
        status, detail, extra = (r + ({},))[:3]
        if s.id == "gstp" and status == "pending" and old.get("status") == "skipped":
            continue
        _set(d, s, status, detail, **extra)
    save(d)
    return status_report(d)


def _backup_line(d: dict) -> tuple[str, str]:
    real = {g: b for g, b in d["backups"].items() if g != test_company_guid()}
    if not real:
        return "pending", "no backup of a real company recorded yet (needed before the first real batch)"
    fresh = [b for g, b in real.items() if backup_status(g)["ok"]]
    if fresh:
        return "done", "recorded today: " + ", ".join(b["company"] for b in fresh)
    return "pending", ("older than 24 h, take today's backup before posting: "
                       + ", ".join(b["company"] for b in real.values()))


def status_report(d: dict | None = None) -> dict:
    d = d or load()
    rows = []
    for s in STEPS:
        rec = dict(d["steps"].get(s.id) or {"status": "pending", "detail": ""})
        if s.id == "backup":                                        # re-prompted every day
            rec["status"], rec["detail"] = _backup_line(d)
        rows.append({"n": s.n, "id": s.id, "level": s.level, "title": s.title, "why": s.why, **rec})
    mandatory_open = [r for r in rows if r["level"] == "MANDATORY" and r["status"] != "done"]
    open_rec = [r for r in rows if r["level"] == "RECOMMENDED" and r["status"] not in ("done", "skipped")]
    skipped = [{"n": r["n"], "title": r["title"], "reason": r.get("reason", "")} for r in rows
               if r["status"] == "skipped"]
    nxt = (mandatory_open or open_rec or [None])[0]
    ready = not mandatory_open and not open_rec
    out = {"ok": True, "ready": ready, "steps": rows,
           "checklist": [f"{SYMBOL[r['status']]} {r['n']} {r['level']:<11} {r['title']}"
                         + (f": {r['detail']}" if r.get("detail") else f": skipped ({r['reason']})"
                            if r.get("reason") else "") for r in rows],
           "next": {"n": nxt["n"], "id": nxt["id"], "guide": f"SETUP_FOR_AI.md, step {nxt['n']}"} if nxt else None,
           "skipped": skipped, "file": str(path())}
    if ready:
        out["summary"] = "You're ready — say 'start a batch'." + (
            " Skipped: " + "; ".join(f"step {s['n']} ({s['title']}): {s['reason']}" for s in skipped)
            if skipped else "")
    elif not mandatory_open:
        out["summary"] = "All mandatory steps are done; the recommended ones left can be done or skipped with a reason."
    return out


def mark_done(ref: str | int, note: str = "") -> dict:
    s = _step(ref)
    if s.kind != "record" or s.id in ("backup", "privacy"):
        raise SetupError("SETUP_STEP_CHECKED", f"step {s.n} ({s.title}) is "
                         + ("recorded with `tia setup backup`" if s.id == "backup" else
                            "recorded with `tia setup privacy --acknowledge`" if s.id == "privacy" else
                            "checked by the tool: run `tia setup check --step " + str(s.n) + "`"))
    d = load()
    _set(d, s, "done", note or "confirmed by the user")
    save(d)
    return status_report(d)


def skip(ref: str | int, reason: str) -> dict:
    s = _step(ref)
    if s.level == "MANDATORY":
        raise SetupError("SETUP_STEP_MANDATORY", f"step {s.n} ({s.title}) is mandatory and cannot be skipped")
    if not reason.strip():
        raise SetupError("SETUP_REASON_REQUIRED", "say why the step is skipped (--reason); the summary repeats it")
    d = load()
    _set(d, s, "skipped", "", reason=reason.strip())
    save(d)
    return status_report(d)


def acknowledge_privacy(offline: bool) -> dict:
    d = load()
    _set(d, BY_ID["privacy"], "done", "acknowledged" + ("; prefers --offline (scans stay on this computer)"
                                                        if offline else ""), offline_preferred=offline)
    save(d)
    return status_report(d)
