"""`tia tally calibrate`: prove the import conventions on THIS Tally install, on a test company.

Creates the approved masters, posts known vouchers one at a time and, after each, re-exports
and compares every ledger line (AMOUNT, ISDEEMEDPOSITIVE) and every ledger's closing balance,
with the Dr/Cr side decided by Tally itself ($$IsDr). Then proves that a re-post is blocked by
our REFERENCE + party GSTIN check, and (as a separate run, after the user changes the period
with Alt+F2) that a wrong period gives TALLY_PERIOD.

`tia tally post` refuses to run until state/tally_calibration.json says this install passed.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .. import gstin as G
from .. import money
from ..session import SessionError, firm_in_tally, require_locked, short_hash, state_dir, value
from . import caldates
from . import masters as M
from .dupcheck import fetch_books, find_duplicates, month_end, _d, _s
from .export import TallyError, TallySession
from .verify import GST_STATUS_MESSAGES, gst_status_problem, gst_status_text
from .voucher import Line, PurchaseVoucher

INTERSTATE_GSTIN = "27AAFCT1234K1Z" + G.check_char("27AAFCT1234K1Z")  # synthetic, Maharashtra
INTERSTATE_PARTY = "Calib Interstate Traders"

# Charges (freight etc.) are calibrated separately per mode. Never passed for accounting invoices.
CHARGES_NEVER_TESTED = {
    "passed": False,
    "finding": "never calibrated: the accounting-invoice calibration had no freight/charges line",
}
# Tally's GST status of the accounting-invoice calibration imports (read back 2026-11-26): all Uncertain.
ACCOUNTING_GST_FINDING = {
    "passed": False,
    "at": "2026-11-26",
    "finding": "the three accounting-invoice calibration imports (a: 2359/26-27, b: 2402/26-27, c: CAL-IGST/001) "
               "read back VCHGSTSTATUSISINCLUDED=No, VCHGSTSTATUSISUNCERTAIN=Yes: not clean for GST returns; "
               "cause not known yet",
    "next": "user enters CAL-ACC/004 by hand on screen; export and compare with an import of the same bill",
}


@dataclass(frozen=True)
class Master:
    name: str
    kind: str            # party | tax | purchase | plain (plain = no GST details: round-off only)
    parent: str
    gstin: str = ""
    state: str = ""
    duty_head: str = ""
    hsn: str = ""        # purchase: HSN/SAC, rate and type of supply (GST details on the ledger)
    rate: str = ""
    supply: str = "Goods"
    affects_stock: bool = False

    def gst(self, applicable_from: str) -> M.GstDetails:
        return M.GstDetails(self.supply, self.hsn, Decimal(self.rate), applicable_from)

    def xml(self, applicable_from: str) -> str:
        if self.kind == "party":
            return M.party_ledger(self.name, self.gstin, self.state, applicable_from=applicable_from,
                                  parent=self.parent)
        if self.kind == "tax":
            return M.tax_ledger(self.name, self.duty_head, self.parent)
        if self.kind == "purchase":
            return M.gst_ledger(self.name, self.parent, self.gst(applicable_from), affects_stock=self.affects_stock)
        return M.plain_ledger(self.name, self.parent, no_gst=True)


MASTERS = [
    Master("Kestrel Chemicals Pvt Ltd", "party", "Sundry Creditors", "08CRLCA7343Q1ZX", "Rajasthan"),
    # GST details on purchase ledgers (user, 2026-11-26). The live test company's two purchase ledgers were
    # created plain before this rule; Tally defaulted them to "Inventory values are affected = Yes".
    Master("Purchase @5% Local", "purchase", "Purchase Accounts", hsn="25210090", rate="5", affects_stock=True),
    Master("Input CGST", "tax", "Duties & Taxes", duty_head="CGST"),
    Master("Input SGST", "tax", "Duties & Taxes", duty_head="SGST/UTGST"),
    Master("Input IGST", "tax", "Duties & Taxes", duty_head="IGST"),
    Master("Round Off", "plain", "Indirect Expenses"),
    Master(INTERSTATE_PARTY, "party", "Sundry Creditors", INTERSTATE_GSTIN, "Maharashtra"),
    Master("Purchase @5% Interstate", "purchase", "Purchase Accounts", hsn="25210090", rate="5",
           affects_stock=True),
]

# (test id, description, date, reference, party, party gstin, party state,
#  taxable, cgst, sgst, igst, printed total, purchase ledger)
BILLS = [
    ("a", "negative round-off", "20261025", "2359/26-27", "Kestrel Chemicals Pvt Ltd", "08CRLCA7343Q1ZX",
     "Rajasthan", "26568.00", "664.20", "664.20", "0", "27896.00", "Purchase @5% Local"),
    ("b", "positive round-off", "20261029", "2402/26-27", "Kestrel Chemicals Pvt Ltd", "08CRLCA7343Q1ZX",
     "Rajasthan", "26190.00", "654.75", "654.75", "0", "27500.00", "Purchase @5% Local"),
    ("c", "inter-state IGST", "20261030", "CAL-IGST/001", INTERSTATE_PARTY, INTERSTATE_GSTIN,
     "Maharashtra", "10000.00", "0", "0", "500.00", "10500.00", "Purchase @5% Interstate"),
]


def fy_of(yyyymmdd: str) -> str:
    y, m = int(yyyymmdd[:4]), int(yyyymmdd[4:6])
    start = y if m >= 4 else y - 1
    return f"{start}-{str(start + 1)[2:]}"


class Calibration:
    def __init__(self, session: str, ts: TallySession, allow_other_companies: bool = False):
        self.session, self.ts, self.allow_other = session, ts, allow_other_companies
        self.profile, self.meta = require_locked(session)
        self.company = value(self.profile, "company_name")
        self.guid = value(self.profile, "company_guid")
        self.results_path = state_dir() / session / "calibration.json"
        self.state = json.loads(self.results_path.read_text("utf-8")) if self.results_path.exists() else \
            {"session": session, "rows": [], "observations": {}}
        self._window: tuple[str, str] | None = None

    # ---------------------------------------------------------- dates inside Tally's current period
    @property
    def window(self) -> tuple[str, str]:
        if getattr(self, "_window", None) is None:
            self._window = caldates.for_company(self.ts, self.company, self.guid)
        return self._window

    def d(self, template: str) -> str:
        """The voucher date for a template date of BILLS (see caldates)."""
        return caldates.actual(template, self.window)

    # ---------------------------------------------------------- bookkeeping
    def row(self, test: str, expected: str, actual: str, passed: bool, **detail) -> bool:
        self.state["rows"] = [r for r in self.state["rows"] if r["test"] != test]
        self.state["rows"].append({"test": test, "expected": expected, "actual": actual,
                                   "pass": bool(passed), "at": datetime.now().isoformat(timespec="seconds"),
                                   **({"detail": detail} if detail else {})})
        self.save()
        return bool(passed)

    def observe(self, key: str, val) -> None:
        self.state["observations"][key] = val
        self.save()

    def save(self) -> None:
        self.results_path.write_text(json.dumps(self.state, indent=2, ensure_ascii=False), encoding="utf-8")

    def preflight(self) -> dict:
        info = firm_in_tally(self.ts, self.profile)
        if len(info["loaded_companies"]) > 1 and not self.allow_other:
            raise SessionError("OTHER_COMPANIES_LOADED",
                               "calibration writes to Tally, so only the test company may be loaded. "
                               "Shut the other companies in TallyPrime and run this again.",
                               {"loaded": info["loaded_companies"]})
        return info

    def _import(self, slug: str, report: str, body: str) -> dict:
        self.preflight()  # re-checked before every single write
        return self.ts.import_xml(slug, M.import_envelope(self.company, report, body))

    # ---------------------------------------------------------- step 2: masters
    def masters(self) -> bool:
        self.preflight()
        before = self.ts.ledgers(self.company)
        responses = {}
        for m in MASTERS:
            if m.name in before:
                responses[m.name] = "already existed (not re-created)"
                continue
            r = self._import(f"create_master_{m.name}", "All Masters", m.xml(value(self.profile, "books_from")))
            responses[m.name] = {k: r[k] for k in ("created", "altered", "errors", "exceptions", "line_errors")}
            if not r["ok"]:
                self.observe(f"master_import_failure_{m.name}", r["raw"])
        after = self.ts.ledgers(self.company)
        all_ok = True
        for m in MASTERS:
            got = after.get(m.name)
            if got is None:
                all_ok &= self.row(f"2 master {m.name}", "exists", "missing after import", False,
                                   response=responses.get(m.name))
                continue
            exp = {"parent": m.parent}
            act = {"parent": got["parent"]}
            if m.kind == "party":
                exp.update(gstin=m.gstin, registration_type="Regular", state=m.state)
                act.update(gstin=got["gstin"], registration_type=got["registration_type"],
                           state=got["mailing_state"] or got["gst_state"] or got["place_of_supply"])
            if m.kind == "tax":
                exp.update(duty_head=m.duty_head, tax_type="GST")
                act.update(duty_head=got["duty_head"], tax_type=got["tax_type"])
            all_ok &= self.row(f"2 master {m.name}", _kv(exp), _kv(act), exp == act,
                               response=responses.get(m.name), master_partygstin=got["master_partygstin"])
        self.observe("ledgers_after_masters", {m.name: after.get(m.name) for m in MASTERS})
        return all_ok

    # ---------------------------------------------------------- step 3: vouchers
    def voucher(self, bill: tuple) -> PurchaseVoucher:
        tid, desc, dt, ref, party, pgstin, pstate, taxable, cgst, sgst, igst, total, purchase = bill
        ro = money.round_off(total, taxable, cgst, sgst, igst)
        if ro.severity == "block":
            raise ValueError(f"bill {tid}: round-off {ro.amount} is above ₹1.00")
        lines = [Line(purchase, money.to_paise(taxable)), Line("Input CGST", money.to_paise(cgst)),
                 Line("Input SGST", money.to_paise(sgst)), Line("Input IGST", money.to_paise(igst)),
                 Line("Round Off", ro.paise)]
        return PurchaseVoucher(
            date=self.d(dt), voucher_type=value(self.profile, "default_purchase_voucher_type"), reference=ref,
            party_ledger=party, party_gstin=pgstin, party_state=pstate,
            place_of_supply=value(self.profile, "state"), total_paise=ro.total, lines=lines,
            narration=f"Imported by tally-invoice-agent · calibration test {tid} ({desc}) · "
                      f"firm {short_hash(self.meta)}",
            company_gstin=value(self.profile, "gstin"), company_state=value(self.profile, "state"),
            company_registration=value(self.profile, "gst_registration_name"),
            company_registration_type=value(self.profile, "gst_registration_type"))

    def _posted_path(self) -> Path:
        return state_dir() / "posted.jsonl"

    def _posted_keys(self) -> set:
        p = self._posted_path()
        if not p.exists():
            return set()
        keys = set()
        for line in p.read_text("utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                keys.add(tuple(r["key"]))
        return keys

    def _key(self, v: PurchaseVoucher) -> tuple:
        return (self.guid, v.party_gstin, v.reference.upper(), fy_of(v.date))

    def _books_hits(self, v: PurchaseVoucher, slug: str) -> tuple[list, dict]:
        books = fetch_books(self.ts, self.company, [v.date], value(self.profile, "books_from"), slug_prefix=slug)
        ledgers = self.ts.ledgers(self.company)
        return find_duplicates(books["vouchers"], ledgers, v.reference, v.party_gstin), books

    def post_bill(self, bill: tuple) -> bool:
        tid = bill[0]
        v = self.voucher(bill)
        v.check_balanced()
        self.preflight()
        hits, books = self._books_hits(v, f"precheck_{tid}")
        if hits or self._key(v) in self._posted_keys():
            # Already posted by an earlier calibration run: verify it, never post twice.
            self.observe(f"bill_{tid}_already_posted", hits)
        else:
            before = self.ts.ledger_balances(self.company)
            r = self._import(f"post_{tid}", "Vouchers", v.to_xml())
            self.observe(f"import_response_{tid}", r)
            if not self.row(f"3{tid} import response", "CREATED=1, ERRORS=0, no LINEERROR",
                            f"CREATED={r['created']}, ERRORS={r['errors']}, LINEERROR={r['line_errors'] or 'none'}",
                            r["ok"] and r["created"] == 1):
                return False
            self._append_posted(v, r)
            after = self.ts.ledger_balances(self.company)
            self._check_balances(tid, v, before, after)
        return self._check_reexport(tid, v)

    def _append_posted(self, v: PurchaseVoucher, r: dict) -> None:
        rec = {"key": list(self._key(v)), "company": self.company, "reference": v.reference,
               "date": v.date, "total": money.fmt(v.total_paise), "lastvchid": r.get("lastvchid"),
               "firm_profile_sha256": self.meta["firm_profile_sha256"], "session": self.session,
               "source": "calibration", "at": datetime.now().isoformat(timespec="seconds")}
        with self._posted_path().open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _check_reexport(self, tid: str, v: PurchaseVoucher) -> bool:
        d = _d(v.date)
        got = [x for x in self.ts.purchase_vouchers(self.company, _s(d.replace(day=1)), _s(month_end(d)),
                                                    slug=f"reexport_{tid}")
               if x["reference"] == v.reference]
        self.observe(f"reexport_{tid}", got)
        if not self.row(f"3{tid} re-export finds voucher once", "1 voucher, not optional/cancelled",
                        f"{len(got)} found" + (f", optional={got[0]['optional']}, cancelled={got[0]['cancelled']}"
                                               if got else ""),
                        len(got) == 1 and not got[0]["optional"] and not got[0]["cancelled"]):
            return False
        x = got[0]
        ok = self.row(f"3{tid} header", f"REFERENCE={v.reference}, party={v.party_ledger}, "
                                        f"PARTYGSTIN={v.party_gstin}, date={v.date}",
                      f"REFERENCE={x['reference']}, party={x['party']}, PARTYGSTIN={x['party_gstin'] or '(blank)'}, "
                      f"date={x['date']}",
                      x["reference"] == v.reference and x["party"] == v.party_ledger
                      and x["party_gstin"] == v.party_gstin and x["date"] == v.date)
        sent = {}
        for l in v.all_lines():
            sent[l.ledger] = (l.amount_paise, l.deemed_positive)
        recv: dict[str, list] = {}
        for e in x["entries"]:
            recv.setdefault(e["ledger"], []).append((e["paise"], e["isdeemedpositive"]))
        for ledger, (amt, dp) in sent.items():
            r = recv.get(ledger, [])
            act = ", ".join(f"AMOUNT {money.fmt(a)} ISDEEMEDPOSITIVE={d_}" for a, d_ in r) or "line missing"
            ok &= self.row(f"3{tid} line {ledger}", f"AMOUNT {money.fmt(amt)} ISDEEMEDPOSITIVE={dp}", act,
                           r == [(amt, dp)])
        extra = sorted(set(recv) - set(sent))
        if extra:
            ok &= self.row(f"3{tid} no extra lines", "none", ", ".join(extra), False)
        total = sum(a for lines in recv.values() for a, _ in lines)
        ok &= self.row(f"3{tid} Σ AMOUNT in Tally", "0.00", money.fmt(total), total == 0)
        bad = gst_status_problem(x)
        ok &= self.row(f"3{tid} Tally GST status", "INCLUDED=Yes, UNCERTAIN=No",
                       gst_status_text(x) + (f" — {bad}: {GST_STATUS_MESSAGES[bad]}" if bad else ""), bad is None)
        return ok

    def _check_balances(self, tid: str, v: PurchaseVoucher, before: dict, after: dict) -> bool:
        ok = True
        for l in v.all_lines():
            b = before.get(l.ledger, {"paise": 0, "is_dr": False})
            a = after.get(l.ledger, {"paise": 0, "is_dr": False, "raw": ""})
            b_signed = b["paise"] if b["is_dr"] else -b["paise"]
            exp_signed = b_signed + l.dr_paise
            a_signed = a["paise"] if a["is_dr"] else -a["paise"]
            exp_txt = f"{money.fmt_inr(abs(exp_signed))} {'Dr' if exp_signed > 0 else 'Cr' if exp_signed < 0 else ''}".strip()
            act_txt = f"{money.fmt_inr(abs(a_signed))} {'Dr' if a_signed > 0 else 'Cr' if a_signed < 0 else ''}".strip() \
                + f" (CLOSINGBALANCE raw {a.get('raw') or 'blank'})"
            ok &= self.row(f"3{tid} balance {l.ledger}", exp_txt, act_txt, exp_signed == a_signed)
        return ok

    def bills(self) -> bool:
        """Bill-wise references reached Tally (New Ref = supplier invoice no, credit = payable)."""
        got = {b["name"]: b for b in self.ts.bills(self.company)}
        ok = True
        for bill in BILLS:
            v = self.voucher(bill)
            b = got.get(v.reference)
            exp = f"bill {v.reference}, party {v.party_ledger}, date {v.date}, {money.fmt(v.total_paise)} payable"
            act = (f"bill {b['name']}, party {b['party']}, date {b['date']}, {b['closing']} "
                   f"{'payable' if b['closing'] and money.to_paise(b['closing']) > 0 else 'receivable/blank'}"
                   if b else "no such bill")
            ok &= self.row(f"3 bills {bill[0]}", exp, act, bool(b) and b["party"] == v.party_ledger
                           and b["date"] == v.date and b["closing"] != ""
                           and money.to_paise(b["closing"]) == v.total_paise)
        return ok

    def error_example(self) -> bool:
        """Capture a real LINEERROR: a voucher naming a ledger that does not exist. Nothing is created."""
        missing = "TIA Calibration Missing Ledger"
        if missing in self.ts.ledgers(self.company):
            raise SessionError("CALIBRATION_STATE", f"ledger {missing!r} unexpectedly exists")
        v = PurchaseVoucher(date=self.d("20261031"), voucher_type=value(self.profile, "default_purchase_voucher_type"),
                            reference="CAL-ERR/001", party_ledger="Kestrel Chemicals Pvt Ltd",
                            party_gstin="08CRLCA7343Q1ZX", party_state="Rajasthan",
                            place_of_supply=value(self.profile, "state"), total_paise=10000,
                            lines=[Line(missing, 10000)],
                            narration=f"calibration error example · firm {short_hash(self.meta)}")
        before = self.ts.purchase_vouchers(self.company, *self.window, slug="error_before")
        r = self._import("error_example", "Vouchers", v.to_xml())
        self.observe("import_response_error_example", r)
        after = self.ts.purchase_vouchers(self.company, *self.window, slug="error_after")
        # ERRORS is recorded but not asserted: live Tally returned ERRORS=0 alongside a LINEERROR.
        return self.row("6 error example (missing ledger)",
                        "rejected: CREATED=0, LINEERROR present, parser ok=False, no voucher created",
                        f"CREATED={r['created']}, ERRORS={r['errors']}, LINEERROR={r['line_errors']}, "
                        f"parser ok={r['ok']}, vouchers {len(before)} -> {len(after)}",
                        r["created"] == 0 and bool(r["line_errors"]) and not r["ok"]
                        and len(after) == len(before))

    # ---------------------------------------------------------- step 4: duplicate
    def duplicate(self) -> bool:
        v = self.voucher(BILLS[0])
        self.preflight()
        hits, books = self._books_hits(v, "duplicate_a")
        in_posted = self._key(v) in self._posted_keys()
        self.observe("duplicate_books_fetch", {k: books[k] for k in ("period", "window", "clipped", "chunks",
                                                                      "fetched", "excluded")})
        return self.row("4 re-post bill a", "blocked by REFERENCE + party GSTIN books check; 0 imports sent",
                        f"books matches={len(hits)} ({', '.join(h['date'] + ' #' + h['number'] for h in hits)}); "
                        f"posted.jsonl match={in_posted}; imports sent=0",
                        bool(hits), matches=hits)

    # ---------------------------------------------------------- step 5: period trap
    def period_trap(self) -> bool:
        v = self.voucher(BILLS[0])
        self.preflight()
        period = self.ts.current_period(self.company)
        # Diagnostic: what does Tally return for the calibration window when the period excludes it?
        oct_raw = self.ts.purchase_vouchers(self.company, *self.window, slug="period_diag_window")
        self.observe("period_trap_diagnostic", {
            "current_period": period,
            "asked_for": "..".join(self.window),
            "returned": len(oct_raw),
            "returned_dates": sorted({x["date"] for x in oct_raw})})
        try:
            fetch_books(self.ts, self.company, [v.date], value(self.profile, "books_from"),
                        slug_prefix="period_trap")
            raised, msg = None, "no error: duplicate check would have run on a wrong period"
        except TallyError as e:
            raised, msg = e.code, e.message
        return self.row("5 duplicate fetch with period moved", "TALLY_PERIOD (block), Alt+F2 hint",
                        f"{raised or 'nothing raised'}: {msg}", raised == "TALLY_PERIOD",
                        current_period=list(period))

    # ---------------------------------------------------------- finish
    def finalize(self) -> dict:
        need = ["2 master", "3a ", "3b ", "3c ", "3 bills", "4 ", "5 ", "6 "]
        rows = self.state["rows"]
        missing = [n.strip() for n in need if not any(r["test"].startswith(n) for r in rows)]
        passed = not missing and all(r["pass"] for r in rows)
        out = {"passed": passed, "missing": missing}
        if passed:
            p = state_dir() / "tally_calibration.json"
            try:
                old = json.loads(p.read_text("utf-8"))
            except (FileNotFoundError, ValueError):
                old = {}
            same = (old.get("tally_host"), old.get("tally_port"), old.get("test_company_guid")) == (
                self.ts.host, self.ts.port, self.guid)
            modes = dict(old.get("modes") or {}) if same else {}     # never wipe the item-invoice record
            gst_rows = [r for r in rows if r["test"].endswith(" Tally GST status")]
            cal = {
                "passed": True, "at": datetime.now().isoformat(timespec="seconds"),
                "tally_host": self.ts.host, "tally_port": self.ts.port,
                "test_company": self.company, "test_company_guid": self.guid, "session": self.session,
                "convention": {
                    "debit": {"ISDEEMEDPOSITIVE": "Yes", "AMOUNT": "negative"},
                    "credit": {"ISDEEMEDPOSITIVE": "No", "AMOUNT": "positive"},
                    "sum_of_amounts": "0.00",
                    "voucher_mode": "Accounting Invoice (ISINVOICE=Yes, LEDGERENTRIES.LIST)",
                    "import_envelope": "TALLYREQUEST=Import Data, REPORTNAME=All Masters|Vouchers",
                    "supplier_invoice_field": "REFERENCE",
                },
                "rows": len(rows),
            }
            modes["accounting_invoice"] = {
                "passed": True, "at": cal["at"], "convention": cal["convention"],
                "charges": dict((modes.get("accounting_invoice") or {}).get("charges") or CHARGES_NEVER_TESTED),
                # rows with a GST status check exist only on runs after 2026-11-26; without them: not proven
                "gst_status": {"passed": True, "rows": len(gst_rows)} if gst_rows else dict(ACCOUNTING_GST_FINDING),
            }
            cal["modes"] = modes
            p.write_text(json.dumps(cal, indent=2, ensure_ascii=False), encoding="utf-8")
            out["calibration_file"] = str(state_dir() / "tally_calibration.json")
        return out


def calibration_passed(host: str, port: int) -> bool:
    """Gate for `tia tally post`."""
    p = state_dir() / "tally_calibration.json"
    try:
        c = json.loads(p.read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return False
    return bool(c.get("passed")) and c.get("tally_host") == host and c.get("tally_port") == port


MODES = ("accounting_invoice", "item_invoice")


class CalibrationGateError(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code, self.msg = code, msg


def check_mode_calibrated(host: str, port: int, mode: str, *, has_charges: bool) -> dict:
    """Gate for one voucher: its mode passed on this Tally install, Tally marked that mode's calibration vouchers
    GST 'Included' (not 'Uncertain'), and charges passed too if the bill has any.

    Charges (freight/cartage/packing on an additional-expense ledger) are a separate calibration: an import of
    CAL-ITEM/002 stored the tax lines as sent, but Tally's tax analysis showed taxable 23,961.00 (item only),
    not 24,461.00 (item + freight). Until a charges calibration passes, a bill with charges is refused."""
    if mode not in MODES:
        raise CalibrationGateError("UNKNOWN_MODE", f"mode {mode!r}; expected one of {', '.join(MODES)}")
    if not calibration_passed(host, port):
        raise CalibrationGateError("NOT_CALIBRATED", f"no passed calibration for Tally at {host}:{port}; "
                                                     "run `tia tally calibrate` on a test company")
    c = json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    m = (c.get("modes") or {}).get(mode)
    if mode == "accounting_invoice" and m is None:
        m = {"passed": c.get("passed")}            # file written before modes existed
    if not m or not m.get("passed"):
        raise CalibrationGateError("MODE_NOT_CALIBRATED", f"{mode} has not passed calibration on this Tally")
    if not (m.get("gst_status") or {}).get("passed"):
        why = (m.get("gst_status") or {}).get("finding") or "Tally's GST status of the calibration vouchers was " \
                                                             "never checked"
        raise CalibrationGateError("GST_STATUS_NOT_CALIBRATED",
                                   f"{mode}: calibration vouchers are not proven 'Included' in Tally's GST "
                                   f"returns: {why}")
    if has_charges and not (m.get("charges") or {}).get("passed"):
        why = (m.get("charges") or {}).get("finding") or "charges were never calibrated in this mode"
        raise CalibrationGateError("CHARGES_NOT_CALIBRATED", f"{mode} with freight/other charges: {why}")
    return m


def _kv(d: dict) -> str:
    return ", ".join(f"{k}={v or '(blank)'}" for k, v in d.items())


def results_table(rows: list[dict]) -> str:
    w = [max([len(h)] + [len(str(r[k])) for r in rows]) for h, k in
         (("test", "test"), ("expected", "expected"))]
    out = [f"{'test':<{w[0]}}  {'expected':<{w[1]}}  pass  actual"]
    for r in rows:
        out.append(f"{r['test']:<{w[0]}}  {r['expected']:<{w[1]}}  {'PASS' if r['pass'] else 'FAIL'}  {r['actual']}")
    return "\n".join(out)
