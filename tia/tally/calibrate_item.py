"""`tia tally calibrate-item`: prove ITEM-INVOICE posting on the test company.

Steps (each one separately, writes only with --confirm, and only to the company that passed the
accounting-invoice calibration: same name and GUID as state/tally_calibration.json):

  probe     read-only: company features, stock item, unit, godowns, ledger settings, Receipt Notes
  freight   create the additional-expense ledger (after the user approved its settings) and
            re-export it to prove every setting landed
  show      dry run: the figures and XML of every calibration voucher, through the same gate
            (balance + mode check) a real post uses. Nothing is sent.
  item001   29.520 MT x 815.00, CGST/SGST 2.5%, round-off +0.26
  item002   30.000 MT x 815.00 less 2% in the discount column, freight 500.00 meant to be inside the
            GST base (Tally's tax analysis showed 23,961.00: charges NOT calibrated, see finalize)
  negative  the item bill as ledger-only into a purchase ledger that affects inventory: must be
            refused before anything is sent
  multi     with other companies loaded: post item003 to the test company and prove by re-export
            that nothing changed in the others (read-only on them)
  charges   needs CAL-ITEM/004, entered by the user on screen (same figures as 002). Post item005 (same
            figures) with the freight line's GST appropriation copied from the ledger master; compare
            appropriation fields, VATEXPAMOUNT and Tally's GST status with 004
  confirm-charges --taxable V   the taxable value the USER read in item005's tax analysis (24,461.00)
  finalize  write the item-invoice mode into state/tally_calibration.json

The party ledger is given at run time (--party) and must already exist in Tally; its GSTIN and
state are read from Tally, never typed in code.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .. import money
from ..session import SessionError, short_hash, state_dir, value
from . import masters as M
from .calibrate import CHARGES_NEVER_TESTED, Calibration, _kv  # noqa: F401 (re-exported)
from .dupcheck import month_end, _d, _s
from . import caldates
from .export import TallyError, TallySession, name_of, t
from .verify import GST_STATUS_MESSAGES, gst_status_problem, gst_status_text
from .voucher import ItemPurchaseVoucher, Line, PurchaseVoucher, StockLine, VoucherError, import_xml

ITEM = "Lime Stone Chips"
GODOWN = "Main"
PURCHASE_LEDGER = "Purchase @5% Local"
FREIGHT_LEDGER = "Freight Inward"
CHARGES_TIDS = {"item005"}
TAXABLE_ROW = "7 Tally tax analysis taxable (user)"

# Charges (freight etc.) are calibrated separately and have NOT passed. finalize writes these, so re-running it
# can never mark charges as passed. Only a charges calibration confirmed by the user's own look at Tally's tax
# analysis (taxable value incl. the charge) may replace them.
CHARGES_ITEM_FINDING = {
    "passed": False,
    "at": "2026-11-26",
    "finding": "imported CAL-ITEM/002 (item 23,961.00 + Freight Inward 500.00 on an additional-expense ledger, "
               "tax 611.53 x2 sent) stored the tax as sent, but Tally's tax analysis showed taxable 23,961.00, "
               "not 24,461.00: the freight did not enter the GST base (GSTR-2/3B mismatch). Re-export: the "
               "voucher's freight line has empty APPROPRIATEFOR/GSTAPPROPRIATETO/EXCISEALLOCTYPE/ADDLALLOCTYPE "
               "and empty GSTASSESSABLEVALUE/STRDCOMPUTEDASSESSABLEVALUE; stock value excluded the freight",
    "next": "user enters CAL-ITEM/004 by hand (same figures as 002); export and compare; import CAL-ITEM/005 "
            "with those fields; pass only if its tax analysis shows 24,461.00",
}
FREIGHT_PARENT = "Direct Expenses"
TAX = {"cgst": "Input CGST", "sgst": "Input SGST"}
ROUND_OFF = "Round Off"


@dataclass(frozen=True)
class ItemBill:
    tid: str
    reference: str
    date: str          # YYYYMMDD
    qty: str
    rate: str
    discount_pct: str | None
    item_value: str    # printed line value after discount
    freight: str | None
    cgst: str
    sgst: str
    round_off: str
    total: str

    def taxable(self) -> int:
        return money.to_paise(self.item_value) + (money.to_paise(self.freight) if self.freight else 0)


BILLS = {
    "item001": ItemBill("item001", "CAL-ITEM/001", "20261025", "29.520", "815.00", None, "24058.80", None,
                        "601.47", "601.47", "0.26", "25262.00"),
    "item002": ItemBill("item002", "CAL-ITEM/002", "20261026", "30.000", "815.00", "2", "23961.00", "500.00",
                        "611.53", "611.53", "-0.06", "25684.00"),
    "item003": ItemBill("item003", "CAL-ITEM/003", "20261027", "10.000", "815.00", None, "8150.00", None,
                        "203.75", "203.75", "0.50", "8558.00"),
    # charges calibration: the same figures as 002 and as 004 (entered by the user on screen), now imported with
    # the freight line's GST appropriation copied from the ledger master (voucher.appropriation)
    "item005": ItemBill("item005", "CAL-ITEM/005", "20261028", "30.000", "815.00", "2", "23961.00", "500.00",
                        "611.53", "611.53", "-0.06", "25684.00"),
}
SCREEN_REFERENCE = "CAL-ITEM/004"     # entered by the user on Tally's voucher screen: the reference voucher
NO_CHARGES_REFERENCES = ("CAL-ITEM/001", "CAL-ITEM/003")

_QTY = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def qty_of(text: str) -> Decimal | None:
    m = _QTY.search(text or "")
    return Decimal(m.group(0).replace(",", "")) if m else None


class ItemCalibration(Calibration):
    def __init__(self, session: str, ts: TallySession, *, party: str | None = None,
                 allow_other_companies: bool = False):
        super().__init__(session, ts, allow_other_companies=allow_other_companies)
        self.results_path = state_dir() / session / "calibration_item.json"
        self.state = json.loads(self.results_path.read_text("utf-8")) if self.results_path.exists() else \
            {"session": session, "rows": [], "observations": {}}
        self.party = party
        self._refuse_unless_test_company()

    # ---------------------------------------------------------- guard: test company only
    def _refuse_unless_test_company(self) -> None:
        p = state_dir() / "tally_calibration.json"
        try:
            cal = json.loads(p.read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            raise SessionError("NOT_TEST_COMPANY", "item calibration runs only on the company that passed the "
                               "accounting-invoice calibration; state/tally_calibration.json is missing") from None
        if (cal.get("test_company"), cal.get("test_company_guid")) != (self.company, self.guid):
            raise SessionError("NOT_TEST_COMPANY",
                               f"{self.company!r} is not the calibration test company "
                               f"({cal.get('test_company')!r}); item calibration refuses any other company")

    # ---------------------------------------------------------- the voucher the user types by hand
    def hand_entry(self) -> dict:
        """CAL-ITEM/004, typed by the user on Tally's voucher screen: the reference the `charges` step compares
        with. Same figures as CAL-ITEM/002/005, dated inside this company's calibration window."""
        b = BILLS["item005"]
        return {"reference": SCREEN_REFERENCE, "date": caldates.human(self.d(b.date)),
                "voucher_type": value(self.profile, "default_purchase_voucher_type"), "mode": "Item Invoice",
                "supplier_invoice_no": SCREEN_REFERENCE, "party": self.party or "Kestrel Chemicals Pvt Ltd",
                "lines": [f"{ITEM}: {b.qty} MT @ {b.rate}, discount {b.discount_pct} %, godown {GODOWN}, "
                          f"purchase ledger {PURCHASE_LEDGER} = {b.item_value}",
                          f"{FREIGHT_LEDGER} {b.freight}", f"{TAX['cgst']} {b.cgst}", f"{TAX['sgst']} {b.sgst}",
                          f"{ROUND_OFF} {b.round_off}"],
                "total": b.total,
                "then": "save it, then run the `charges` step"}

    # ---------------------------------------------------------- 1 probe (read-only)
    def probe(self) -> bool:
        info = self.preflight()
        f = self.ts.company_features(self.company)
        ok = True
        for k, want in (("inventory_on", True), ("integrated_inventory", True), ("discount_column_on", True)):
            ok &= self.row(f"1 company {k}", str(want), str(f.get(k)), f.get(k) is want)
        for k in ("cost_centres_on", "billwise_on", "batches_on"):
            self.row(f"1 company {k} (recorded)", "recorded", str(f.get(k)), f.get(k) is not None)
        items = self.ts.stock_items(self.company)
        it = items.get(ITEM)
        ok &= self.row(f"1 stock item {ITEM}", "exists, unit MT, HSN 25210090, CGST 2.5 SGST 2.5 IGST 5",
                       _kv({"unit": it["unit"], "hsn": it["hsn"], **it["gst_rates"]}) if it else "missing",
                       bool(it) and it["unit"] == "MT" and it["hsn"] == "25210090"
                       and Decimal(it["gst_rates"].get("CGST", "0")) == Decimal("2.5")
                       and Decimal(it["gst_rates"].get("SGST/UTGST", "0")) == Decimal("2.5")
                       and Decimal(it["gst_rates"].get("IGST", "0")) == 5)
        units = self.ts.units(self.company)
        u = units.get("MT")
        ok &= self.row("1 unit MT", "3 decimals, UQC MTS", f"{u['decimals']} decimals, UQC {u['uqc']}" if u else "missing",
                       bool(u) and u["decimals"] == 3 and u["uqc"].startswith("MTS"))
        gd = self.ts.godowns(self.company)
        ok &= self.row(f"1 godown {GODOWN}", "exists", ", ".join(gd), GODOWN in gd)
        ls = self.ts.ledger_settings(self.company)
        pl = ls.get(PURCHASE_LEDGER)
        ok &= self.row(f"1 ledger {PURCHASE_LEDGER}", "Purchase Accounts, inventory values affected",
                       _kv({"parent": pl["parent"], "affects_stock": pl["affects_stock"]}) if pl else "missing",
                       bool(pl) and pl["parent"] == "Purchase Accounts" and pl["affects_stock"])
        vt = self.ts.voucher_types(self.company)
        rn_types = [v["name"] for v in vt if v["parent"] == "Receipt Note"]
        rn = self.ts.receipt_notes(self.company, value(self.profile, "books_from"), "20270331", rn_types)
        self.row("1 receipt notes (detect only, never linked)", "recorded; warn if any",
                 f"{rn['count']} found in the period Tally served {rn['served']}"
                 + (" — WARNING: this company uses Receipt Notes; tia never links to them" if rn["count"] else ""),
                 True)
        self.observe("probe", {"features": f, "stock_item": it, "unit": u, "godowns": gd,
                               "ledgers": {k: ls[k] for k in ls if k in (PURCHASE_LEDGER, FREIGHT_LEDGER, ROUND_OFF,
                                                                         *TAX.values())},
                               "receipt_notes": rn, "loaded_companies": info["loaded_companies"]})
        return ok

    # ---------------------------------------------------------- 2 freight ledger
    def freight(self) -> bool:
        self.preflight()
        before = self.ts.ledger_settings(self.company)
        if FREIGHT_LEDGER in before:
            resp = "already existed (not re-created)"
        else:
            r = self._import("create_master_freight", "All Masters", M.additional_expense_ledger(
                FREIGHT_LEDGER, FREIGHT_PARENT, appropriate_to="Goods", method="Based on Value"))
            resp = {k: r[k] for k in ("created", "altered", "errors", "exceptions", "line_errors")}
            self.observe("freight_import_response", r)
        got = self.ts.ledger_settings(self.company).get(FREIGHT_LEDGER)
        self.observe("freight_ledger_after", got)
        if not got:
            return self.row("2 freight ledger exists", "exists", f"missing after import ({resp})", False)
        method = got["method"] or got["addl_alloc_type"]
        exp = {"parent": FREIGHT_PARENT, "gst_applicable": "Not Applicable", "appropriate_for": "GST",
               "appropriate_to": "Goods", "method": "Based on Value", "affects_stock": False, "cost_centres": False}
        act = {"parent": got["parent"], "gst_applicable": got["gst_applicable"] or "(blank)",
               "appropriate_for": got["appropriate_for"], "appropriate_to": got["appropriate_to"],
               "method": method or "(blank)", "affects_stock": got["affects_stock"],
               "cost_centres": got["cost_centres"]}
        ok = True
        for k in exp:
            ok &= self.row(f"2 freight {k}", str(exp[k]), str(act[k]), exp[k] == act[k]
                           or (k == "gst_applicable" and act[k] in ("Not Applicable", "(blank)")))
        self.observe("freight_method_field", "EXCISEALLOCTYPE" if got["method"] else
                     "LEDADDLALLOCTYPE" if got["addl_alloc_type"] else "none")
        return ok

    # ---------------------------------------------------------- vouchers
    def _party(self) -> dict:
        if not self.party:
            raise SessionError("PARTY_REQUIRED", "give the existing party ledger with --party \"<name>\"")
        led = self.ts.ledgers(self.company).get(self.party)
        if not led or led["parent"] != "Sundry Creditors" or not led["gstin"]:
            raise SessionError("BAD_PARTY", f"{self.party!r} must be an existing Sundry Creditors ledger with a "
                               "GSTIN in Tally")
        return led

    def item_voucher(self, b: ItemBill, party: dict) -> ItemPurchaseVoucher:
        ro = money.round_off(b.total, money.fmt(b.taxable()), b.cgst, b.sgst)
        if ro.severity == "block" or money.to_paise(b.round_off) != ro.paise:
            raise VoucherError("BILL_ARITH", f"{b.reference}: round-off {ro.amount} vs printed {b.round_off}")
        lines = ([Line(FREIGHT_LEDGER, money.to_paise(b.freight))] if b.freight else []) + [
            Line(TAX["cgst"], money.to_paise(b.cgst)), Line(TAX["sgst"], money.to_paise(b.sgst)),
            Line(ROUND_OFF, money.to_paise(b.round_off))]
        stock = StockLine(ITEM, Decimal(b.qty), "MT", Decimal(b.rate), money.to_paise(b.item_value), GODOWN,
                          PURCHASE_LEDGER, Decimal(b.discount_pct) if b.discount_pct else None, 3)
        state = party["mailing_state"] or party["gst_state"] or party["place_of_supply"]
        return ItemPurchaseVoucher(
            date=self.d(b.date), voucher_type=value(self.profile, "default_purchase_voucher_type"), reference=b.reference,
            party_ledger=self.party, party_gstin=party["gstin"], party_state=state,
            place_of_supply=value(self.profile, "state"), total_paise=money.to_paise(b.total), lines=lines,
            narration=f"Imported by tally-invoice-agent · calibration {b.reference} (item invoice) · "
                      f"firm {short_hash(self.meta)}",
            company_gstin=value(self.profile, "gstin"), company_state=value(self.profile, "state"),
            company_registration=value(self.profile, "gst_registration_name"),
            company_registration_type=value(self.profile, "gst_registration_type"), stock=[stock])

    def show(self, only: list[str] | None = None) -> dict:
        """Dry run: figures + XML of every voucher through the real gate. Nothing is sent."""
        party = self._party()
        ls = self.ts.ledger_settings(self.company)
        out = {}
        for tid, b in BILLS.items():
            if only and tid not in only:
                continue
            v = self.item_voucher(b, party)
            try:
                xml = import_xml(v, ls, bill_has_items=True)
                gate = "passes (balanced, item mode, ledgers exist)"
            except VoucherError as e:
                xml, gate = None, f"REFUSED {e.code}: {e.message}"
            out[tid] = {"figures": figures(v, b), "gate": gate, "xml": xml}
        return out

    def post_item(self, tid: str) -> bool:
        b = BILLS[tid]
        party = self._party()
        v = self.item_voucher(b, party)
        ls = self.ts.ledger_settings(self.company)
        xml = import_xml(v, ls, bill_has_items=True)   # refuses before anything is sent
        self.preflight()
        period = self.ts.current_period(self.company)
        if not (period[0] <= self.d(b.date) <= period[1]):
            raise TallyError("TALLY_PERIOD", f"Tally's current period {period} does not include {self.d(b.date)}; set it "
                             "with Alt+F2 so the stock summary covers the voucher")
        hits, _books = self._books_hits(v, f"precheck_{tid}")
        if hits or self._key(v) in self._posted_keys():
            self.observe(f"{tid}_already_posted", hits)
            stock_before = None
        else:
            stock_before = self.ts.stock_items(self.company, to_date=period[1]).get(ITEM)
            godown_before = self.ts.godown_stock(self.company, period[1])
            bal_before = self.ts.ledger_balances(self.company)
            r = self._import(f"post_{tid}", "Vouchers", xml)
            self.observe(f"import_response_{tid}", r)
            if not self.row(f"3 {tid} import response", "CREATED=1, ERRORS=0, no LINEERROR",
                            f"CREATED={r['created']}, ERRORS={r['errors']}, LINEERROR={r['line_errors'] or 'none'}",
                            r["ok"] and r["created"] == 1):
                return False
            self._append_posted(v, r)
            bal_after = self.ts.ledger_balances(self.company)
            self._check_balances(f" {tid}", PurchaseVoucher(**{k: getattr(v, k) for k in (
                "date", "voucher_type", "reference", "party_ledger", "party_gstin", "party_state",
                "place_of_supply", "total_paise")}, lines=v.lines + [Line(PURCHASE_LEDGER, v.stock[0].amount_paise)]),
                bal_before, bal_after)
        ok = self._check_item_reexport(tid, v, b)
        stock_after = self.ts.stock_items(self.company, to_date=period[1]).get(ITEM)
        self.observe(f"{tid}_stock", {"before": stock_before, "after": stock_after})
        if stock_before is not None:
            q0, q1 = qty_of(stock_before["closing"]) or Decimal(0), qty_of(stock_after["closing"])
            ok &= self.row(f"3 {tid} stock {ITEM}", f"{q0:.3f} + {b.qty} = {q0 + Decimal(b.qty):.3f} MT",
                           f"{stock_after['closing'] or '(blank)'} (value {stock_after['closing_value'] or 'blank'})",
                           q1 is not None and q1 == q0 + Decimal(b.qty))
            godown_after = self.ts.godown_stock(self.company, period[1])
            g0 = qty_of(godown_before.get(GODOWN, {}).get("closing", "")) or Decimal(0)
            g1 = qty_of(godown_after.get(GODOWN, {}).get("closing", "")) or Decimal(0)
            others = {g: (godown_before.get(g, {}).get("closing"), godown_after[g]["closing"])
                      for g in godown_after if g != GODOWN}
            ok &= self.row(f"3 {tid} godown {GODOWN} stock", f"{g0:.3f} + {b.qty} = {g0 + Decimal(b.qty):.3f} MT; "
                           "other godowns unchanged",
                           f"{godown_after.get(GODOWN, {}).get('closing') or '(blank)'}; others "
                           + (", ".join(f"{g} {a or 0}->{c or 0}" for g, (a, c) in others.items()) or "none"),
                           g1 == g0 + Decimal(b.qty) and all(a == c for a, c in others.values()))
            # Stock value: does an imported voucher apportion the freight into stock like the screen does?
            v0 = abs(money.to_paise(stock_before["closing_value"])) if stock_before["closing_value"] else 0
            v1 = abs(money.to_paise(stock_after["closing_value"])) if stock_after["closing_value"] else 0
            delta, item_v = v1 - v0, money.to_paise(b.item_value)
            outcome = ("freight apportioned into stock" if b.freight and delta == b.taxable() else
                       "freight stayed on its ledger (not in stock value)" if b.freight and delta == item_v else
                       "item value" if delta == item_v else "UNEXPECTED")
            self.observe(f"{tid}_stock_value", {"before": money.fmt(v0), "after": money.fmt(v1),
                                                "delta": money.fmt(delta), "outcome": outcome})
            self.row(f"3 {tid} stock value {ITEM} (recorded)",
                     f"+{b.item_value}" + (f" (freight on ledger) or +{money.fmt(b.taxable())} (apportioned)"
                                           if b.freight else ""),
                     f"{money.fmt(v0)} -> {money.fmt(v1)} = +{money.fmt(delta)}: {outcome}", outcome != "UNEXPECTED")
        return ok

    def _check_item_reexport(self, tid: str, v: ItemPurchaseVoucher, b: ItemBill) -> bool:
        d = _d(v.date)
        frm, to = _s(d.replace(day=1)), _s(month_end(d))
        got = [x for x in self.ts.item_vouchers(self.company, frm, to, slug=f"reexport_{tid}")
               if x["reference"] == v.reference]
        self.observe(f"reexport_{tid}", got)
        if not self.row(f"3 {tid} re-export finds voucher once", "1 voucher, not optional/cancelled",
                        f"{len(got)} found", len(got) == 1 and not got[0]["optional"] and not got[0]["cancelled"]):
            return False
        x = got[0]
        ok = self.row(f"3 {tid} header", f"REFERENCE={v.reference}, party={v.party_ledger}, date={v.date}, "
                                         "mode Item Invoice",
                      f"REFERENCE={x['reference']}, party={x['party']}, date={x['date']}, mode {x['mode'] or '(blank)'}",
                      x["reference"] == v.reference and x["party"] == v.party_ledger and x["date"] == v.date
                      and x["mode"] == "Item Invoice")
        # ledger lines: party, freight, taxes, round-off AND (item invoice) the purchase ledger, amount + Dr/Cr
        s = v.stock[0]
        recv: dict[str, list] = {}
        for e in x["entries"]:
            recv.setdefault(e["ledger"], []).append((e["paise"], e["isdeemedpositive"]))
        for l in v.all_lines() + [Line(s.purchase_ledger, s.amount_paise)]:
            r = recv.pop(l.ledger, [])
            ok &= self.row(f"3 {tid} line {l.ledger}",
                           f"AMOUNT {money.fmt(l.amount_paise)} ISDEEMEDPOSITIVE={l.deemed_positive} "
                           f"({'Dr' if l.dr_paise > 0 else 'Cr'})",
                           ", ".join(f"AMOUNT {money.fmt(a)} ISDEEMEDPOSITIVE={dp}" for a, dp in r) or "line missing",
                           r == [(l.amount_paise, l.deemed_positive)])
        if recv:
            ok &= self.row(f"3 {tid} no extra lines", "none", ", ".join(recv), False)
        total = sum(e["paise"] for e in x["entries"])
        ok &= self.row(f"3 {tid} Σ AMOUNT (ALLLEDGERENTRIES) in Tally", "0.00", money.fmt(total), total == 0)
        # inventory line
        inv = x["inventory"]
        exp = {"item": s.item, "qty": f"{s.qty:.3f} MT", "rate": f"{s.rate:.2f}/MT",
               "discount": f"{s.discount_pct.normalize():f}" if s.discount_pct else "0 (none)",
               "value": money.fmt(-s.amount_paise), "Dr": "Yes", "godown": s.godown, "purchase ledger": s.purchase_ledger}
        if len(inv) != 1:
            return self.row(f"3 {tid} inventory line", "exactly 1 inventory line", f"{len(inv)} lines", False) and ok
        i = inv[0]
        bt = i["batches"][0] if i["batches"] else {}
        ac = i["accounts"][0] if i["accounts"] else {}
        act = {"item": i["item"], "qty": (i["billed_qty"] or "").strip(), "rate": i["rate"].strip(),
               "discount": (i["discount"] or "").strip() or "(blank)", "value": i["amount"],
               "Dr": i["isdeemedpositive"], "godown": bt.get("godown") or "(blank)",
               "purchase ledger": ac.get("ledger") or "(blank)"}
        disc = qty_of(act["discount"]) or Decimal(0)
        same = {"item": act["item"] == s.item,
                "qty": qty_of(act["qty"]) == s.qty and act["qty"].endswith("MT"),
                "rate": qty_of(act["rate"]) == s.rate,     # the printed rate, not net of discount
                "discount": disc == (s.discount_pct or 0),
                "value": bool(act["value"]) and money.to_paise(act["value"]) == -s.amount_paise,
                "Dr": act["Dr"] == "Yes", "godown": act["godown"] == s.godown,
                "purchase ledger": act["purchase ledger"] == s.purchase_ledger}
        for k in exp:
            ok &= self.row(f"3 {tid} inventory {k}", str(exp[k]), str(act[k]), same[k])
        # Stored tax vs Tally's item rate. Tally keeps no assessable value on the voucher (GSTAssessableValue,
        # AssessableValue, TaxableValue, AddlAmount ... all empty); it computes it in GST reports, which tia does
        # not export. This row proves only that the tax lines were stored as sent and match rate x printed base.
        # It does NOT prove Tally's own GST base: for CAL-ITEM/002 the user saw taxable 23,961.00 in the voucher's
        # tax analysis (freight left out). Tally's base is a user-confirmed row (charges calibration).
        rates = i.get("gst_rates", {})
        base = b.taxable()
        for head, ledger, printed in (("CGST", TAX["cgst"], b.cgst), ("SGST/UTGST", TAX["sgst"], b.sgst)):
            stored = [-a for a, _ in [(e["paise"], 0) for e in x["entries"] if e["ledger"] == ledger]]
            rate = rates.get(head)
            calc = money.pct(base, rate) if rate else None
            ok &= self.row(f"3 {tid} stored tax = item rate x printed base {head}",
                           f"{ledger} {printed} = Tally item rate {rate or '?'}% x {money.fmt(base)} "
                           f"(item {b.item_value}" + (f" + freight {b.freight})" if b.freight else ")"),
                           f"stored {', '.join(money.fmt(a) for a in stored) or 'none'}; "
                           f"{rate or '?'}% x {money.fmt(base)} = {money.fmt(calc) if calc is not None else '?'}",
                           stored == [money.to_paise(printed)] and calc == money.to_paise(printed))
        self.row(f"3 {tid} Tally assessable value (recorded)", "not stored on the voucher",
                 "no assessable/taxable field in the full voucher export; check Tally's GST reports", True)
        bad = gst_status_problem(x)          # required for every post: Uncertain = failed post
        ok &= self.row(f"3 {tid} Tally GST status", "INCLUDED=Yes, UNCERTAIN=No",
                       gst_status_text(x) + (f" — {bad}: {GST_STATUS_MESSAGES[bad]}" if bad else ""), bad is None)
        # cost centres: none sent; what did Tally store?
        cc = x.get("cost_centres", [])
        self.observe(f"cost_centres_{tid}", cc)
        self.row(f"3 {tid} cost centres (recorded)", "none sent; accepted without allocation",
                 "none stored (CATEGORYALLOCATIONS fetched, empty)" if not cc else json.dumps(cc), True)
        return ok

    # ---------------------------------------------------------- 5 negative
    def negative(self) -> bool:
        """An item bill as ledger-only into a purchase ledger that affects inventory: refused before
        anything is sent. Proven by the gate's error AND by the transport log (0 imports)."""
        party = self._party()
        b = BILLS["item001"]
        v_item = self.item_voucher(b, party)
        ledger_only = PurchaseVoucher(
            date=self.d(b.date), voucher_type=v_item.voucher_type, reference="CAL-ITEM/NEG", party_ledger=self.party,
            party_gstin=v_item.party_gstin, party_state=v_item.party_state, place_of_supply=v_item.place_of_supply,
            total_paise=v_item.total_paise, lines=[Line(PURCHASE_LEDGER, v_item.stock[0].amount_paise)] + v_item.lines,
            narration="calibration negative test (must never reach Tally)")
        ls = self.ts.ledger_settings(self.company)
        n_imports = sum(1 for e in self.ts.log if e.get("kind") == "import")
        try:
            import_xml(ledger_only, ls, bill_has_items=True)
            refused = None
        except VoucherError as e:
            refused = e
        ok = self.row("5 item bill as ledger-only, bill has items", "refused ITEM_BILL_AS_LEDGER_ONLY, 0 imports",
                      f"{refused.code if refused else 'NOT refused'}; imports sent "
                      f"{sum(1 for e in self.ts.log if e.get('kind') == 'import') - n_imports}",
                      bool(refused) and refused.code == "ITEM_BILL_AS_LEDGER_ONLY")
        try:  # even if the items were lost on the way, the inventory ledger alone refuses it
            import_xml(ledger_only, ls, bill_has_items=False)
            refused2 = None
        except VoucherError as e:
            refused2 = e
        ok &= self.row(f"5 ledger-only into {PURCHASE_LEDGER} (affects inventory)", "refused LEDGER_AFFECTS_STOCK",
                       refused2.code if refused2 else "NOT refused",
                       bool(refused2) and refused2.code == "LEDGER_AFFECTS_STOCK")
        d = _d(self.d(b.date))
        books = [x for x in self.ts.purchase_vouchers(self.company, _s(d.replace(day=1)), _s(month_end(d)),
                                                      slug="negative_books") if x["reference"] == "CAL-ITEM/NEG"]
        ok &= self.row("5 nothing in the books", "no voucher CAL-ITEM/NEG", f"{len(books)} found", not books)
        return ok

    # ---------------------------------------------------------- 6 multi-company
    def snapshot_other(self, company: str, slug: str) -> dict:
        """READ-ONLY on another company: everything a stray import would change. Company names are
        never written to the results (real client companies)."""
        d = _d(self.d(BILLS["item003"].date))
        frm, to = _s(d.replace(day=1)), _s(month_end(d))
        period = self.ts.current_period(company)
        vs = self.ts.purchase_vouchers(company, frm, to, slug=f"{slug}_vouchers")
        led = self.ts.ledgers(company)
        items = self.ts.stock_items(company)
        alt = self.ts.export(f"{slug}_alter_ids", "Company Alter Ids", "Company", company=company,
                             fetch=["NAME", "ALTVCHID", "ALTMSTID"])
        a = next((o for o in alt if name_of(o) == company), None)
        return {"period": list(period), "period_covers_bill": period[0] <= self.d(BILLS["item003"].date) <= period[1],
                "served_dates_in_window": all(frm <= x["date"] <= to for x in vs),
                "purchase_vouchers_oct": len(vs), "cal_refs": sorted(x["reference"] for x in vs
                                                                     if x["reference"].upper().startswith("CAL-")),
                "ledgers": len(led), "stock_items": len(items),
                "stock_closing": sorted((k, v["closing"]) for k, v in items.items() if v["closing"]),
                "party_ledger_present": self.party in led, "freight_ledger_present": FREIGHT_LEDGER in led,
                "item_present": ITEM in items,
                "altvchid": t(a, "ALTVCHID") if a is not None else "", "altmstid": t(a, "ALTMSTID") if a is not None else ""}

    def multi(self) -> bool:
        info = self.preflight()
        others = [c for c in info["loaded_companies"] if c != self.company]
        if not others:
            raise SessionError("NO_OTHER_COMPANY", "load 1-2 other companies alongside the test company, then "
                               "run this step with --allow-other-companies")
        before = {c: self.snapshot_other(c, f"other{i}_before") for i, c in enumerate(others)}
        self.observe("multi_before", {f"other{i}": s for i, s in enumerate(before.values())})
        cur = {i: self.ts.current_company(c) for i, c in enumerate(others)}
        self.row("6 each request routed by SVCURRENTCOMPANY", "every company resolves to itself",
                 _kv({f"other{i}": cur[i] == c for i, c in enumerate(others)}),
                 all(cur[i] == c for i, c in enumerate(others)))
        ok = self.post_item("item003")
        after = {c: self.snapshot_other(c, f"other{i}_after") for i, c in enumerate(others)}
        self.observe("multi_after", {f"other{i}": s for i, s in enumerate(after.values())})
        for i, c in enumerate(others):  # company names are not written to the results file
            b_, a_ = before[c], after[c]
            ok &= self.row(f"6 other company #{i + 1} re-export valid", f"period covers {caldates.human(self.d(BILLS['item003'].date))}, dates in window",
                           f"period {a_['period']}, dates in window {a_['served_dates_in_window']}",
                           a_["period_covers_bill"] and a_["served_dates_in_window"])
            changed = sorted(k for k in a_ if a_[k] != b_[k])
            ok &= self.row(f"6 other company #{i + 1} unchanged",
                           "identical before/after: Oct purchase vouchers, ledgers, stock items + closing qty, "
                           "AltVchID/AltMstID; no CAL-ITEM/003",
                           ("changed: " + ", ".join(f"{k} {b_[k]}->{a_[k]}" for k in changed) if changed else
                            f"identical: {a_['purchase_vouchers_oct']} Oct purchase vouchers, {a_['ledgers']} ledgers, "
                            f"{a_['stock_items']} stock items, AltVchID {a_['altvchid'] or '(n/a)'}, "
                            f"AltMstID {a_['altmstid'] or '(n/a)'}"),
                           not changed and "CAL-ITEM/003" not in a_["cal_refs"])
        return ok

    # ---------------------------------------------------------- 7 finalize
    # ---------------------------------------------------------- 7 charges (freight in the GST base)
    def charges(self) -> bool:
        """Post CAL-ITEM/005 (same figures as 002) with the freight line's GST appropriation, then compare it with
        CAL-ITEM/004, which the user entered on Tally's screen: same appropriation fields, same GST status."""
        screen = self._find_voucher(SCREEN_REFERENCE, self.d(BILLS["item005"].date), "screen_004")
        if not self.row("7 screen voucher CAL-ITEM/004 present", "1 voucher, entered by the user on screen",
                        f"{len(screen)} found", len(screen) == 1):
            return False
        ok = self.post_item("item005")
        got = self._find_voucher(BILLS["item005"].reference, self.d(BILLS["item005"].date), "compare_005")
        if len(got) != 1:
            return self.row("7 item005 re-export", "1 voucher", f"{len(got)} found", False)
        a, b = screen[0], got[0]

        def charge_fields(v: dict) -> dict:
            return {e["ledger"]: "/".join((e["appropriate_for"], e["appropriate_to"], e["method"]))
                    for e in v["entries"] if e["appropriate_for"] or e["appropriate_to"] or e["method"]}

        def vat_exp(v: dict) -> dict:
            return {e["ledger"]: e["vat_exp_amount"] for e in v["entries"] if e["vat_exp_amount"]}

        ok &= self.row("7 freight appropriation same as screen voucher", _kv(charge_fields(a)),
                       _kv(charge_fields(b)) or "(none)", bool(charge_fields(a)) and charge_fields(a) == charge_fields(b))
        ok &= self.row("7 VATEXPAMOUNT same as screen voucher", _kv(vat_exp(a)), _kv(vat_exp(b)) or "(none)",
                       vat_exp(a) == vat_exp(b))
        ok &= self.row("7 GST status same as screen voucher", _kv(a["gst_status"]), _kv(b["gst_status"]),
                       a["gst_status"] == b["gst_status"] and b["gst_status"].get("included") == "Yes")
        self.observe("charges_compare", {
            "screen": {"appropriation": charge_fields(a), "vat_exp": vat_exp(a), "gst_status": a["gst_status"]},
            "import": {"appropriation": charge_fields(b), "vat_exp": vat_exp(b), "gst_status": b["gst_status"]}})
        for ref in NO_CHARGES_REFERENCES:
            v = self._find_voucher(ref, self.d(BILLS["item005"].date), f"gst_status_{ref[-3:]}")
            bad = gst_status_problem(v[0]) if len(v) == 1 else "NOT_FOUND"
            self.row(f"8 GST status {ref} (item invoice, no charges)", "INCLUDED=Yes, UNCERTAIN=No",
                     (gst_status_text(v[0]) if len(v) == 1 else f"{len(v)} found") + (f" — {bad}" if bad else ""),
                     bad is None)
        if not any(r["test"] == TAXABLE_ROW for r in self.state["rows"]):
            self.row(TAXABLE_ROW, "24,461.00 (the user reads it in Tally)",
                     "pending: --step confirm-charges --taxable <value the user saw>", False)
        return ok

    def confirm_charges(self, taxable: str) -> bool:
        """The user's own reading of CAL-ITEM/005's tax analysis. Tally keeps no taxable value on the voucher and
        tia never exports reports, so this row comes from the user, never from tia."""
        want, got = BILLS["item005"].taxable(), money.to_paise(taxable)
        self.state["rows"] = [r for r in self.state["rows"] if r["test"] != TAXABLE_ROW]
        return self.row(TAXABLE_ROW, f"{money.fmt(want)} (item + freight)", f"{money.fmt(got)} as read by the user",
                        got == want)

    def _find_voucher(self, reference: str, date: str, slug: str) -> list[dict]:
        d = _d(date)
        return [x for x in self.ts.item_vouchers(self.company, _s(d.replace(day=1)), _s(month_end(d)), slug=slug)
                if x["reference"] == reference]

    def charges_result(self) -> dict:
        rows = [r for r in self.state["rows"] if r["test"].startswith(("7 ", "3 item005"))]
        need = ["7 screen voucher", "3 item005 import response", "3 item005 Tally GST status",
                "7 freight appropriation", "7 GST status", TAXABLE_ROW]
        missing = [n for n in need if not any(r["test"].startswith(n) for r in rows)]
        failed = [r["test"] for r in rows if not r["pass"]]
        res = {"passed": not missing and not failed, "at": datetime.now().isoformat(timespec="seconds"),
               "rows": len(rows), "missing": missing, "failed": failed}
        if res["passed"]:
            res["convention"] = (
                "charge ledger with 'Include in assessable value calculation for: GST': copy the master's "
                "APPROPRIATEFOR / GSTAPPROPRIATETO / EXCISEALLOCTYPE onto the voucher line, and VATEXPAMOUNT = "
                "AMOUNT on every non-party ledger line (as the screen voucher CAL-ITEM/004)")
        return res

    def finalize(self) -> dict:
        need = ["1 company", "2 freight", "3 item001", "3 item002", "5 ", "6 "]
        rows = self.state["rows"]
        missing = [n.strip() for n in need if not any(r["test"].startswith(n) for r in rows)]
        failed = [r["test"] for r in rows if not r["pass"]]
        passed = not missing and not failed
        out = {"passed": passed, "missing": missing, "failed": failed}
        p = state_dir() / "tally_calibration.json"
        cal = json.loads(p.read_text("utf-8"))
        modes = cal.setdefault("modes", {})
        modes.setdefault("accounting_invoice", {"passed": cal.get("passed"), "at": cal.get("at"),
                                                "convention": cal.get("convention")})
        modes["accounting_invoice"].setdefault("charges", dict(CHARGES_NEVER_TESTED))
        charges = self.charges_result()
        out["charges"] = charges
        gst_rows = [r for r in rows if r["test"].startswith("8 GST status")
                    or (r["test"].startswith("3 ") and r["test"].endswith(" Tally GST status"))]
        gst_ok = (bool(gst_rows) and all(r["pass"] for r in gst_rows)
                  and all(any(ref in r["test"] for r in gst_rows) for ref in NO_CHARGES_REFERENCES))
        out["gst_status"] = gst_ok
        modes["item_invoice"] = {
            "passed": passed, "at": datetime.now().isoformat(timespec="seconds"), "session": self.session,
            "rows": len(rows), "failed": failed, "missing": missing,
            "convention": {
                "VCHENTRYMODE": "Item Invoice",
                "inventory_line": "ALLINVENTORYENTRIES.LIST: STOCKITEMNAME, ISDEEMEDPOSITIVE=Yes, AMOUNT negative, "
                                  "RATE 'r/UNIT', DISCOUNT (percent, discount column), ACTUALQTY/BILLEDQTY ' q UNIT'",
                "godown": "BATCHALLOCATIONS.LIST GODOWNNAME, BATCHNAME 'Primary Batch'",
                "purchase_ledger": "ACCOUNTINGALLOCATIONS.LIST (ledger with Inventory values are affected = Yes)",
                "ledger_only_into_inventory_ledger": "refused before Tally (ITEM_BILL_AS_LEDGER_ONLY / "
                                                     "LEDGER_AFFECTS_STOCK)",
                "receipt_notes": "detected and warned, never linked",
            },
            "charges": charges if charges["passed"] else {**CHARGES_ITEM_FINDING, "last_attempt": charges},
            "gst_status": {"passed": gst_ok, "rows": len(gst_rows),
                           **({} if gst_ok else {"finding": "Tally's GST status of the item calibration vouchers is "
                                                            "not proven Included"})},
        }
        p.write_text(json.dumps(cal, indent=2, ensure_ascii=False), encoding="utf-8")
        out["calibration_file"] = str(p)
        return out


def figures(v: ItemPurchaseVoucher, b: ItemBill) -> list[tuple[str, str, str]]:
    """(line, Dr, Cr) for the user to approve before posting."""
    s = v.stock[0]
    rows = [(f"{s.item} {s.qty} MT x {s.rate}" + (f" less {s.discount_pct}% (discount column)"
                                                    if s.discount_pct else "")
             + f", godown {s.godown} -> {s.purchase_ledger}", money.fmt(s.amount_paise), "")]
    for l in v.lines:
        rows.append((l.ledger, money.fmt(l.dr_paise) if l.dr_paise > 0 else "",
                     money.fmt(-l.dr_paise) if l.dr_paise < 0 else ""))
    rows.append((f"{v.party_ledger} (party, bill {v.reference})", "", money.fmt(v.total_paise)))
    dr = s.amount_paise + sum(l.dr_paise for l in v.lines if l.dr_paise > 0)
    cr = v.total_paise - sum(l.dr_paise for l in v.lines if l.dr_paise < 0)
    rows.append(("TOTAL", money.fmt(dr), money.fmt(cr)))
    rows.append((f"GST base (item value{' + freight' if b.freight else ''})", money.fmt(b.taxable()), ""))
    return rows
