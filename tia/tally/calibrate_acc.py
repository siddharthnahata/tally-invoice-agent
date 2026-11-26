"""`tia tally calibrate-acc`: prove ACCOUNTING-INVOICE posting is clean for GST, on the test company.

Why: the three accounting-invoice calibration imports read back GST status 'Uncertain'. The user entered
CAL-ACC/004 on Tally's screen into a ledger WITH GST details (taxability, type of supply, SAC, rate): Included.
The likely cause was the debit ledger having no GST details. Real companies often have purchase ledgers without
GST rates, so both ways are calibrated (user, 2026-11-26):

  probe       read-only: the two debit ledgers' GST details, CAL-ACC/004 present and Included
  ledger006   create the ledger WITHOUT GST details for acc006 (after the user approved it)
  show        dry run: figures + XML of acc005 / acc006. Nothing is sent.
  acc005      10,170.00 + CGST/SGST 915.30 - 0.60 = 12,000.00 into "Repairs & Maintenance @18%" (GST details
              on the ledger; the line repeats them as the screen does)
  acc006      the same bill into the ledger WITHOUT GST details; the printed rate and SAC go on the voucher
              line only (field names are a hypothesis; the GST status read-back decides)
  confirm     --bill accNNN --taxable V: the taxable value the USER read in that voucher's tax analysis
  finalize    write modes.accounting_invoice.gst_status and .ledger_without_gst_details

Writes only with --confirm, only to the test company (same name + GUID as state/tally_calibration.json).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .. import money
from ..session import SessionError, short_hash, state_dir, value
from . import caldates
from . import masters as M
from .calibrate import ACCOUNTING_GST_FINDING, CHARGES_NEVER_TESTED, _kv
from .calibrate_item import ItemCalibration
from .export import TallyError, TallySession
from .verify import GST_STATUS_MESSAGES, gst_status_problem, gst_status_text
from .voucher import Line, LineGst, PurchaseVoucher, VoucherError, import_xml

GST_LEDGER = "Repairs & Maintenance @18%"            # created by the user on screen, with GST details
NO_GST_LEDGER = "Repairs & Maintenance (no GST details)"
NO_GST_PARENT = "Indirect Expenses"
# a GST-ready purchase ledger with a rate but NO HSN (bills with several HSNs): created by calibrate-masters
NO_HSN_LEDGER = "Purchase @18% (blank HSN)"
NO_HSN_PARENT = "Purchase Accounts"
BLANK_HSN_TID = "acc008"
SCREEN_REFERENCE = "CAL-ACC/004"
SAC, RATE, SUPPLY = "998719", Decimal("18"), "Services"
TAX = {"cgst": "Input CGST", "sgst": "Input SGST"}
ROUND_OFF = "Round Off"


@dataclass(frozen=True)
class AccBill:
    tid: str
    reference: str
    date: str
    ledger: str
    source: str        # ledger | voucher: where the GST details come from
    screen_fields: bool  # also send nature of transaction, ITC / reverse-charge flags, cess rows (as the screen)
    taxable: str
    cgst: str
    sgst: str
    round_off: str
    total: str
    supply: str = SUPPLY
    hsn: str = SAC
    rate: Decimal = RATE


BILLS = {
    # posted 2026-11-26 WITHOUT the screen fields: GST status Uncertain
    "acc005": AccBill("acc005", "CAL-ACC/005", "20261030", GST_LEDGER, "ledger", False,
                      "10170.00", "915.30", "915.30", "-0.60", "12000.00"),
    # same bill, line fields as on the screen voucher CAL-ACC/004 (round-off unchanged: one change at a time)
    "acc007": AccBill("acc007", "CAL-ACC/007", "20261030", GST_LEDGER, "ledger", True,
                      "10170.00", "915.30", "915.30", "-0.60", "12000.00"),
    # ledger WITHOUT GST details; posted only after a ledger-sourced voucher is Included
    "acc006": AccBill("acc006", "CAL-ACC/006", "20261031", NO_GST_LEDGER, "voucher", True,
                      "10170.00", "915.30", "915.30", "-0.60", "12000.00"),
    # blank-HSN ledger: GST from the ledger (Goods, 18 %, HSN blank); passes only if Tally reads it back Included
    "acc008": AccBill("acc008", "CAL-ACC/008", "20261031", NO_HSN_LEDGER, "ledger", True,
                      "10000.00", "900.00", "900.00", "0.00", "11800.00", supply="Goods", hsn="", rate=Decimal("18")),
}
LEDGER_TIDS = ("acc007", "acc005")      # the first that passes proves accounting-invoice GST status
TAXABLE_ROW = "7 {tid} Tally tax analysis taxable (user)"


class AccCalibration(ItemCalibration):
    def __init__(self, session: str, ts: TallySession, *, party: str | None = None):
        super().__init__(session, ts, party=party)
        self.results_path = state_dir() / session / "calibration_acc.json"
        self.state = json.loads(self.results_path.read_text("utf-8")) if self.results_path.exists() else \
            {"session": session, "rows": [], "observations": {}}

    # ---------------------------------------------------------- the voucher the user types by hand
    def hand_entry(self) -> dict:
        """CAL-ACC/004, typed by the user on Tally's voucher screen (accounting invoice into the GST ledger): the
        reference `probe` checks is GST Included. Dated inside this company's calibration window."""
        b = BILLS["acc005"]
        return {"reference": SCREEN_REFERENCE, "date": caldates.human(self.d(b.date)),
                "voucher_type": value(self.profile, "default_purchase_voucher_type"), "mode": "Accounting Invoice",
                "supplier_invoice_no": SCREEN_REFERENCE, "party": self.party or "Kestrel Chemicals Pvt Ltd",
                "lines": [f"{GST_LEDGER} {b.taxable}", f"{TAX['cgst']} {b.cgst}", f"{TAX['sgst']} {b.sgst}",
                          f"{ROUND_OFF} {b.round_off}"],
                "total": b.total,
                "then": "save it, then run the `probe` step"}

    # ---------------------------------------------------------- 1 probe (read-only)
    def probe(self) -> bool:
        self.preflight()
        g = self.ts.ledger_gst(self.company)
        a = g.get(GST_LEDGER)
        ok = self.row(f"1 ledger {GST_LEDGER}", f"GST details: {SUPPLY}, SAC {SAC}, IGST {RATE}, not inventory",
                      _kv({k: a[k] for k in ("type_of_supply", "taxability", "hsn")} | {"IGST": a["rates"].get("IGST"),
                          "affects_stock": a["affects_stock"]}) if a else "missing",
                      bool(a) and a["has_details"] and a["type_of_supply"] == SUPPLY and a["hsn"] == SAC
                      and Decimal(a["rates"].get("IGST") or 0) == RATE and not a["affects_stock"])
        b = g.get(NO_GST_LEDGER)
        self.row(f"1 ledger {NO_GST_LEDGER} (recorded)", "missing (created by step ledger006) or no GST details",
                 "missing" if not b else _kv({"has_details": b["has_details"], "affects_stock": b["affects_stock"]}),
                 not b or (not b["has_details"] and not b["affects_stock"]))
        s = self._find_voucher(SCREEN_REFERENCE, self.d(BILLS["acc005"].date), "screen_acc004")
        bad = gst_status_problem(s[0]) if len(s) == 1 else "NOT_FOUND"
        ok &= self.row("1 screen voucher CAL-ACC/004 Included", "1 voucher, INCLUDED=Yes, UNCERTAIN=No",
                       (gst_status_text(s[0]) if len(s) == 1 else f"{len(s)} found") + (f" — {bad}" if bad else ""),
                       bad is None)
        self.observe("probe", {"ledgers": {GST_LEDGER: a, NO_GST_LEDGER: b}})
        return ok

    # ---------------------------------------------------------- 2 the ledger without GST details
    def ledger006(self) -> bool:
        self.preflight()
        if NO_GST_LEDGER in self.ts.ledger_gst(self.company):
            resp = "already existed (not re-created)"
        else:
            r = self._import("create_master_no_gst", "All Masters",
                             M.plain_ledger(NO_GST_LEDGER, NO_GST_PARENT, no_gst=True))
            resp = {k: r[k] for k in ("created", "errors", "line_errors")}
            self.observe("ledger006_import_response", r)
        b = self.ts.ledger_gst(self.company).get(NO_GST_LEDGER)
        return self.row(f"2 ledger {NO_GST_LEDGER}", f"exists under {NO_GST_PARENT}, no GST details, not inventory",
                        _kv({"parent": b["parent"], "has_details": b["has_details"], "affects_stock": b["affects_stock"],
                             "import": resp}) if b else f"missing ({resp})",
                        bool(b) and b["parent"] == NO_GST_PARENT and not b["has_details"] and not b["affects_stock"])

    # ---------------------------------------------------------- vouchers
    def acc_voucher(self, b: AccBill, party: dict) -> PurchaseVoucher:
        ro = money.round_off(b.total, b.taxable, b.cgst, b.sgst)
        if ro.severity == "block" or money.to_paise(b.round_off) != ro.paise:
            raise VoucherError("BILL_ARITH", f"{b.reference}: round-off {ro.amount} vs printed {b.round_off}")
        gst = LineGst(b.source, "Taxable", b.supply, b.hsn, b.rate, ledger=b.ledger if b.source == "ledger" else "",
                      screen_fields=b.screen_fields)
        for head, amt in (("CGST", b.cgst), ("SGST/UTGST", b.sgst)):
            if money.pct(money.to_paise(b.taxable), gst.rates()[head]) != money.to_paise(amt):
                raise VoucherError("RATE_MISMATCH", f"{b.reference}: {head} {amt} is not {gst.rates()[head]}% of "
                                                    f"{b.taxable}")
        lines = [Line(b.ledger, money.to_paise(b.taxable), gst), Line(TAX["cgst"], money.to_paise(b.cgst)),
                 Line(TAX["sgst"], money.to_paise(b.sgst)), Line(ROUND_OFF, money.to_paise(b.round_off))]
        state = party["mailing_state"] or party["gst_state"] or party["place_of_supply"]
        return PurchaseVoucher(
            date=self.d(b.date), voucher_type=value(self.profile, "default_purchase_voucher_type"), reference=b.reference,
            party_ledger=self.party, party_gstin=party["gstin"], party_state=state,
            place_of_supply=value(self.profile, "state"), total_paise=money.to_paise(b.total), lines=lines,
            narration=f"Imported by tally-invoice-agent · calibration {b.reference} (accounting invoice, GST details "
                      f"from the {b.source}) · firm {short_hash(self.meta)}",
            company_gstin=value(self.profile, "gstin"), company_state=value(self.profile, "state"),
            company_registration=value(self.profile, "gst_registration_name"),
            company_registration_type=value(self.profile, "gst_registration_type"))

    def show(self, only: list[str] | None = None) -> dict:
        party = self._party()
        ls = self.ts.ledger_settings(self.company)
        out = {}
        for tid, b in BILLS.items():
            if only and tid not in only:
                continue
            v = self.acc_voucher(b, party)
            try:
                xml = import_xml(v, ls, bill_has_items=False)
                gate = "passes (balanced, accounting mode, ledgers exist)"
            except VoucherError as e:
                xml, gate = None, f"REFUSED {e.code}: {e.message}"
            out[tid] = {"figures": figures(v, b), "gate": gate, "xml": xml}
        return out

    def post_acc(self, tid: str) -> bool:
        b = BILLS[tid]
        party = self._party()
        v = self.acc_voucher(b, party)
        xml = import_xml(v, self.ts.ledger_settings(self.company), bill_has_items=False)
        self.preflight()
        period = self.ts.current_period(self.company)
        if not (period[0] <= self.d(b.date) <= period[1]):
            raise TallyError("TALLY_PERIOD", f"Tally's current period {period} does not include {self.d(b.date)}; set it "
                             "with Alt+F2")
        hits, _books = self._books_hits(v, f"precheck_{tid}")
        if hits or self._key(v) in self._posted_keys():
            self.observe(f"{tid}_already_posted", hits)
        else:
            bal_before = self.ts.ledger_balances(self.company)
            r = self._import(f"post_{tid}", "Vouchers", xml)
            self.observe(f"import_response_{tid}", r)
            if not self.row(f"3 {tid} import response", "CREATED=1, ERRORS=0, no LINEERROR",
                            f"CREATED={r['created']}, ERRORS={r['errors']}, LINEERROR={r['line_errors'] or 'none'}",
                            r["ok"] and r["created"] == 1):
                return False
            self._append_posted(v, r)
            self._check_balances(f" {tid}", v, bal_before, self.ts.ledger_balances(self.company))
        return self._check_reexport_acc(tid, v, b)

    def _check_reexport_acc(self, tid: str, v: PurchaseVoucher, b: AccBill) -> bool:
        got = self._find_voucher(v.reference, v.date, f"reexport_{tid}")
        self.observe(f"reexport_{tid}", got)
        if not self.row(f"3 {tid} re-export finds voucher once", "1 voucher, not optional/cancelled",
                        f"{len(got)} found", len(got) == 1 and not got[0]["optional"] and not got[0]["cancelled"]):
            return False
        x = got[0]
        ok = self.row(f"3 {tid} header", f"REFERENCE={v.reference}, party={v.party_ledger}, date={v.date}, "
                                         "mode Accounting Invoice",
                      f"REFERENCE={x['reference']}, party={x['party']}, date={x['date']}, mode {x['mode'] or '(blank)'}",
                      x["reference"] == v.reference and x["party"] == v.party_ledger and x["date"] == v.date
                      and x["mode"] == "Accounting Invoice")
        recv: dict[str, list] = {}
        for e in x["entries"]:
            recv.setdefault(e["ledger"], []).append(e)
        for l in v.all_lines():
            r = recv.pop(l.ledger, [])
            ok &= self.row(f"3 {tid} line {l.ledger}", f"AMOUNT {money.fmt(l.amount_paise)} "
                                                       f"ISDEEMEDPOSITIVE={l.deemed_positive}",
                           ", ".join(f"AMOUNT {money.fmt(e['paise'])} ISDEEMEDPOSITIVE={e['isdeemedpositive']}"
                                     for e in r) or "line missing",
                           [(e["paise"], e["isdeemedpositive"]) for e in r] == [(l.amount_paise, l.deemed_positive)])
            if l.gst and r:
                g = r[0]["gst"]
                want = {"taxability": l.gst.taxability, "type_of_supply": l.gst.type_of_supply, "hsn": l.gst.hsn,
                        "IGST": f"{l.gst.rate.normalize():f}"}
                have = {"taxability": g["taxability"], "type_of_supply": g["type_of_supply"], "hsn": g["hsn"],
                        "IGST": (g["rates"].get("IGST") or "").strip()}
                ok &= self.row(f"3 {tid} line GST details", _kv(want), _kv(have) + f" (source {g['source'] or '-'}, "
                                                                                 f"infer {g['rate_infer'] or '-'})",
                               want == have)
        if recv:
            ok &= self.row(f"3 {tid} no extra lines", "none", ", ".join(recv), False)
        total = sum(e["paise"] for e in x["entries"])
        ok &= self.row(f"3 {tid} Σ AMOUNT in Tally", "0.00", money.fmt(total), total == 0)
        bad = gst_status_problem(x)
        ok &= self.row(f"3 {tid} Tally GST status", "INCLUDED=Yes, UNCERTAIN=No",
                       gst_status_text(x) + (f" — {bad}: {GST_STATUS_MESSAGES[bad]}" if bad else ""), bad is None)
        row = TAXABLE_ROW.format(tid=tid)
        if not any(r["test"] == row for r in self.state["rows"]):
            self.row(row, f"{money.fmt(money.to_paise(b.taxable))} (the user reads it in Tally)",
                     f"pending: --step confirm --bill {tid} --taxable <value the user saw>", False)
        return ok

    def confirm(self, tid: str, taxable: str) -> bool:
        if tid not in BILLS:
            raise SessionError("BAD_BILL", f"--bill must be one of {', '.join(BILLS)}")
        want, got = money.to_paise(BILLS[tid].taxable), money.to_paise(taxable)
        return self.row(TAXABLE_ROW.format(tid=tid), f"{money.fmt(want)}", f"{money.fmt(got)} as read by the user",
                        got == want)

    def result(self, tid: str) -> dict:
        rows = [r for r in self.state["rows"] if r["test"].startswith((f"3 {tid} ", f"7 {tid} "))]
        need = [f"3 {tid} import response", f"3 {tid} line GST details", f"3 {tid} Tally GST status",
                TAXABLE_ROW.format(tid=tid)]
        missing = [n for n in need if not any(r["test"] == n for r in rows)]
        failed = [r["test"] for r in rows if not r["pass"]]
        return {"passed": not missing and not failed, "rows": len(rows), "missing": missing, "failed": failed}

    def blank_hsn(self) -> dict:
        """Post CAL-ACC/008 into the GST-ready ledger with a rate and a blank HSN, read it back, and record
        modes.accounting_invoice.ledger_without_hsn: passed only if the import, the line's GST details and Tally's
        GST status (Included, not Uncertain) all check out. Until it passes, posting refuses such ledgers
        (LEDGER_HSN_NOT_CALIBRATED) outside the test company."""
        tid = BLANK_HSN_TID
        self.post_acc(tid)
        rows = [r for r in self.state["rows"] if r["test"].startswith(f"3 {tid} ")]
        need = [f"3 {tid} import response", f"3 {tid} line GST details", f"3 {tid} Tally GST status"]
        have = {r["test"] for r in rows}
        missing = [n for n in need if n not in have]
        failed = [r["test"] for r in rows if not r["pass"]]
        passed = not missing and not failed
        at = datetime.now().isoformat(timespec="seconds")
        p = state_dir() / "tally_calibration.json"
        cal = json.loads(p.read_text("utf-8"))
        acc = cal.setdefault("modes", {}).setdefault("accounting_invoice", {"passed": cal.get("passed")})
        rec = {"passed": passed, "at": at, "session": self.session, "evidence": BILLS[tid].reference,
               "date": self.d(BILLS[tid].date), "ledger": NO_HSN_LEDGER, "missing": missing, "failed": failed,
               "rule": "accounting invoice into a GST purchase ledger with a rate and HSN/SAC blank reads back GST "
                       "Included on this Tally"}
        acc["ledger_without_hsn"] = rec
        p.write_text(json.dumps(cal, indent=2, ensure_ascii=False), encoding="utf-8")
        return rec

    def finalize(self) -> dict:
        tried = {tid: self.result(tid) for tid in LEDGER_TIDS}
        best = next((tid for tid in LEDGER_TIDS if tried[tid]["passed"]), None)
        r5, r6 = (tried[best] if best else {"passed": False, "tried": tried}), self.result("acc006")
        at = datetime.now().isoformat(timespec="seconds")
        p = state_dir() / "tally_calibration.json"
        cal = json.loads(p.read_text("utf-8"))
        acc = cal.setdefault("modes", {}).setdefault("accounting_invoice", {"passed": cal.get("passed")})
        acc.setdefault("charges", dict(CHARGES_NEVER_TESTED))
        acc["gst_status"] = ({"passed": True, "at": at, "session": self.session,
                              "evidence": BILLS[best].reference if best else "", **r5,
                              "convention": "debit ledger WITH GST details: the line repeats them (GSTSOURCETYPE "
                                            "Ledger, taxability, type of supply, HSN/SAC, RATEDETAILS) and every "
                                            "non-party line carries VATEXPAMOUNT = AMOUNT"}
                             if r5["passed"] else {**ACCOUNTING_GST_FINDING, "last_attempt": {"at": at, **r5}})
        acc["ledger_without_gst_details"] = (
            {"supported": True, "at": at, "evidence": "CAL-ACC/006", **r6,
             "convention": "the bill's printed rate and HSN/SAC on the voucher line (no ledger source, infer "
                           "'Specify Details Here')"}
            if r6["passed"] else
            {"supported": False, "at": at, **r6,
             "rule": "the debit ledger must carry GST details (taxability, type of supply, HSN/SAC, rate matching "
                     "the bill); otherwise refuse with LEDGER_NO_GST_DETAILS and tell the user to add them in Tally"})
        p.write_text(json.dumps(cal, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"gst_status": acc["gst_status"]["passed"],
                "ledger_without_gst_details": acc["ledger_without_gst_details"]["supported"],
                "ledger_sourced": tried, "acc006": r6, "calibration_file": str(p)}


def figures(v: PurchaseVoucher, b: AccBill) -> list[tuple[str, str, str]]:
    rows = []
    for l in v.lines:
        label = l.ledger + (f" (GST from the {l.gst.source}: {l.gst.type_of_supply}, SAC {l.gst.hsn}, "
                            f"{l.gst.rate.normalize():f}%)" if l.gst else "")
        rows.append((label, money.fmt(l.dr_paise) if l.dr_paise > 0 else "",
                     money.fmt(-l.dr_paise) if l.dr_paise < 0 else ""))
    rows.append((f"{v.party_ledger} (party, bill {v.reference})", "", money.fmt(v.total_paise)))
    dr = sum(l.dr_paise for l in v.lines if l.dr_paise > 0)
    cr = v.total_paise - sum(l.dr_paise for l in v.lines if l.dr_paise < 0)
    rows.append(("TOTAL", money.fmt(dr), money.fmt(cr)))
    return rows
