"""Purchase voucher XML: accounting-invoice mode and item-invoice mode.

Sign convention (HYPOTHESIS until `tia tally calibrate` confirms it on the user's Tally):
  debit line  -> ISDEEMEDPOSITIVE=Yes, AMOUNT negative
  credit line -> ISDEEMEDPOSITIVE=No,  AMOUNT positive
  Σ AMOUNT over all lines == 0.00 exactly (money.assert_balanced).
Internally a line carries `dr_paise`: positive = debit, negative = credit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .. import money
from .client import xml_escape as x


@dataclass(frozen=True)
class LineGst:
    """GST details of an accounting-invoice debit line (the purchase/expense ledger).

    source "ledger": the ledger master carries them; the line repeats them as Tally's screen does (CAL-ACC/004:
      GSTSOURCETYPE/HSNSOURCETYPE Ledger, GSTOVRDNTAXABILITY, GSTOVRDNTYPEOFSUPPLY, GSTHSNNAME, RATEDETAILS,
      infer applicability "As per Masters/Company"); GST status Included.
    source "voucher": the ledger has none; the bill's printed rate and HSN/SAC go on the line only. HYPOTHESIS
      (CAL-ACC/006): same line fields, no ledger source, infer applicability "Specify Details Here"."""
    source: str                # ledger | voucher
    taxability: str
    type_of_supply: str        # Goods | Services
    hsn: str
    rate: Decimal              # integrated rate; CGST = SGST/UTGST = rate / 2
    ledger: str = ""           # source ledger (source "ledger")
    # CAL-ACC/005 sent the line GST fields WITHOUT these and came back Uncertain: Tally left the nature of
    # transaction (GSTOVRDNSTOREDNATURE), ineligible-ITC and reverse-charge flags empty instead of inferring them.
    # The screen voucher (CAL-ACC/004, Included) has them, plus Cess / State Cess rate rows at 0.
    screen_fields: bool = True

    def scalars_xml(self) -> str:
        infer = "As per Masters/Company" if self.source == "ledger" else "Specify Details Here"
        src = (f"<GSTSOURCETYPE>Ledger</GSTSOURCETYPE><GSTLEDGERSOURCE>{x(self.ledger)}</GSTLEDGERSOURCE>"
               f"<HSNSOURCETYPE>Ledger</HSNSOURCETYPE><HSNLEDGERSOURCE>{x(self.ledger)}</HSNLEDGERSOURCE>"
               if self.source == "ledger" else "")
        extra = ("<GSTOVRDNINELIGIBLEITC>&#4; Not Applicable</GSTOVRDNINELIGIBLEITC>"
                 "<GSTOVRDNISREVCHARGEAPPL>&#4; Not Applicable</GSTOVRDNISREVCHARGEAPPL>"
                 "<GSTOVRDNSTOREDNATURE>&#4; System Inferred</GSTOVRDNSTOREDNATURE>" if self.screen_fields else "")
        return (f"{extra}<GSTOVRDNTAXABILITY>{x(self.taxability)}</GSTOVRDNTAXABILITY>{src}"
                f"<GSTOVRDNTYPEOFSUPPLY>{x(self.type_of_supply)}</GSTOVRDNTYPEOFSUPPLY>"
                f"<GSTRATEINFERAPPLICABILITY>{infer}</GSTRATEINFERAPPLICABILITY>"
                f"<GSTHSNNAME>{x(self.hsn)}</GSTHSNNAME>"
                f"<GSTHSNINFERAPPLICABILITY>{infer}</GSTHSNINFERAPPLICABILITY>")

    def rates(self) -> dict[str, Decimal]:
        r = Decimal(self.rate)
        return {"CGST": r / 2, "SGST/UTGST": r / 2, "IGST": r}

    def rates_xml(self) -> str:
        rows = [(h, "Based on Value", f"{Decimal(v).normalize():f}") for h, v in self.rates().items()]
        if self.screen_fields:
            rows += [("Cess", "&#4; Not Applicable", "0"), ("State Cess", "Based on Value", "0")]
        return "".join("<RATEDETAILS.LIST>"
                       f"<GSTRATEDUTYHEAD>{x(h)}</GSTRATEDUTYHEAD><GSTRATEVALUATIONTYPE>{t}</GSTRATEVALUATIONTYPE>"
                       f"<GSTRATE>{r}</GSTRATE><GSTRATEPERUNIT>0</GSTRATEPERUNIT></RATEDETAILS.LIST>"
                       for h, t, r in rows)


@dataclass(frozen=True)
class Line:
    ledger: str
    dr_paise: int  # + debit, - credit
    gst: LineGst | None = None

    @property
    def amount_paise(self) -> int:
        """Tally AMOUNT: the negative of the debit."""
        return -self.dr_paise

    @property
    def deemed_positive(self) -> str:
        return "Yes" if self.dr_paise > 0 else "No"


@dataclass
class PurchaseVoucher:
    date: str                     # YYYYMMDD (bill date)
    voucher_type: str             # a type whose PARENT is Purchase
    reference: str                # supplier invoice no -> REFERENCE (never VOUCHERNUMBER)
    party_ledger: str
    party_gstin: str
    party_state: str
    place_of_supply: str
    total_paise: int              # bill total, credited to the party
    lines: list[Line]             # purchase, taxes, round-off, charges (party line is added here)
    narration: str = ""
    company_gstin: str | None = None
    company_state: str | None = None
    company_registration: str | None = None   # TAXUNIT name, e.g. "Rajasthan Registration"
    company_registration_type: str = "Regular"
    party_registration_type: str = "Regular"
    extra: dict = field(default_factory=dict)

    def all_lines(self) -> list[Line]:
        return [Line(self.party_ledger, -self.total_paise)] + [l for l in self.lines if l.dr_paise != 0]

    def check_balanced(self) -> None:
        money.assert_balanced([l.amount_paise for l in self.all_lines()],
                              what=f"voucher {self.reference}")

    def header_xml(self, mode: str) -> list[str]:
        parts = [
            f'<VOUCHER VCHTYPE="{x(self.voucher_type)}" ACTION="Create" OBJVIEW="Invoice Voucher View">',
            f"<DATE>{self.date}</DATE><REFERENCEDATE>{self.date}</REFERENCEDATE>",
            f"<VOUCHERTYPENAME>{x(self.voucher_type)}</VOUCHERTYPENAME>",
            f"<REFERENCE>{x(self.reference)}</REFERENCE>",
            f"<PARTYLEDGERNAME>{x(self.party_ledger)}</PARTYLEDGERNAME>",
            f"<PARTYNAME>{x(self.party_ledger)}</PARTYNAME>",
            f"<PARTYGSTIN>{x(self.party_gstin)}</PARTYGSTIN>",
            f"<GSTREGISTRATIONTYPE>{x(self.party_registration_type)}</GSTREGISTRATIONTYPE>",
            f"<STATENAME>{x(self.party_state)}</STATENAME><COUNTRYOFRESIDENCE>India</COUNTRYOFRESIDENCE>",
            f"<PLACEOFSUPPLY>{x(self.place_of_supply)}</PLACEOFSUPPLY>",
        ]
        if self.company_gstin:
            parts.append(f"<CMPGSTIN>{x(self.company_gstin)}</CMPGSTIN>"
                         f"<CMPGSTREGISTRATIONTYPE>{x(self.company_registration_type)}</CMPGSTREGISTRATIONTYPE>")
        if self.company_state:
            parts.append(f"<CMPGSTSTATE>{x(self.company_state)}</CMPGSTSTATE>")
        if self.company_registration and self.company_gstin:
            parts.append(f'<GSTREGISTRATION TAXTYPE="GST" TAXREGISTRATION="{x(self.company_gstin)}">'
                         f"{x(self.company_registration)}</GSTREGISTRATION>")
        parts += [
            f"<NARRATION>{x(self.narration)}</NARRATION>",
            "<ISINVOICE>Yes</ISINVOICE><PERSISTEDVIEW>Invoice Voucher View</PERSISTEDVIEW>",
            f"<VCHENTRYMODE>{mode}</VCHENTRYMODE>",
        ]
        return parts

    def ledger_entries_xml(self, appropriation: dict[str, dict] | None = None) -> list[str]:
        """`appropriation`: ledger -> {for, to, method} for charge lines inside the GST base (item invoices).
        When any is given, every non-party line also carries VATEXPAMOUNT = AMOUNT, as on the screen voucher."""
        parts = []
        lines = self.all_lines()
        # as on the screen voucher: VATEXPAMOUNT = AMOUNT on every non-party ledger line whenever a line carries
        # GST appropriation (item invoice, CAL-ITEM/004) or GST details (accounting invoice, CAL-ACC/004)
        vat_exp = bool(appropriation) or any(l.gst for l in lines)
        for i, l in enumerate(lines):
            amt = money.fmt(l.amount_paise)
            ap = (appropriation or {}).get(l.ledger) if i else None
            parts.append("<LEDGERENTRIES.LIST>"
                         + (f"<APPROPRIATEFOR>{x(ap['for'])}</APPROPRIATEFOR>"
                            f"<GSTAPPROPRIATETO>{x(ap['to'])}</GSTAPPROPRIATETO>"
                            f"<EXCISEALLOCTYPE>{x(ap['method'])}</EXCISEALLOCTYPE>" if ap else "")
                         + f"<LEDGERNAME>{x(l.ledger)}</LEDGERNAME>"
                         + (l.gst.scalars_xml() if l.gst and i else "")
                         + f"<ISDEEMEDPOSITIVE>{l.deemed_positive}</ISDEEMEDPOSITIVE>"
                         f"<ISPARTYLEDGER>{'Yes' if i == 0 else 'No'}</ISPARTYLEDGER>"
                         f"<AMOUNT>{amt}</AMOUNT>"
                         + (f"<VATEXPAMOUNT>{amt}</VATEXPAMOUNT>" if vat_exp and i else "")
                         + (l.gst.rates_xml() if l.gst and i else ""))
            if i == 0:
                parts.append("<BILLALLOCATIONS.LIST>"
                             f"<NAME>{x(self.reference)}</NAME><BILLTYPE>New Ref</BILLTYPE>"
                             f"<AMOUNT>{amt}</AMOUNT></BILLALLOCATIONS.LIST>")
            parts.append("</LEDGERENTRIES.LIST>")
        return parts

    def to_xml(self, ledger_settings: dict[str, dict] | None = None) -> str:
        """Accounting invoice. Charges are not calibrated in this mode (the posting gate refuses them), so no
        appropriation is sent. A debit line's GST details travel on the Line (LineGst)."""
        self.check_balanced()
        return "".join(self.header_xml("Accounting Invoice") + self.ledger_entries_xml() + ["</VOUCHER>"])


# ---------------------------------------------------------------------------- item-invoice mode

class VoucherError(ValueError):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code, self.message = code, msg


@dataclass(frozen=True)
class StockLine:
    """One inventory line of an item invoice. amount_paise is the printed line value after the
    discount column; it must equal qty x rate less the discount, to the paisa (rule 3: we do not
    recompute and overwrite, we refuse a line that does not add up)."""
    item: str
    qty: Decimal
    unit: str
    rate: Decimal
    amount_paise: int
    godown: str
    purchase_ledger: str
    discount_pct: Decimal | None = None
    unit_decimals: int = 3

    def expected_paise(self) -> int:
        gross = money.mul(self.qty, self.rate)
        return gross - money.pct(gross, self.discount_pct) if self.discount_pct else gross

    def check(self) -> None:
        if money.dec(self.qty) <= 0:
            raise VoucherError("BAD_QTY", f"{self.item}: quantity must be positive")
        if self.qty != self.qty.quantize(Decimal(1).scaleb(-self.unit_decimals)):
            raise VoucherError("QTY_DECIMALS", f"{self.item}: {self.qty} has more decimals than the unit "
                                               f"{self.unit} allows ({self.unit_decimals})")
        if self.expected_paise() != self.amount_paise:
            raise VoucherError("ITEM_VALUE_MISMATCH",
                               f"{self.item}: {self.qty} x {self.rate}"
                               + (f" less {self.discount_pct}%" if self.discount_pct else "")
                               + f" = {money.fmt(self.expected_paise())}, but the line value is "
                                 f"{money.fmt(self.amount_paise)}")

    def qty_text(self) -> str:
        return f" {self.qty:.{self.unit_decimals}f} {self.unit}"

    def to_xml(self) -> str:
        self.check()
        amt = money.fmt(-self.amount_paise)  # a purchase line is a debit: ISDEEMEDPOSITIVE=Yes, AMOUNT negative
        q = x(self.qty_text())
        disc = f"<DISCOUNT>{self.discount_pct.normalize():f}</DISCOUNT>" if self.discount_pct else ""
        return ("<ALLINVENTORYENTRIES.LIST>"
                f"<STOCKITEMNAME>{x(self.item)}</STOCKITEMNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>"
                f"<RATE>{self.rate:.2f}/{x(self.unit)}</RATE>{disc}<AMOUNT>{amt}</AMOUNT>"
                f"<ACTUALQTY>{q}</ACTUALQTY><BILLEDQTY>{q}</BILLEDQTY>"
                "<BATCHALLOCATIONS.LIST>"
                f"<GODOWNNAME>{x(self.godown)}</GODOWNNAME><BATCHNAME>Primary Batch</BATCHNAME>"
                f"<AMOUNT>{amt}</AMOUNT><ACTUALQTY>{q}</ACTUALQTY><BILLEDQTY>{q}</BILLEDQTY>"
                "</BATCHALLOCATIONS.LIST>"
                "<ACCOUNTINGALLOCATIONS.LIST>"
                f"<LEDGERNAME>{x(self.purchase_ledger)}</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>"
                f"<AMOUNT>{amt}</AMOUNT></ACCOUNTINGALLOCATIONS.LIST>"
                "</ALLINVENTORYENTRIES.LIST>")


@dataclass
class ItemPurchaseVoucher(PurchaseVoucher):
    """Item invoice: stock lines (qty, rate, discount, godown, purchase ledger) + ledger lines for
    charges (freight), taxes and round-off. `lines` holds the ledger lines only."""
    stock: list[StockLine] = field(default_factory=list)

    def check_balanced(self) -> None:
        money.assert_balanced([l.amount_paise for l in self.all_lines()] + [-s.amount_paise for s in self.stock],
                              what=f"voucher {self.reference}")

    def to_xml(self, ledger_settings: dict[str, dict] | None = None) -> str:
        if not self.stock:
            raise VoucherError("NO_STOCK_LINES", "an item invoice needs at least one stock line")
        self.check_balanced()
        return "".join(self.header_xml("Item Invoice") + [s.to_xml() for s in self.stock]
                       + self.ledger_entries_xml(appropriation(self.lines, ledger_settings or {}))
                       + ["</VOUCHER>"])


def appropriation(lines: list[Line], ledger_settings: dict[str, dict]) -> dict[str, dict]:
    """Charge lines whose ledger master says "Include in assessable value calculation for: GST": copy the
    master's appropriation onto the voucher line, as Tally's voucher screen does.

    Live (CAL-ITEM/002 imported vs CAL-ITEM/004 entered on screen, same figures): the screen voucher's freight
    line carries APPROPRIATEFOR=GST, GSTAPPROPRIATETO=Goods, EXCISEALLOCTYPE=Based on Value, and VATEXPAMOUNT on
    the freight, tax and round-off lines; Tally's tax analysis shows taxable 24,461.00 and GST status Included.
    The import had none of them: taxable 23,961.00, GST status Uncertain. Tally does not copy them from the
    ledger master on import."""
    out = {}
    for l in lines:
        s = ledger_settings.get(l.ledger) or {}
        if (s.get("appropriate_for") or "").replace("\x04", "").strip() not in ("", "Not Applicable"):
            method = s.get("method") or s.get("addl_alloc_type")
            if not (s.get("appropriate_to") and method):
                raise VoucherError("APPROPRIATION_INCOMPLETE",
                                   f"{l.ledger!r} is included in the GST assessable value but its 'Appropriate to' "
                                   "or 'Method of calculation' is blank in Tally")
            out[l.ledger] = {"for": s["appropriate_for"], "to": s["appropriate_to"], "method": method}
    return out


def check_mode(v: PurchaseVoucher, ledger_settings: dict[str, dict], *, bill_has_items: bool) -> None:
    """The gate every import goes through, before anything reaches Tally.

    Tally itself ACCEPTS a ledger-only voucher into a purchase ledger with "Inventory values are
    affected = Yes" (the 3 accounting-invoice calibration vouchers went in that way) and the stock
    simply does not move. So:
      - an item bill must be posted in item-invoice mode;
      - a ledger-only voucher may not debit a ledger that affects inventory;
      - an item line's purchase ledger must affect inventory, and every ledger must exist."""
    names = [l.ledger for l in v.all_lines()] + [s.purchase_ledger for s in getattr(v, "stock", [])]
    missing = sorted({n for n in names if n not in ledger_settings})
    if missing:
        raise VoucherError("LEDGER_MISSING", f"ledger(s) not in Tally: {', '.join(missing)}")
    if isinstance(v, ItemPurchaseVoucher):
        for s in v.stock:
            if not ledger_settings[s.purchase_ledger]["affects_stock"]:
                raise VoucherError("LEDGER_NOT_INVENTORY",
                                   f"{s.purchase_ledger!r} does not affect inventory; an item line needs a "
                                   "purchase ledger with 'Inventory values are affected = Yes'")
        for l in v.lines:
            if ledger_settings[l.ledger]["affects_stock"]:
                raise VoucherError("LEDGER_AFFECTS_STOCK",
                                   f"{l.ledger!r} affects inventory and cannot be a plain ledger line")
        return
    if bill_has_items:
        raise VoucherError("ITEM_BILL_AS_LEDGER_ONLY",
                           "this bill has stock items and the company keeps inventory: post it as an item "
                           "invoice, not ledger-only (the stock would not move)")
    for l in v.lines:
        if ledger_settings[l.ledger]["affects_stock"]:
            raise VoucherError("LEDGER_AFFECTS_STOCK",
                               f"{l.ledger!r} has 'Inventory values are affected = Yes': a ledger-only voucher "
                               "into it would leave the stock unchanged. Post in item-invoice mode, or use a "
                               "purchase ledger that does not affect inventory.")


LEDGER_GST_OPTIONS = ("choose a GST-ready ledger for this line, or update this ledger's GST details in Tally "
                      "(taxability, type of supply, HSN/SAC, rate) after confirming")


def check_ledger_gst(v: PurchaseVoucher, ledger_gst: dict[str, dict], *, blank_hsn_ok: bool = False) -> None:
    """Accounting invoices: the GST-bearing debit line must go into a ledger whose master carries GST details that
    match the bill. Live, 2026-11-26:
      - CAL-ACC/007, ledger WITH GST details + the screen's line fields: Included (the calibrated convention);
      - CAL-ACC/006, ledger with GST applicability off + rate/SAC on the line: outside GST (no flag at all), and
        the voucher screen offers no voucher-level GST for such a ledger (user, CAL-ACC/009);
      - "GST Applicable but no rate/HSN on the ledger" (As per company/group): not tested yet, so refused.
    Never guesses: the user picks another ledger or updates this one (after confirming)."""
    if isinstance(v, ItemPurchaseVoucher):
        return
    for l in v.lines:
        g = ledger_gst.get(l.ledger)
        if g is None:
            raise VoucherError("LEDGER_MISSING", f"ledger not in Tally: {l.ledger}")
        if l.gst is None:
            if g.get("applicable") == "Applicable":
                raise VoucherError("LINE_GST_MISSING", f"{l.ledger!r} is a GST ledger but the line carries no GST "
                                                       "details (Tally would mark the voucher Uncertain)")
            continue
        if l.gst.source != "ledger" or not l.gst.screen_fields:
            raise VoucherError("VOUCHER_LEVEL_GST_UNSUPPORTED",
                               "GST details given only on the voucher line are not supported (CAL-ACC/006: the "
                               "voucher fell outside GST); " + LEDGER_GST_OPTIONS)
        if g.get("applicable") != "Applicable":
            raise VoucherError("LEDGER_GST_NOT_APPLICABLE",
                               f"{l.ledger!r} has GST applicability off: Tally would keep this purchase out of the "
                               "GST returns and its input tax credit would be lost. Please " + LEDGER_GST_OPTIONS)
        if not g.get("has_details"):
            raise VoucherError("LEDGER_GST_DETAILS_MISSING",
                               f"{l.ledger!r} is GST Applicable but has no rate/HSN of its own (taken from the "
                               "company or group); posting into such a ledger is not calibrated yet. Please "
                               + LEDGER_GST_OPTIONS)
        rate = (g.get("rates") or {}).get("IGST", "").strip()
        if not rate or Decimal(rate) != Decimal(l.gst.rate):
            raise VoucherError("LEDGER_GST_RATE_MISMATCH",
                               f"the bill is {Decimal(l.gst.rate).normalize():f}% but {l.ledger!r} carries "
                               f"{rate or 'no'}%: Tally would report the ledger's rate. Please " + LEDGER_GST_OPTIONS)
        if not g.get("hsn"):
            # GST rate on the ledger, HSN/SAC blank (for bills with several HSNs). Not yet proven 'Included':
            # allowed on the calibration test company, or once that test has passed on this Tally.
            if not blank_hsn_ok:
                raise VoucherError("LEDGER_HSN_NOT_CALIBRATED",
                                   f"{l.ledger!r} has no HSN/SAC; posting into such a ledger has not been proven "
                                   "'Included' on this Tally yet (test it on the test company first)")
        elif g.get("hsn") != l.gst.hsn:
            raise VoucherError("LEDGER_HSN_MISMATCH",
                               f"the bill's HSN/SAC is {l.gst.hsn} but {l.ledger!r} carries {g.get('hsn') or 'none'}: "
                               "Tally's HSN summary would show the ledger's code. Please " + LEDGER_GST_OPTIONS)
        if g.get("type_of_supply") != l.gst.type_of_supply:
            raise VoucherError("LEDGER_SUPPLY_MISMATCH",
                               f"the bill is {l.gst.type_of_supply} but {l.ledger!r} is {g.get('type_of_supply') or 'not set'}. "
                               "Please " + LEDGER_GST_OPTIONS)


def import_xml(v: PurchaseVoucher, ledger_settings: dict[str, dict], *, bill_has_items: bool,
               blank_hsn_ok: bool = False,
               ledger_gst: dict[str, dict] | None = None) -> str:
    """Balanced + mode-checked voucher XML. The only way a voucher reaches an import. `tia tally post` always passes
    `ledger_gst` (TallySession.ledger_gst) so accounting-invoice lines are checked against the ledger masters."""
    check_mode(v, ledger_settings, bill_has_items=bill_has_items)
    if ledger_gst is not None:
        check_ledger_gst(v, ledger_gst, blank_hsn_ok=blank_hsn_ok)
    return v.to_xml(ledger_settings)
