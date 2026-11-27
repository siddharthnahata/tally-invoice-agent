"""First-run setup (copy-first, v0.4): a resumable checklist in <TIA_HOME>/state/setup.json, and the backup gate.

Standard library only (plus tia's own stdlib-only modules), so `python -m tia setup` runs before the
dependencies are installed. The agent's script for these steps is SETUP_FOR_AI.md. Target: under 10 minutes.

1 environment, 2 libraries (installed only after the user's yes), 3 Tally connection (+ Tally version recorded),
4 backup of the real company, 5 restore it into a SEPARATE folder, 6 mark the restored copy as TRIAL COPY,
7 privacy notice. Every step is mandatory; the tool checks it or records what the user did.

The test company and calibration are no longer part of setup: tia ships a built-in posting profile
(tia/tally/profile.py) and proves it on each install with trial posts on the copy (tia/trials.py).

Backup gate (`require_backup`): posting to, or creating masters in, a company that is not the marked trial copy
(nor the optional calibration test company) is refused unless a backup of it (by GUID) was recorded in the last
24 hours.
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
    Step(2, "dependencies", "MANDATORY", "Install the Python libraries tia needs (after the user's yes)", "check",
         "PDF reading, QR codes, OCR and the Excel report each need a library."),
    Step(3, "tally", "MANDATORY", "Tally connection: TallyPrime open, HTTP server on port 9000, a company loaded",
         "check", "Every read and every posted voucher goes through Tally's HTTP server. Its version is recorded."),
    Step(4, "backup", "MANDATORY", "Backup of the real company (Alt+Y > Backup)", "record",
         "If anything goes wrong, the books can be restored. Live posting also needs a backup from the last 24 h."),
    Step(5, "restore_copy", "MANDATORY", "The trial copy in a SEPARATE folder (`tia copy-company`, or restore the backup)", "record",
         "The first posts go to a copy, never to the live books. Copy and live are never loaded together."),
    Step(6, "mark_copy", "MANDATORY", "Mark the copy as TRIAL COPY in tia", "record",
         "tia then knows which company is the copy (a marker ledger only in the copy) and runs trial posts "
         "there first."),
    Step(7, "privacy", "MANDATORY", "Privacy notice acknowledged (scans are read by Claude; --offline exists)",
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
    d.setdefault("restores", {})
    d.setdefault("copies", {})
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
    raise SetupError("SETUP_UNKNOWN_STEP", f"no setup step {ref!r}; steps are 1-{len(STEPS)} or "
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


def tally_version_info(ts=None, company: str | None = None) -> tuple[dict | None, str | None]:
    """(version, notice) of this computer's TallyPrime: the tally.exe file version and, when Tally reports it, the
    release shown on Help > About. Recorded in setup.json (history kept)."""
    from .tally.profile import read_release, read_tally_version, version_notice
    v = read_tally_version()
    rel = read_release(ts, company)
    if rel:
        v = {**(v or {}), "release": rel}
    d = load()
    hist = d.setdefault("tally_versions", [])
    if v and (not hist or (hist[-1].get("exe_version"), hist[-1].get("release")) !=
              (v.get("exe_version"), v.get("release"))):
        hist.append({**v, "recorded_at": _iso(_now())})
        save(d)
    return v, version_notice(v)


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
    from .tally.profile import describe
    v, notice = tally_version_info(ts, cos[0]["name"])
    return "done", (f"{len(cos)} compan{'y' if len(cos) == 1 else 'ies'} loaded; TallyPrime {describe(v)}"
                    + (f". {notice}" if notice else "")), {
        "companies": [{"name": c["name"], "guid": c["guid"]} for c in cos], "tally_version": v,
        "version_notice": notice}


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
        "tally": check_tally}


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


def _newest_file(p: Path, depth: int = 2) -> Path | None:
    files, dirs = [], [p]
    for _ in range(depth + 1):
        nxt = []
        for d in dirs:
            for f in d.iterdir():
                (files if f.is_file() else nxt).append(f)
        dirs = nxt
    return max(files, key=lambda f: f.stat().st_mtime) if files else None


def _inside(a: Path, b: Path) -> bool:
    return a == b or b in a.parents


def record_restore(company: str, folder: str, *, live_data: str | None = None,
                   now: datetime | None = None) -> dict:
    """Record that the user restored the recorded backup of `company` into `folder` (Alt+Y > Restore), a folder of
    its own: not the backup folder and not inside (or around) the live data folder."""
    now = now or _now()
    d = load()
    bks = [b for b in d["backups"].values() if b["company"] == company and b["guid"] != test_company_guid()]
    if not bks:
        raise SetupError("RESTORE_NEEDS_BACKUP", f"no backup of {company!r} is recorded yet: do step 4 first "
                                                 "(`tia setup backup`)")
    bk = max(bks, key=lambda b: b["recorded_at"])
    p = Path(folder)
    if not p.is_dir():
        raise SetupError("RESTORE_FOLDER_MISSING", f"the restore folder {folder!r} does not exist")
    p = p.resolve()
    for other, what in ((bk["folder"], "the backup folder"), (live_data, "the live data folder")):
        if other and (_inside(p, Path(other).resolve()) or _inside(Path(other).resolve(), p)):
            raise SetupError("COPY_FOLDER_NOT_SEPARATE", f"the copy must be restored into a folder of its own; "
                             f"{str(p)!r} is (inside) {what} {other!r}")
    newest = _newest_file(p)
    if not newest:
        raise SetupError("RESTORE_NOT_TODAY", f"{folder!r} is empty: restore the backup into it in Tally "
                                              "(Alt+Y > Restore), then record it")
    written = datetime.fromtimestamp(newest.stat().st_mtime).astimezone()
    if written.date() != now.date():
        raise SetupError("RESTORE_NOT_TODAY", f"nothing in {folder!r} was written today (newest {newest.name}, "
                                              f"{written:%Y-%m-%d %H:%M}): restore the backup again today")
    rec = {"company": company, "guid": bk["guid"], "folder": str(p), "live_data": live_data,
           "from_backup": bk["folder"], "recorded_at": _iso(now)}
    d["restores"][bk["guid"]] = rec
    _set(d, BY_ID["restore_copy"], "done", f"backup of {company!r} restored into {p}", company=company)
    save(d)
    return rec


def record_copy_folder(company: str, guid: str, folder: str, *, source_data: str, source_folder: str, files: int,
                       size: int, now: datetime | None = None) -> dict:
    """Step 5 done by `tia copy-company`: the shut company's folder copied into `folder` (checked there)."""
    d = load()
    rec = {"company": company, "guid": guid, "folder": str(Path(folder).resolve()), "live_data": source_data,
           "source_data": source_data, "source_folder": source_folder, "method": "copy-company", "files": files,
           "size": size, "recorded_at": _iso(now or _now())}
    d["restores"][guid] = rec
    _set(d, BY_ID["restore_copy"], "done", f"{company!r} copied into {rec['folder']} (tia copy-company)",
         company=company)
    save(d)
    return rec


def restore_record(guid: str) -> dict | None:
    return load()["restores"].get(guid)


def record_copy(company: str, guid: str, folder: str, marker: str, *, now: datetime | None = None) -> dict:
    """Called by trials.mark_copy after the marker ledger was created in the copy and read back."""
    d = load()
    rec = {"company": company, "guid": guid, "folder": folder, "marker": marker, "marked_at": _iso(now or _now())}
    d["copies"][guid] = rec
    _set(d, BY_ID["mark_copy"], "done", f"{company!r} in {folder} is the TRIAL COPY", company=company)
    save(d)
    return rec


def copy_record(guid: str) -> dict | None:
    return load()["copies"].get(guid)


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
        return "pending", "no backup of the real company recorded yet"
    fresh = [b for g, b in real.items() if backup_status(g)["ok"]]
    old = [b for b in real.values() if b not in fresh]
    return "done", ("recorded" + (" (less than 24 h old): " + ", ".join(b["company"] for b in fresh) if fresh else "")
                    + ("; older than 24 h, live posting needs a new one: " + ", ".join(b["company"] for b in old)
                       if old else ""))


def status_report(d: dict | None = None) -> dict:
    d = d or load()
    rows = []
    for s in STEPS:
        rec = dict(d["steps"].get(s.id) or {"status": "pending", "detail": ""})
        if s.id == "backup":                                        # freshness shown; enforced at live post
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
        out["summary"] = "Ready — say 'start a batch'." + (
            " Skipped: " + "; ".join(f"step {s['n']} ({s['title']}): {s['reason']}" for s in skipped)
            if skipped else "")
    elif not mandatory_open:
        out["summary"] = "All mandatory steps are done; the recommended ones left can be done or skipped with a reason."
    return out


def mark_done(ref: str | int, note: str = "") -> dict:
    s = _step(ref)
    how = {"backup": "recorded with `tia setup backup`", "restore_copy": "recorded with `tia copy-company` or `tia setup restore`",
           "mark_copy": "recorded with `tia copy-company --mark` or `tia setup copy`", "privacy": "recorded with `tia setup privacy --acknowledge`"}
    if s.kind != "record" or s.id in how:
        raise SetupError("SETUP_STEP_CHECKED", f"step {s.n} ({s.title}) is "
                         + how.get(s.id, "checked by the tool: run `tia setup check --step " + str(s.n) + "`"))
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
