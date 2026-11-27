"""`tia copy-company`: make the TRIAL COPY straight from the company's data folder, while it is SHUT in Tally.

Instead of Alt+Y > Backup / Restore by hand (still possible: `tia setup restore`), tia copies the company's own
folder (e.g. C:\\Users\\Public\\TallyPrime\\data\\100001) into a separate trial folder:

1. Refused unless TallyPrime answers AND the company is not loaded there (by GUID and name), AND none of its data
   files is held open by any program (a loaded company's files are; checked read-only on Windows).
2. The company folder is found by its GUID, which Tally stores in Company.1800 (UTF-16); never guessed by name.
3. The copy goes into a new folder of its own (default `<tia folder>/trial_copies/<company>-<time>`, gitignored),
   never inside the live data folder; it is verified file by file. The live folder is only read.
4. The user loads the copy from that folder (steps printed), alone. Then `tia copy-company --mark` checks that the
   loaded company is the copy (same GUID; when Windows shows which folder Tally holds open, it must be the copy's
   folder, never the live one) and, after the user's yes, creates the TRIAL COPY marker ledger in it
   (trials.mark_copy).

Unverified on a live TallyPrime: whether a loaded company's files show as "in use" (if they do not, the check is
inconclusive and the user's yes, after looking at the path Tally shows, decides) and the exact label of the
"load from another folder" option in each release."""
from __future__ import annotations

import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from .session import home, state_dir
from .setup import SetupError

DEFAULT_TALLY_DIR = Path(r"C:\Program Files\TallyPrime")
COMPANY_FILES = ("Company.1800", "Company.900")


# ------------------------------------------------------------------------------------------- finding the folder

def tally_ini_data(ini: Path) -> Path | None:
    """The `Data=` folder from TallyPrime's tally.ini, or None."""
    try:
        text = ini.read_text("utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        m = re.match(r"\s*Data\s*=\s*(.+?)\s*$", line, re.I)
        if m and not line.lstrip().startswith(";"):
            return Path(m.group(1).strip().strip('"'))
    return None


def data_folder(explicit: str | None = None) -> Path:
    """The live data folder: the one the user named, else tally.ini next to the running (or installed) tally.exe."""
    if explicit:
        p = Path(explicit)
        if not p.is_dir():
            raise SetupError("DATA_FOLDER_NOT_FOUND", f"the data folder {explicit!r} does not exist")
        return p.resolve()
    from .tally.profile import read_tally_version
    v = read_tally_version() or {}
    exe_dir = Path(v["path"]).parent if v.get("path") else DEFAULT_TALLY_DIR
    p = tally_ini_data(exe_dir / "tally.ini")
    if not p or not p.is_dir():
        raise SetupError("DATA_FOLDER_NOT_FOUND", f"no usable `Data=` line in {exe_dir / 'tally.ini'}: give the data "
                         "folder with --data (Alt+K > Select in TallyPrime shows it)")
    return p.resolve()


def _company_file(folder: Path) -> Path | None:
    return next((folder / n for n in COMPANY_FILES if (folder / n).is_file()), None)


def _holds_guid(f: Path, guid: str) -> bool:
    blob = f.read_bytes()
    return any(g.encode(enc) in blob for g in {guid, guid.upper(), guid.lower()} for enc in ("utf-16-le", "ascii"))


def company_folder(data: Path, guid: str) -> Path:
    """The one company folder in `data` whose Company file carries this GUID."""
    hits = [d for d in sorted(data.iterdir()) if d.is_dir() and (cf := _company_file(d)) and _holds_guid(cf, guid)]
    if len(hits) != 1:
        raise SetupError("COMPANY_FOLDER_NOT_FOUND",
                         f"{'no' if not hits else len(hits)} company folder(s) in {data} carry this company's GUID"
                         + (f": {', '.join(h.name for h in hits)}" if hits else ""),
                         {"data": str(data), "guid": guid})
    return hits[0]


def guid_for(company: str) -> str:
    """The company's GUID as recorded while it was open (setup backup, an earlier copy, or a locked batch)."""
    from .setup import load
    d = load()
    for kind in ("backups", "restores", "copies"):
        for rec in (d.get(kind) or {}).values():
            if rec.get("company") == company and rec.get("guid"):
                return rec["guid"]
    import json
    for meta in sorted(state_dir().glob("*/session.json")):
        try:
            m = json.loads(meta.read_text("utf-8"))
        except ValueError:
            continue
        if m.get("company_name") == company and m.get("company_guid"):
            return m["company_guid"]
    raise SetupError("COMPANY_GUID_UNKNOWN", f"tia has not seen {company!r} open yet: open it in TallyPrime once and "
                                             "record today's backup (`tia setup backup`), then shut it and run this")


# ------------------------------------------------------------------------------------------- "in use" probe

def in_use(folder: Path) -> bool | None:
    """True if any of the company's data files is held open by another program (TallyPrime holds a loaded
    company's files), False if none is, None if this cannot be told (not Windows, no files). Read-only: each file
    is opened for reading with no sharing for an instant and closed again."""
    if os.name != "nt":
        return None
    files = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in (".1800", ".900")]
    if not files:
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value
    for f in files:
        h = k32.CreateFileW(str(f), 0x80000000, 0, None, 3, 0x80, None)   # GENERIC_READ, no sharing, OPEN_EXISTING
        if h == invalid:
            if ctypes.get_last_error() in (32, 33):                        # sharing / lock violation
                return True
            continue
        k32.CloseHandle(h)
    return False


# ------------------------------------------------------------------------------------------- copy

def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")[:40] or "company"


def _inside(a: Path, b: Path) -> bool:
    return a == b or b in a.parents


def _tree(p: Path) -> dict[str, int]:
    return {str(f.relative_to(p)): f.stat().st_size for f in p.rglob("*") if f.is_file()}


def how_to_load(dest: Path, company: str, live: Path) -> list[str]:
    return [
        "In TallyPrime: Alt+K (Company) > Shut, for every open company (the live one above all).",
        "Alt+K (Company) > Select (or F3). On that screen choose “Specify Path” (called “Select from Drive” or "
        "“Change Path” in some releases).",
        f"Enter this folder: {dest}",
        f"Pick “{company}” from the list. The path shown must be {dest}, NOT {live}.",
        "Tell the AI it is open: it then checks and asks you before marking it TRIAL COPY.",
    ]


def copy(company: str, *, ts, data: str | None = None, to: str | None = None, now: datetime | None = None) -> dict:
    """Copy the SHUT company's folder into a new trial folder and record it (setup step 5)."""
    from .setup import record_copy_folder
    now = now or datetime.now()
    guid = guid_for(company)
    loaded = ts.companies()                                         # TALLY_UNREACHABLE: Tally must answer
    if any(c["guid"] == guid or c["name"] == company for c in loaded):
        raise SetupError("COMPANY_IS_LOADED", f"{company!r} is open in TallyPrime; shut it there (Alt+K > Shut), keep "
                         "TallyPrime running, and run this again", {"loaded": [c["name"] for c in loaded]})
    live_data = data_folder(data)
    src = company_folder(live_data, guid)
    if in_use(src):
        raise SetupError("COMPANY_IS_LOADED", f"the files in {src} are in use (the company is open in a TallyPrime, "
                         "perhaps another one): shut it there and run this again", {"folder": str(src)})
    dest = Path(to) if to else home() / "trial_copies" / f"{_slug(company)}-{now:%Y%m%d-%H%M%S}"
    dest = dest.resolve()
    if _inside(dest, live_data) or _inside(live_data, dest):
        raise SetupError("COPY_FOLDER_NOT_SEPARATE", f"the trial copy must not be inside (or around) the live data "
                         f"folder {live_data}")
    if dest.exists() and any(dest.iterdir()):
        raise SetupError("COPY_FOLDER_EXISTS", f"{dest} already exists and is not empty: name a new folder (--to)")
    want = _tree(src)
    size = sum(want.values())
    probe = dest
    while not probe.exists():
        probe = probe.parent
    if shutil.disk_usage(probe).free < size * 1.1 + 50_000_000:
        raise SetupError("NOT_ENOUGH_SPACE", f"the copy needs {size / 1e6:.0f} MB; {probe} has "
                         f"{shutil.disk_usage(probe).free / 1e6:.0f} MB free: name another folder with --to")
    target = dest / src.name
    try:
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, target)
        got = _tree(target)
        if got != want:
            raise OSError(f"copied {len(got)} files, expected {len(want)} (or sizes differ)")
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)
        raise SetupError("COPY_FAILED", f"copying {src} failed, the copy was removed and the live folder was only "
                                        f"read: {e}") from None
    rec = record_copy_folder(company, guid, str(dest), source_data=str(live_data), source_folder=str(src),
                             files=len(want), size=size)
    return {"ok": True, "company": company, "guid": guid, "live_folder": str(src), "copied_to": str(dest),
            "company_folder": str(target), "files": len(want), "size_mb": round(size / 1e6, 1), "recorded": rec,
            "how_to_load": how_to_load(dest, company, live_data),
            "next": f"after the user loaded it ALONE: tia copy-company --company \"{company}\" --mark"}


def check_loaded_copy(rr: dict) -> dict:
    """With the copy loaded: which folder does Tally hold open? Refuses when it is the live one."""
    src, cp = Path(rr["source_folder"]), Path(rr["folder"]) / Path(rr["source_folder"]).name
    live_busy, copy_busy = in_use(src) if src.is_dir() else None, in_use(cp) if cp.is_dir() else None
    if live_busy and not copy_busy:
        raise SetupError("COPY_IS_LIVE_FOLDER", f"TallyPrime has the LIVE company's files open ({src}), not the copy's "
                         f"({cp}): shut it (Alt+K > Shut) and load the copy from {rr['folder']}")
    if copy_busy and not live_busy:
        return {"evidence": "Windows shows TallyPrime holding the copy's files, not the live company's", "sure": True}
    return {"evidence": "Windows cannot tell which folder TallyPrime loaded: ask the user to confirm the path shown "
                        f"on Alt+K > Select is {rr['folder']}", "sure": False}


def mark(company: str, *, ts, confirm: bool) -> dict:
    """With the copy loaded ALONE: check it is the copy, then (after the user's yes) create the marker."""
    from .setup import restore_record
    from .trials import mark_copy
    guid = guid_for(company)
    rr = restore_record(guid)
    if not rr or not rr.get("source_folder"):
        raise SetupError("RESTORE_NOT_RECORDED", "no copy of this company was made with `tia copy-company` yet")
    comps = ts.companies()
    if not any(c["guid"] == guid for c in comps):
        raise SetupError("COPY_NOT_LOADED", f"the copy of {company!r} is not open in TallyPrime: load it from "
                         f"{rr['folder']}", {"how_to_load": how_to_load(Path(rr["folder"]), company,
                                                                         Path(rr["source_data"]))})
    sig = check_loaded_copy(rr)
    r = mark_copy(company, rr["folder"], confirm=confirm, ts=ts)
    out = {**r, "check": sig}
    if not confirm and not r.get("copy"):
        out["ask"] = (f"The copy of {company} is open" + (" (Windows confirms it is the copy's folder)" if sig["sure"]
                      else f": please check Alt+K > Select shows the path {rr['folder']}") +
                      f". Create the ledger “{r['marker']['ledger']}” in this copy only? (yes/no)")
    return out
