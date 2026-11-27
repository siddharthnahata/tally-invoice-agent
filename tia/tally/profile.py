"""Built-in posting profile: the import conventions proven on a live TallyPrime, shipped as the default.

Before v0.4 every install had to calibrate on a test company before posting. The conventions that calibration
proved (live, 2026-11-24 to 2026-11-26) are now built in; on each install the first bill of each posting mode is
a *trial post* on a restored copy (tia/trials.py), checked by deep read-back and by the user in the Day Book.

The optional advanced check (`tia tally calibrate*` on a test company) still exists; an explicit failure it records
for blank-HSN ledgers is honoured (LEDGER_HSN_NOT_CALIBRATED).

The Tally version of each install is recorded (setup step 3 and every plan/post); when it differs from the version
the profile was proven on, a one-line notice is shown. It never blocks: the trial posts on the copy decide.
"""
from __future__ import annotations

import functools
import json
import os
import subprocess
from pathlib import Path

from ..session import state_dir
from .calibrate import MODES, CalibrationGateError

BUILTIN = {
    "name": "tia built-in posting profile v1",
    "proven_on": {"product": "TallyPrime", "exe_version": "1.1.7.0", "dates": "2026-11-24 to 2026-11-26",
                  "evidence": "calibrate 52/52, calibrate-item 114/114 (incl. 3 companies loaded), CAL-ACC/007 and "
                              "CAL-ITEM/001/003/005 GST status Included, CAL-ITEM/005 taxable 24,461.00 read by the "
                              "user, E2E blank-HSN vouchers Included"},
    "conventions": [
        "debit = ISDEEMEDPOSITIVE Yes + negative AMOUNT; credit = No + positive; sum = 0",
        "supplier invoice number in REFERENCE; dedupe on REFERENCE + party",
        "success only if CREATED/ALTERED > 0 and no LINEERROR; imports never retried",
        "item invoice: ALLINVENTORYENTRIES.LIST, printed rate, DISCOUNT %, godown in BATCHALLOCATIONS, purchase "
        "ledger in ACCOUNTINGALLOCATIONS, VCHENTRYMODE Item Invoice",
        "freight on an additional-expense ledger: APPROPRIATEFOR / GSTAPPROPRIATETO / EXCISEALLOCTYPE copied onto "
        "the voucher line, VATEXPAMOUNT = AMOUNT on non-party lines (inside the GST base, not into stock value)",
        "accounting invoice: debit ledger with its own GST details, LineGst from the ledger",
        "GST status read back: VCHGSTSTATUSISINCLUDED Yes and VCHGSTSTATUSISUNCERTAIN No",
        "blank-HSN purchase ledger with a rate: Included (Tally's HSN summary lacks the bill's codes)",
    ],
    "features": {"accounting_invoice": True, "item_invoice": True, "item_invoice_charges": True,
                 "accounting_blank_hsn": True, "accounting_invoice_charges": False,
                 "ledger_without_gst_details": False, "ledger_gst_from_company_or_group": False,
                 "cost_centres": False},
}


def check_mode(mode: str, *, has_charges: bool) -> dict:
    """Gate for one voucher against the built-in profile. Raises CalibrationGateError."""
    if mode not in MODES:
        raise CalibrationGateError("UNKNOWN_MODE", f"mode {mode!r}; expected one of {', '.join(MODES)}")
    if has_charges and not BUILTIN["features"][f"{mode}_charges"]:
        raise CalibrationGateError("CHARGES_NOT_CALIBRATED", f"{mode} with freight/other charges is not part of "
                                   "tia's proven posting profile (the freight would fall outside Tally's GST base): "
                                   "use item-invoice mode, or enter this bill by hand in Tally")
    return {"profile": BUILTIN["name"], "mode": mode}


def _local_calibration() -> dict:
    try:
        return json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def blank_hsn_ok() -> bool:
    """Built in: yes. Refused only if the optional advanced check ran on this install and failed."""
    rec = (((_local_calibration().get("modes") or {}).get("accounting_invoice") or {})
           .get("ledger_without_hsn") or {})
    return not (rec.get("evidence") and rec.get("passed") is False)


# ------------------------------------------------------------------------------------------- Tally version

@functools.lru_cache(maxsize=1)
def read_tally_version() -> dict | None:
    """The running TallyPrime's program version (tally.exe file version), or None if it cannot be read.
    Read-only: asks Windows for the process path and the file's version info; never talks to Tally."""
    if os.name != "nt":
        return None
    ps = ("$p = (Get-Process -Name tally -ErrorAction SilentlyContinue | Select-Object -First 1).Path; "
          "if (-not $p) { $p = 'C:\\Program Files\\TallyPrime\\tally.exe' }; "
          "if (Test-Path $p) { $v = (Get-Item $p).VersionInfo; \"$p|$($v.ProductName)|$($v.ProductVersion)\" }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                             text=True, timeout=15).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if out.count("|") != 2:
        return None
    path, product, version = out.split("|")
    return {"path": path, "product": product or "TallyPrime", "exe_version": version.strip(),
            "file": Path(path).name}


def version_notice(v: dict | None) -> str | None:
    """One line when this install's Tally differs from the one the profile was proven on (never a block)."""
    want = BUILTIN["proven_on"]["exe_version"]
    if not v or not v.get("exe_version"):
        return (f"Note: could not read this computer's TallyPrime version; tia's posting profile was proven on "
                f"TallyPrime {want}. The trial posts on your copy check it.")
    if v["exe_version"] != want:
        return (f"Note: this TallyPrime is {v['exe_version']}; tia's posting profile was proven on {want}. "
                "The first post of each kind on your trial copy checks it before anything reaches live books.")
    return None
