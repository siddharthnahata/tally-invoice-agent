"""Ledger-master XML. Only ever sent after the user has approved the specific masters (rule 6).

Uses the TallyPrime 3.0+ layout: party GST details in LEDGSTREGDETAILS.LIST and state in
LEDMAILINGDETAILS.LIST (the ledger-level PARTYGSTIN is blank on export; see the notes).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .client import xml_escape as x

DUTY_HEADS = {"CGST", "SGST/UTGST", "IGST", "Cess"}
# integrated (IGST) rates a ledger may carry; CGST and SGST/UTGST are half each
GST_RATES = {Decimal(r) for r in ("0", "0.1", "0.25", "1", "1.5", "3", "5", "6", "7.5", "12", "18", "28", "40")}
TAXABILITY = ("Taxable", "Exempt", "Nil Rated")
# Groups whose ledgers are bought into: tia never creates one of these without GST details (user, 2026-11-26:
# "Purchase @5% Local", created plain by the calibration, made its accounting-invoice vouchers GST 'Uncertain').
PURCHASE_GROUPS = {"Purchase Accounts", "Direct Expenses", "Indirect Expenses", "Fixed Assets"}


class MasterError(ValueError):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code, self.msg = code, msg


@dataclass(frozen=True)
class GstDetails:
    """GST details of a purchase/expense ledger, as Tally's ledger screen sets them (layout copied from a ledger
    the user created by hand: GSTDETAILS.LIST > STATEWISEDETAILS.LIST 'Any' > RATEDETAILS.LIST, HSNDETAILS.LIST)."""
    type_of_supply: str        # Goods | Services
    hsn: str                   # HSN (goods) or SAC (services)
    rate: Decimal              # integrated rate; CGST = SGST/UTGST = rate / 2
    applicable_from: str       # YYYYMMDD
    taxability: str = "Taxable"

    def check(self) -> None:
        if self.type_of_supply not in ("Goods", "Services"):
            raise MasterError("BAD_GST_DETAILS", f"type of supply {self.type_of_supply!r}: Goods or Services")
        if self.taxability not in TAXABILITY:
            raise MasterError("BAD_GST_DETAILS", f"taxability {self.taxability!r}: one of {', '.join(TAXABILITY)}")
        if Decimal(self.rate) not in GST_RATES:
            raise MasterError("BAD_GST_DETAILS", f"GST rate {self.rate}% is not a GST rate")
        if self.taxability != "Taxable" and Decimal(self.rate) != 0:
            raise MasterError("BAD_GST_DETAILS", f"{self.taxability} supplies carry rate 0, not {self.rate}%")
        h = self.hsn or ""
        if h and not (h.isdigit() and len(h) in (4, 6, 8)):   # blank: a ledger for bills with several HSNs
            raise MasterError("BAD_GST_DETAILS", f"HSN/SAC {h!r}: 4, 6 or 8 digits")
        if self.type_of_supply == "Services" and not h.startswith("99"):
            raise MasterError("BAD_GST_DETAILS", f"SAC {h!r}: service codes start with 99")
        if self.type_of_supply == "Goods" and h.startswith("99"):
            raise MasterError("BAD_GST_DETAILS", f"HSN {h!r} is a service code (99…) but the supply is Goods")

    def rates(self) -> dict[str, Decimal]:
        r = Decimal(self.rate)
        return {"CGST": r / 2, "SGST/UTGST": r / 2, "IGST": r}

    def rate_xml(self) -> str:
        return "".join("<RATEDETAILS.LIST>"
                       f"<GSTRATEDUTYHEAD>{x(h)}</GSTRATEDUTYHEAD><GSTRATEVALUATIONTYPE>Based on Value"
                       f"</GSTRATEVALUATIONTYPE><GSTRATE>{_num(v)}</GSTRATE></RATEDETAILS.LIST>"
                       for h, v in self.rates().items())


def _num(v: Decimal) -> str:
    s = f"{Decimal(v).normalize():f}"
    return s


def import_envelope(company: str, report: str, body: str) -> str:
    """Classic 'Import Data' envelope. report = 'All Masters' or 'Vouchers'."""
    return ("<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA>"
            f"<REQUESTDESC><REPORTNAME>{x(report)}</REPORTNAME><STATICVARIABLES>"
            f"<SVCURRENTCOMPANY>{x(company)}</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC>"
            f'<REQUESTDATA><TALLYMESSAGE xmlns:UDF="TallyUDF">{body}</TALLYMESSAGE></REQUESTDATA>'
            "</IMPORTDATA></BODY></ENVELOPE>")


def _head(name: str, parent: str) -> str:
    return (f'<LEDGER NAME="{x(name)}" ACTION="Create"><NAME.LIST><NAME>{x(name)}</NAME></NAME.LIST>'
            f"<PARENT>{x(parent)}</PARENT>")


def party_ledger(name: str, gstin: str, state: str, *, applicable_from: str,
                 registration_type: str = "Regular", parent: str = "Sundry Creditors",
                 country: str = "India") -> str:
    return (_head(name, parent) + "<ISBILLWISEON>Yes</ISBILLWISEON>"
            "<LEDGSTREGDETAILS.LIST>"
            f"<APPLICABLEFROM>{applicable_from}</APPLICABLEFROM>"
            f"<GSTREGISTRATIONTYPE>{x(registration_type)}</GSTREGISTRATIONTYPE>"
            f"<PLACEOFSUPPLY>{x(state)}</PLACEOFSUPPLY><GSTIN>{x(gstin)}</GSTIN>"
            "</LEDGSTREGDETAILS.LIST>"
            "<LEDMAILINGDETAILS.LIST>"
            f"<APPLICABLEFROM>{applicable_from}</APPLICABLEFROM><MAILINGNAME>{x(name)}</MAILINGNAME>"
            f"<STATE>{x(state)}</STATE><COUNTRY>{x(country)}</COUNTRY>"
            "</LEDMAILINGDETAILS.LIST></LEDGER>")


def tax_ledger(name: str, duty_head: str, parent: str = "Duties & Taxes") -> str:
    if duty_head not in DUTY_HEADS:
        raise ValueError(f"unknown GST duty head {duty_head!r}; expected one of {sorted(DUTY_HEADS)}")
    return (_head(name, parent) + "<ISBILLWISEON>No</ISBILLWISEON><TAXTYPE>GST</TAXTYPE>"
            f"<GSTDUTYHEAD>{x(duty_head)}</GSTDUTYHEAD></LEDGER>")


def plain_ledger(name: str, parent: str, *, no_gst: bool = False) -> str:
    """A ledger with no GST details (round-off, or a deliberate no-GST test ledger). Refused for purchase/expense
    groups unless the caller says so explicitly: a purchase ledger without GST details makes Tally mark the
    vouchers 'Uncertain' for GST returns. Use gst_ledger for those."""
    if parent in PURCHASE_GROUPS and not no_gst:
        raise MasterError("LEDGER_NEEDS_GST_DETAILS",
                          f"{name!r} under {parent}: a purchase/expense ledger is created with GST details "
                          "(gst_ledger), never plain")
    return _head(name, parent) + "<ISBILLWISEON>No</ISBILLWISEON></LEDGER>"


def gst_ledger(name: str, parent: str, gst: GstDetails, *, affects_stock: bool) -> str:
    """Purchase/expense ledger WITH GST details: applicability, type of supply, taxability, HSN/SAC and rates.
    Show `describe_gst_ledger` to the user and get a yes before sending (rule 6)."""
    gst.check()
    return (_head(name, parent) + "<ISBILLWISEON>No</ISBILLWISEON>"
            f"<AFFECTSSTOCK>{'Yes' if affects_stock else 'No'}</AFFECTSSTOCK>"
            "<GSTAPPLICABLE>&#4; Applicable</GSTAPPLICABLE>"
            f"<GSTTYPEOFSUPPLY>{x(gst.type_of_supply)}</GSTTYPEOFSUPPLY>"
            "<GSTDETAILS.LIST>"
            f"<APPLICABLEFROM>{gst.applicable_from}</APPLICABLEFROM><TAXABILITY>{x(gst.taxability)}</TAXABILITY>"
            "<SRCOFGSTDETAILS>Specify Details Here</SRCOFGSTDETAILS>"
            "<STATEWISEDETAILS.LIST><STATENAME>&#4; Any</STATENAME>" + gst.rate_xml() + "</STATEWISEDETAILS.LIST>"
            "</GSTDETAILS.LIST>"
            "<HSNDETAILS.LIST>"   # HSN/SAC may be blank: a ledger for bills with several HSNs
            f"<APPLICABLEFROM>{gst.applicable_from}</APPLICABLEFROM><HSNCODE>{x(gst.hsn)}</HSNCODE>"
            "<SRCOFHSNDETAILS>Specify Details Here</SRCOFHSNDETAILS>"
            "</HSNDETAILS.LIST></LEDGER>")


def describe_gst_ledger(name: str, parent: str, gst: GstDetails, *, affects_stock: bool) -> list[tuple[str, str]]:
    """(Tally screen field, value) rows to show the user before creating the ledger."""
    gst.check()
    r = gst.rates()
    return [("Name", name), ("Under", parent), ("Inventory values are affected", "Yes" if affects_stock else "No"),
            ("GST applicability", "Applicable"), ("Type of supply", gst.type_of_supply),
            ("HSN/SAC", gst.hsn or "(blank)"), ("Taxability", gst.taxability),
            ("Rate", f"IGST {_num(r['IGST'])}% (CGST {_num(r['CGST'])}% + SGST/UTGST {_num(r['SGST/UTGST'])}%)"),
            ("Applicable from", gst.applicable_from)]


def additional_expense_ledger(name: str, parent: str = "Direct Expenses", *, appropriate_to: str = "Goods",
                              method: str = "Based on Value") -> str:
    """Freight / cartage / packing charged on the supplier's bill (TallyPrime help, "Set Up for
    Assessable Value Calculation"): Include in assessable value calculation for = GST, Appropriate
    to = Goods, Method of calculation = Based on Value. GST applicability is Not Applicable (Tally
    sets it so and it cannot be changed): the tax is computed on the goods after apportionment, so
    the expense is never taxed on its own. No HSN/SAC or rate on the ledger. No cost centres.
    `tia tally calibrate-item` re-exports the ledger and checks each setting landed."""
    if appropriate_to not in ("Goods", "Services", "Goods and Services"):
        raise ValueError(f"appropriate_to {appropriate_to!r}")
    if method not in ("Based on Value", "Based on Quantity"):
        raise ValueError(f"method {method!r}")
    return (_head(name, parent) + "<ISBILLWISEON>No</ISBILLWISEON><ISCOSTCENTRESON>No</ISCOSTCENTRESON>"
            "<AFFECTSSTOCK>No</AFFECTSSTOCK>"
            "<GSTAPPLICABLE>&#4; Not Applicable</GSTAPPLICABLE>"
            "<APPROPRIATEFOR>GST</APPROPRIATEFOR>"
            f"<GSTAPPROPRIATETO>{x(appropriate_to)}</GSTAPPROPRIATETO>"
            f"<EXCISEALLOCTYPE>{x(method)}</EXCISEALLOCTYPE></LEDGER>")


# ------------------------------------------------------------------ inventory masters (TEST company only)
# tia never creates stock items, units or godowns in a real company. These three are used only by
# `tia tally calibrate-masters`, on the calibration test company, after the user approved the list. Layout copied
# from the live export of a unit and a stock item the user created on screen (REPORTINGUQCDETAILS.LIST,
# GSTDETAILS.LIST / HSNDETAILS.LIST as on a ledger); the step re-exports each one and checks it landed.

def unit_master(name: str, formal_name: str, decimals: int, uqc: str, *, applicable_from: str) -> str:
    if not 0 <= int(decimals) <= 4:
        raise MasterError("BAD_UNIT", f"decimal places {decimals}: 0-4")
    return (f'<UNIT NAME="{x(name)}" ACTION="Create"><NAME>{x(name)}</NAME>'
            f"<ORIGINALNAME>{x(formal_name)}</ORIGINALNAME><ISSIMPLEUNIT>Yes</ISSIMPLEUNIT>"
            f"<DECIMALPLACES>{int(decimals)}</DECIMALPLACES>"
            f"<REPORTINGUQCDETAILS.LIST><APPLICABLEFROM>{applicable_from}</APPLICABLEFROM>"
            f"<REPORTINGUQCNAME>{x(uqc)}</REPORTINGUQCNAME></REPORTINGUQCDETAILS.LIST></UNIT>")


def godown_master(name: str) -> str:
    return (f'<GODOWN NAME="{x(name)}" ACTION="Create"><NAME.LIST><NAME>{x(name)}</NAME></NAME.LIST>'
            "<PARENT/></GODOWN>")


def stock_item_master(name: str, unit: str, gst: GstDetails) -> str:
    gst.check()
    if gst.type_of_supply != "Goods" or not gst.hsn:
        raise MasterError("BAD_GST_DETAILS", "a stock item needs type of supply Goods and an HSN code")
    return (f'<STOCKITEM NAME="{x(name)}" ACTION="Create"><NAME.LIST><NAME>{x(name)}</NAME></NAME.LIST>'
            f"<PARENT/><BASEUNITS>{x(unit)}</BASEUNITS>"
            "<GSTAPPLICABLE>&#4; Applicable</GSTAPPLICABLE><GSTTYPEOFSUPPLY>Goods</GSTTYPEOFSUPPLY>"
            "<GSTDETAILS.LIST>"
            f"<APPLICABLEFROM>{gst.applicable_from}</APPLICABLEFROM><TAXABILITY>{x(gst.taxability)}</TAXABILITY>"
            "<SRCOFGSTDETAILS>Specify Details Here</SRCOFGSTDETAILS>"
            "<STATEWISEDETAILS.LIST><STATENAME>&#4; Any</STATENAME>" + gst.rate_xml() + "</STATEWISEDETAILS.LIST>"
            "</GSTDETAILS.LIST>"
            f"<HSNDETAILS.LIST><APPLICABLEFROM>{gst.applicable_from}</APPLICABLEFROM><HSNCODE>{x(gst.hsn)}</HSNCODE>"
            "<SRCOFHSNDETAILS>Specify Details Here</SRCOFHSNDETAILS></HSNDETAILS.LIST></STOCKITEM>")
