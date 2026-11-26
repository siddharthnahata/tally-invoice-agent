"""Read-back checks every post must pass (calibration and `tia tally post` alike).

GST status: Tally keeps its own verdict on each voucher's GST return status and exports it
(VCHGSTSTATUSISINCLUDED / VCHGSTSTATUSISUNCERTAIN / VCHGSTSTATUSISEXCLUDED; `voucher_dict` -> `gst_status`).
Live, 2026-11-26: CAL-ITEM/002 (freight missing from the GST base) came back Uncertain, the same bill entered on
screen (CAL-ITEM/004) Included; the three accounting-invoice calibration imports are Uncertain too. A voucher that
is not Included, or is Uncertain, is a FAILED post: it is in the books, but not clean for the GST returns.
"""
from __future__ import annotations

GST_STATUS_MESSAGES = {
    "GST_STATUS_UNCERTAIN": "Tally marks this voucher 'Uncertain' for GST returns (it needs correction in Tally's "
                            "GST reports); the post counts as FAILED",
    "GST_STATUS_NOT_INCLUDED": "Tally does not include this voucher in the GST returns; the post counts as FAILED",
    "GST_STATUS_NOT_APPLICABLE": "Tally treats this voucher as outside GST: it will not appear in the GST returns "
                                 "and its input tax credit is lost; the post counts as FAILED",
    "GST_STATUS_MISSING": "Tally's export did not return the voucher's GST status; the post cannot be verified",
}


def gst_status_problem(v: dict) -> str | None:
    """None when Tally says Included and not Uncertain; else an error code (see GST_STATUS_MESSAGES)."""
    gs = v.get("gst_status") or {}
    if not gs.get("included") and not gs.get("uncertain"):
        return "GST_STATUS_MISSING"
    if gs.get("uncertain") == "Yes":
        return "GST_STATUS_UNCERTAIN"
    # live, CAL-ACC/006 (ledger without GST details, rate/SAC on the line): no GST flag at all, not even
    # ISAPPLICABLE. Only judged when the export carries the flag (older captures do not).
    if "applicable" in gs and gs.get("applicable") != "Yes" and gs.get("included") != "Yes":
        return "GST_STATUS_NOT_APPLICABLE"
    if gs.get("included") != "Yes":
        return "GST_STATUS_NOT_INCLUDED"
    return None


def gst_status_text(v: dict) -> str:
    gs = v.get("gst_status") or {}
    return f"INCLUDED={gs.get('included') or '(blank)'}, UNCERTAIN={gs.get('uncertain') or '(blank)'}"
