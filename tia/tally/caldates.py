"""Calibration voucher dates: inside the test company's current period, never fixed.

The calibration bills were designed with dates 25-31 Oct 2026 (the "template" dates in BILLS). On a new install
each template date is moved into a window inside Tally's current period (SVFROMDATE..SVTODATE of the test company,
read from Tally) and not after today. The window is chosen once per test company (by GUID) and stored in
state/calibration_dates.json, so every step, re-run and duplicate check of that company uses the same dates.

Window: the month of min(period end, today), from its first day (or the period start) to that day. If that leaves
fewer than 7 days and the previous month is inside the period, the whole previous month is used instead. Template
offsets (25 Oct = day 0 ... 31 Oct = day 6) are kept where the window allows and clipped to its last day otherwise;
two calibration vouchers on the same date are fine (each has its own reference).
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from ..session import state_dir

TEMPLATE_START = date(2026, 10, 25)


def _d(s: str) -> date:
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def _s(d: date) -> str:
    return d.strftime("%Y%m%d")


def choose_window(period_from: str, period_to: str, today: date | None = None) -> tuple[str, str]:
    today = today or date.today()
    pf, pt = _d(period_from), _d(period_to)
    if pt < pf:
        raise ValueError(f"Tally's current period ends before it starts: {period_from}..{period_to}")
    hi = min(pt, today) if today >= pf else pt
    lo = max(pf, hi.replace(day=1))
    if (hi - lo).days < 6:
        prev_end = hi.replace(day=1) - timedelta(days=1)
        prev_start = prev_end.replace(day=1)
        if prev_start >= pf:
            lo, hi = prev_start, prev_end
    return _s(lo), _s(hi)


def actual(template: str, window: tuple[str, str]) -> str:
    """The real date for a template date (YYYYMMDD) inside the window."""
    lo, hi = _d(window[0]), _d(window[1])
    off = max(0, (_d(template) - TEMPLATE_START).days)
    return _s(lo + timedelta(days=min(off, (hi - lo).days)))


def _path():
    return state_dir() / "calibration_dates.json"


def stored(guid: str) -> dict | None:
    try:
        return json.loads(_path().read_text("utf-8")).get(guid)
    except (FileNotFoundError, ValueError):
        return None


def for_company(ts, company: str, guid: str, today: date | None = None) -> tuple[str, str]:
    """The stored window of this test company, or a new one from Tally's current period (then stored)."""
    s = stored(guid)
    if s:
        return tuple(s["window"])
    period = ts.current_period(company)
    if not (period and period[0] and period[1]):
        raise ValueError(f"could not read Tally's current period for {company!r}")
    w = choose_window(period[0], period[1], today)
    try:
        allw = json.loads(_path().read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        allw = {}
    allw[guid] = {"company": company, "window": list(w), "period": list(period),
                  "chosen_at": datetime.now().isoformat(timespec="seconds")}
    _path().parent.mkdir(parents=True, exist_ok=True)
    _path().write_text(json.dumps(allw, indent=1, ensure_ascii=False), encoding="utf-8")
    return w


def human(yyyymmdd: str) -> str:
    return _d(yyyymmdd).strftime("%d-%b-%Y")
