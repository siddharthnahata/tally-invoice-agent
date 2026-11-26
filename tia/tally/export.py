"""Typed reads from Tally, plus the import call. All traffic goes through fetch_tally_xml().

Field locations confirmed on a live TallyPrime (see docs/tally-integration.md):
- company GSTIN is NOT on the Company object: it is on a TAXUNIT ("GST registration"),
  as GSTREGNUMBER and as the TAXREGISTRATION attribute; state and registration type
  sit in TAXUNIT > GSTREGISTRATIONDETAILS.LIST (STATE, REGISTRATIONTYPE, FROMDATE).
- current period: ##SVFromDate / ##SVToDate (same as $$SystemPeriodFrom/To).
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .. import money
from .client import (DEFAULT_HOST, DEFAULT_PORT, export_collection, fetch_tally_xml, mask_sensitive,
                     parse, tally_error, xml_escape)


class TallyError(RuntimeError):
    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail or {}


def t(el: ET.Element | None, tag: str) -> str:
    if el is None:
        return ""
    x = el.find(tag)
    return (x.text or "").strip() if x is not None else ""


def name_of(el: ET.Element) -> str:
    return el.get("NAME") or t(el, "NAME")


def _tdl_string(s: str) -> str:
    if '"' in s:
        raise TallyError("BAD_NAME", f"names containing double quotes are not supported: {s!r}")
    return f'"{s}"'


def redact_other_companies(xml_text: str, keep: str) -> str:
    """Drop <COMPANY> blocks of every company except `keep` (for committed fixtures)."""
    def repl(m: re.Match) -> str:
        return m.group(0) if m.group(1) == xml_escape(keep) else "<!-- other company redacted -->"
    return re.sub(r'<COMPANY NAME="([^"]*)"[^>]*>.*?</COMPANY>', repl, xml_text, flags=re.S)


@dataclass
class TallySession:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    timeout: float = 60
    capture_dir: Path | None = None       # save every request/response pair here
    capture_keep_company: str | None = None
    _n: int = 0
    log: list[dict] = field(default_factory=list)

    # ------------------------------------------------------------ plumbing
    def _capture(self, slug: str, request: str, response: str | None) -> None:
        if not self.capture_dir:
            return
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        self._n += 1
        stem = f"{self._n:02d}_{re.sub(r'[^a-z0-9]+', '_', slug.lower()).strip('_')}"
        (self.capture_dir / f"{stem}.request.xml").write_text(request, encoding="utf-8")
        if response is not None:
            resp = mask_sensitive(response)
            if self.capture_keep_company:
                resp = redact_other_companies(resp, self.capture_keep_company)
            (self.capture_dir / f"{stem}.response.xml").write_text(resp, encoding="utf-8")

    def export(self, slug: str, base: str, obj_type: str, **kw) -> list[ET.Element]:
        name, xml = export_collection(base, obj_type, **kw)
        r = fetch_tally_xml(xml, host=self.host, port=self.port, timeout=self.timeout, read_only=True)
        self._capture(slug, xml, r.get("text"))
        if not r["ok"]:
            raise TallyError("TALLY_UNREACHABLE" if r["kind"] != "timeout" else "TALLY_TIMEOUT", r["error"])
        err = tally_error(r["text"])
        if err:
            raise TallyError("TALLY_ERROR", f"{slug}: {err}")
        root = parse(r["text"])
        if root is None:
            raise TallyError("TALLY_BAD_XML", f"{slug}: response is not well-formed XML")
        return [o for coll in root.iter("COLLECTION") for o in coll]

    def import_xml(self, slug: str, xml: str) -> dict:
        """Send an import. Never retried: a timed-out import may still have been applied."""
        r = fetch_tally_xml(xml, host=self.host, port=self.port, timeout=self.timeout, retries=0)
        self.log.append({"kind": "import", "slug": slug})
        self._capture(slug, xml, r.get("text"))
        if not r["ok"]:
            raise TallyError("TALLY_UNREACHABLE" if r["kind"] != "timeout" else "TALLY_TIMEOUT", r["error"])
        return parse_import_response(r["text"])

    # ------------------------------------------------------------ reads
    def companies(self) -> list[dict]:
        objs = self.export("companies", "Companies", "Company",
                           fetch=["NAME", "GUID", "BASICCOMPANYFORMALNAME", "STARTINGFROM", "BOOKSFROM",
                                  "ENDINGAT", "STATENAME", "PINCODE", "ADDRESS.LIST", "ISGSTON"])
        return [{
            "name": name_of(o), "guid": t(o, "GUID"), "formal_name": t(o, "BASICCOMPANYFORMALNAME"),
            "starting_from": t(o, "STARTINGFROM"), "books_from": t(o, "BOOKSFROM"),
            "state": t(o, "STATENAME"), "pincode": t(o, "PINCODE"),
            "address": ", ".join((a.text or "").strip() for a in o.iter("ADDRESS") if (a.text or "").strip()),
            "gst_on": t(o, "ISGSTON") == "Yes",
        } for o in objs]

    def gst_registrations(self, company: str) -> list[dict]:
        objs = self.export("gst_registrations", "GST Registrations", "TaxUnit", company=company,
                           fetch=["NAME", "GUID", "GSTREGNUMBER", "USEDFOR", "GSTREGISTRATIONDETAILS.LIST"])
        out = []
        for o in objs:
            gstin = t(o, "GSTREGNUMBER") or o.get("TAXREGISTRATION", "")
            if not gstin:
                continue  # "Default Tax Unit" carries no registration
            det = o.find("GSTREGISTRATIONDETAILS.LIST")
            out.append({"name": name_of(o), "guid": t(o, "GUID"), "gstin": gstin.upper(),
                        "state": t(det, "STATE"), "registration_type": t(det, "REGISTRATIONTYPE"),
                        "place_of_supply": t(det, "PLACEOFSUPPLY"), "from_date": t(det, "FROMDATE")})
        return out

    def _compute(self, company: str, slug: str, formula: str) -> str:
        objs = self.export(slug, f"Compute {slug}", "Company", company=company, fetch=["NAME", "TIAVAL"],
                           computes={"TIAVAL": formula}, filters={"Target": f"$Name = {_tdl_string(company)}"})
        return t(objs[0], "TIAVAL") if objs else ""

    def current_period(self, company: str) -> tuple[str, str]:
        return (self._compute(company, "period_from", "##SVFromDate"),
                self._compute(company, "period_to", "##SVToDate"))

    def current_company(self, company: str) -> str:
        """What Tally resolves SVCURRENTCOMPANY to for requests addressed to `company`."""
        return self._compute(company, "current_company", "##SVCurrentCompany")

    def voucher_types(self, company: str) -> list[dict]:
        objs = self.export("voucher_types", "Voucher Types", "VoucherType", company=company,
                           fetch=["NAME", "PARENT", "GUID"])
        return [{"name": name_of(o), "parent": t(o, "PARENT")} for o in objs]

    def ledgers(self, company: str) -> dict[str, dict]:
        objs = self.export("ledgers", "Ledgers", "Ledger", company=company,
                           fetch=["NAME", "PARENT", "GUID", "PARTYGSTIN", "GSTDUTYHEAD", "TAXTYPE",
                                  "ISBILLWISEON", "LEDGSTREGDETAILS.LIST", "LEDMAILINGDETAILS.LIST"])
        out = {}
        for o in objs:
            reg = o.find("LEDGSTREGDETAILS.LIST")
            mail = o.find("LEDMAILINGDETAILS.LIST")
            out[name_of(o)] = {
                "parent": t(o, "PARENT"), "guid": t(o, "GUID"),
                "master_partygstin": t(o, "PARTYGSTIN"),
                "gstin": t(reg, "GSTIN").upper(), "registration_type": t(reg, "GSTREGISTRATIONTYPE"),
                "gst_state": t(reg, "STATE"), "place_of_supply": t(reg, "PLACEOFSUPPLY"),
                "mailing_state": t(mail, "STATE"),
                "duty_head": t(o, "GSTDUTYHEAD"), "tax_type": t(o, "TAXTYPE"),
                "billwise": t(o, "ISBILLWISEON"),
            }
        return out

    def ledger_balances(self, company: str) -> dict[str, dict]:
        """Closing balances with the side decided by Tally itself ($$IsDr), independent of sign conventions."""
        objs = self.export("ledger_balances", "Ledger Balances", "Ledger", company=company,
                           fetch=["NAME", "CLOSINGBALANCE", "TIAISDR"],
                           computes={"TIAISDR": "$$IsDr:$ClosingBalance"})
        out = {}
        for o in objs:
            raw = t(o, "CLOSINGBALANCE")
            out[name_of(o)] = {"raw": raw, "paise": abs(money.to_paise(raw)) if raw else 0,
                               "is_dr": t(o, "TIAISDR") == "Yes"}
        return out

    def bills(self, company: str) -> list[dict]:
        """Outstanding bills (payables/receivables ageing). The voucher export does not show
        BILLALLOCATIONS NAME/BILLTYPE; this collection does."""
        objs = self.export("bills", "Outstanding Bills", "Bill", company=company,
                           fetch=["NAME", "PARENT", "BILLDATE", "CLOSINGBALANCE"])
        return [{"name": name_of(o), "party": t(o, "PARENT"), "date": t(o, "BILLDATE"),
                 "closing": t(o, "CLOSINGBALANCE")} for o in objs]

    # ------------------------------------------------------------ inventory (item-invoice mode)
    FEATURE_FIELDS = {"ISINVENTORYON": "inventory_on", "ISINTEGRATED": "integrated_inventory",
                      "ISCOSTCENTRESON": "cost_centres_on", "ISDISCOUNTSON": "discount_column_on",
                      "ISBILLWISEON": "billwise_on", "ISBATCHWISEON": "batches_on"}

    def company_features(self, company: str) -> dict[str, bool | None]:
        """F11 features, confirmed field names (live discovery). None = Tally did not say."""
        objs = self.export("company_features", "Company Features", "Company", company=company,
                           fetch=["NAME", *self.FEATURE_FIELDS], filters={"Target": f"$Name = {_tdl_string(company)}"})
        o = next((x for x in objs if name_of(x) == company), None)
        return {k: ({"Yes": True, "No": False}.get(t(o, tag)) if o is not None else None)
                for tag, k in self.FEATURE_FIELDS.items()}

    def stock_items(self, company: str, to_date: str | None = None) -> dict[str, dict]:
        """Stock items with unit, HSN, GST rates by duty head, and closing quantity/value."""
        objs = self.export("stock_items", "Stock Items", "StockItem", company=company, to_date=to_date,
                           fetch=["NAME", "PARENT", "BASEUNITS", "GSTAPPLICABLE", "GSTTYPEOFSUPPLY",
                                  "GSTDETAILS.LIST", "HSNDETAILS.LIST", "OPENINGBALANCE", "OPENINGVALUE",
                                  "CLOSINGBALANCE", "CLOSINGVALUE"])
        out = {}
        for o in objs:
            rates = {}
            for r in o.iter("RATEDETAILS.LIST"):
                if t(r, "GSTRATEDUTYHEAD"):
                    rates[t(r, "GSTRATEDUTYHEAD")] = t(r, "GSTRATE") or "0"
            hsn = next((t(h, "HSNCODE") for h in o.iter("HSNDETAILS.LIST") if t(h, "HSNCODE")), "")
            out[name_of(o)] = {"parent": t(o, "PARENT"), "unit": t(o, "BASEUNITS"), "hsn": hsn, "gst_rates": rates,
                               "gst_applicable": t(o, "GSTAPPLICABLE").replace("\x04", "").strip(),
                               "opening": t(o, "OPENINGBALANCE"), "opening_value": t(o, "OPENINGVALUE"),
                               "closing": t(o, "CLOSINGBALANCE"), "closing_value": t(o, "CLOSINGVALUE")}
        return out

    def units(self, company: str) -> dict[str, dict]:
        objs = self.export("units", "Units", "Unit", company=company,
                           fetch=["NAME", "ORIGINALNAME", "ISSIMPLEUNIT", "DECIMALPLACES", "REPORTINGUQCDETAILS.LIST"])
        return {name_of(o): {"formal_name": t(o, "ORIGINALNAME"), "decimals": int(t(o, "DECIMALPLACES") or 0),
                             "uqc": next((t(u, "REPORTINGUQCNAME") for u in o.iter("REPORTINGUQCDETAILS.LIST")
                                          if t(u, "REPORTINGUQCNAME")), "")} for o in objs}

    def godowns(self, company: str) -> list[str]:
        return [name_of(o) for o in self.export("godowns", "Godowns", "Godown", company=company,
                                                fetch=["NAME", "PARENT"])]

    def ledger_settings(self, company: str) -> dict[str, dict]:
        """Inventory / GST-appropriation settings per ledger (field names confirmed by live discovery):
        AFFECTSSTOCK = 'Inventory values are affected'; APPROPRIATEFOR = 'Include in assessable value
        calculation for'; GSTAPPROPRIATETO = 'Appropriate to'; EXCISEALLOCTYPE / LEDADDLALLOCTYPE =
        'Method of calculation' (which of the two Tally uses is recorded by calibration)."""
        objs = self.export("ledger_settings", "Ledger Settings", "Ledger", company=company,
                           fetch=["NAME", "PARENT", "AFFECTSSTOCK", "ISCOSTCENTRESON", "GSTAPPLICABLE",
                                  "APPROPRIATEFOR", "GSTAPPROPRIATETO", "EXCISEALLOCTYPE", "LEDADDLALLOCTYPE",
                                  "TAXTYPE", "GSTDUTYHEAD", "ISBILLWISEON"])

        def clean(v: str) -> str:
            return v.replace("\x04", "").strip()
        return {name_of(o): {"parent": t(o, "PARENT"), "affects_stock": t(o, "AFFECTSSTOCK") == "Yes",
                             "cost_centres": t(o, "ISCOSTCENTRESON") == "Yes",
                             "gst_applicable": clean(t(o, "GSTAPPLICABLE")),
                             "appropriate_for": clean(t(o, "APPROPRIATEFOR")),
                             "appropriate_to": clean(t(o, "GSTAPPROPRIATETO")),
                             "method": clean(t(o, "EXCISEALLOCTYPE")),
                             "addl_alloc_type": clean(t(o, "LEDADDLALLOCTYPE")),
                             "tax_type": t(o, "TAXTYPE"), "duty_head": t(o, "GSTDUTYHEAD"),
                             "billwise": t(o, "ISBILLWISEON") == "Yes"} for o in objs}

    def ledger_gst(self, company: str) -> dict[str, dict]:
        """GST details on each ledger master (layout from a ledger the user created on screen): GSTAPPLICABLE,
        GSTTYPEOFSUPPLY, GSTDETAILS.LIST > TAXABILITY, STATEWISEDETAILS.LIST > RATEDETAILS.LIST, HSNDETAILS.LIST >
        HSNCODE. `has_details`: taxability and an IGST rate are set on the ledger itself; `hsn` may be blank (a ledger
        for multi-HSN bills, user's choice 2026-11-26)."""
        objs = self.export("ledger_gst", "Ledger GST", "Ledger", company=company,
                           fetch=["NAME", "PARENT", "AFFECTSSTOCK", "GSTAPPLICABLE", "GSTTYPEOFSUPPLY",
                                  "GSTDetails.*", "GSTDetails.StateWiseDetails.*",
                                  "GSTDetails.StateWiseDetails.RateDetails.*", "HSNDetails.*"])
        out = {}
        for o in objs:
            g = o.find("GSTDETAILS.LIST")
            h = o.find("HSNDETAILS.LIST")
            rates = {t(r, "GSTRATEDUTYHEAD"): t(r, "GSTRATE")
                     for r in (g.iter("RATEDETAILS.LIST") if g is not None else []) if t(r, "GSTRATEDUTYHEAD")}
            d = {"parent": t(o, "PARENT"), "affects_stock": t(o, "AFFECTSSTOCK") == "Yes",
                 "applicable": t(o, "GSTAPPLICABLE").replace("\x04", "").strip(),
                 "type_of_supply": t(o, "GSTTYPEOFSUPPLY"),
                 "taxability": t(g, "TAXABILITY") if g is not None else "",
                 "hsn": t(h, "HSNCODE") if h is not None else "", "rates": rates}
            d["has_details"] = bool(d["taxability"] and (rates.get("IGST") or "").strip())
            out[name_of(o)] = d
        return out

    def receipt_notes(self, company: str, frm: str, to: str, note_types: list[str]) -> dict:
        """Receipt Notes are detected, never linked. Returns the vouchers found and the dates Tally
        actually served (it may ignore SVFROMDATE/SVTODATE and serve its own period)."""
        if not note_types:
            return {"types": [], "count": 0, "vouchers": [], "served": None}
        formula = " OR ".join(f"$VoucherTypeName = {_tdl_string(n)}" for n in note_types)
        objs = self.export("receipt_notes", "Receipt Notes", "Voucher", company=company, from_date=frm, to_date=to,
                           filters={"IsRcptNote": formula},
                           fetch=["DATE", "VOUCHERNUMBER", "VOUCHERTYPENAME", "PARTYLEDGERNAME", "REFERENCE",
                                  "ISOPTIONAL", "ISCANCELLED", "ISDELETED"])
        vs = [{"date": t(o, "DATE"), "number": t(o, "VOUCHERNUMBER"), "type": t(o, "VOUCHERTYPENAME"),
               "party": t(o, "PARTYLEDGERNAME"), "reference": t(o, "REFERENCE")} for o in objs
              if t(o, "ISCANCELLED") != "Yes" and t(o, "ISDELETED") != "Yes"]
        return {"types": note_types, "count": len(vs), "vouchers": vs[:50], "asked": [frm, to],
                "served": self.current_period(company)}

    def purchase_vouchers(self, company: str, frm: str, to: str, slug: str | None = None) -> list[dict]:
        objs = self.export(slug or f"purchase_vouchers_{frm}_{to}", "Purchase Vouchers", "Voucher",
                           company=company, from_date=frm, to_date=to,
                           filters={"IsPurchase": "$$IsPurchase:$VoucherTypeName"},
                           fetch=["DATE", "GUID", "MASTERID", "VOUCHERNUMBER", "VOUCHERTYPENAME", "REFERENCE",
                                  "REFERENCEDATE", "PARTYLEDGERNAME", "PARTYGSTIN", "STATENAME", "PLACEOFSUPPLY",
                                  "CMPGSTIN", "CMPGSTSTATE", "CMPGSTREGISTRATIONTYPE", "GSTREGISTRATION",
                                  "NARRATION", "ISOPTIONAL", "ISCANCELLED", "ISDELETED", "ISINVOICE",
                                  "PERSISTEDVIEW", "VCHENTRYMODE", *GST_STATUS_FIELDS,
                                  "ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST",
                                  "ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST"])
        return [voucher_dict(o) for o in objs]

    def item_vouchers(self, company: str, frm: str, to: str, slug: str) -> list[dict]:
        """Purchase vouchers with every sub-list field. `Method.*` is needed for the godown and the item's
        GST rate details: a plain list FETCH leaves GODOWNNAME and RATEDETAILS out (live, CAL-ITEM/001).
        Item invoices: ALLLEDGERENTRIES also holds the purchase-ledger line (with its INVENTORYALLOCATIONS);
        LEDGERENTRIES does not. voucher_dict reads ALLLEDGERENTRIES, so `entries` alone sums to zero."""
        objs = self.export(slug, "Item Vouchers", "Voucher", company=company, from_date=frm, to_date=to,
                           filters={"IsPurchase": "$$IsPurchase:$VoucherTypeName"},
                           fetch=["DATE", "VOUCHERTYPENAME", "VOUCHERNUMBER", "REFERENCE", "PARTYLEDGERNAME",
                                  "PARTYGSTIN", "ISOPTIONAL", "ISCANCELLED", "ISDELETED", "ISINVOICE",
                                  "PERSISTEDVIEW", "VCHENTRYMODE", *GST_STATUS_FIELDS,
                                  "AllLedgerEntries.*", "LedgerEntries.*",
                                  "AllInventoryEntries.*", "AllInventoryEntries.BatchAllocations.*",
                                  "AllInventoryEntries.AccountingAllocations.*", "AllInventoryEntries.RateDetails.*",
                                  "AllLedgerEntries.RateDetails.*",
                                  "AllLedgerEntries.CategoryAllocations.*",
                                  "AllLedgerEntries.CategoryAllocations.CostCentreAllocations.*",
                                  "AllInventoryEntries.AccountingAllocations.CategoryAllocations.*",
                                  "AllInventoryEntries.AccountingAllocations.CategoryAllocations."
                                  "CostCentreAllocations.*"])
        out = []
        for o in objs:
            d = voucher_dict(o)
            for inv, e in zip(d["inventory"], inventory_elements(o)):
                inv["gst_rates"] = {t(r, "GSTRATEDUTYHEAD"): t(r, "GSTRATE") or "0"
                                    for r in e.findall("RATEDETAILS.LIST") if t(r, "GSTRATEDUTYHEAD")}
            d["cost_centres"] = [
                {"category": t(c, "CATEGORY"), "centres": [(t(cc, "NAME"), t(cc, "AMOUNT"))
                                                            for cc in c.findall("COSTCENTREALLOCATIONS.LIST")]}
                for c in o.iter("CATEGORYALLOCATIONS.LIST") if len(c)]
            out.append(d)
        return out

    def godown_stock(self, company: str, to_date: str) -> dict[str, dict]:
        objs = self.export("godown_stock", "Godown Stock", "Godown", company=company, to_date=to_date,
                           fetch=["NAME", "PARENT", "CLOSINGBALANCE", "CLOSINGVALUE"])
        return {name_of(o): {"closing": t(o, "CLOSINGBALANCE"), "closing_value": t(o, "CLOSINGVALUE")} for o in objs}

GST_STATUS_FIELDS = ("VCHGSTSTATUSISINCLUDED", "VCHGSTSTATUSISUNCERTAIN", "VCHGSTSTATUSISEXCLUDED",
                     "VCHGSTSTATUSISAPPLICABLE")


def inventory_elements(o) -> list:
    """The voucher's stock lines: ALLINVENTORYENTRIES (or INVENTORYENTRIES), one list, never both. Live TallyPrime
    exports an EMPTY <ALLINVENTORYENTRIES.LIST> on an accounting invoice (E2E, 2026-11-26): no stock item and no
    amount is not a stock line."""
    els = o.findall("ALLINVENTORYENTRIES.LIST") or o.findall("INVENTORYENTRIES.LIST")
    return [e for e in els if (e.findtext("STOCKITEMNAME") or "").strip() or (e.findtext("AMOUNT") or "").strip()]


def voucher_dict(o: ET.Element) -> dict:
    entries = []
    # Prefer ALLLEDGERENTRIES; never add both lists (they can describe the same lines).
    for e in o.findall("ALLLEDGERENTRIES.LIST") or o.findall("LEDGERENTRIES.LIST"):
        amt = t(e, "AMOUNT")
        entries.append({"ledger": t(e, "LEDGERNAME"), "isdeemedpositive": t(e, "ISDEEMEDPOSITIVE"),
                        "amount": amt, "paise": money.to_paise(amt) if amt else 0,
                        "is_party": t(e, "ISPARTYLEDGER"),
                        # GST appropriation copied onto the voucher line (screen-entered vouchers carry it;
                        # without it Tally leaves the charge out of the GST base: CAL-ITEM/002 vs 004)
                        "appropriate_for": t(e, "APPROPRIATEFOR").replace("\x04", "").strip(),
                        "appropriate_to": t(e, "GSTAPPROPRIATETO"), "method": t(e, "EXCISEALLOCTYPE"),
                        "vat_exp_amount": t(e, "VATEXPAMOUNT"),
                        # GST details on an accounting-invoice line (CAL-ACC/004: from the ledger master)
                        "gst": {"taxability": t(e, "GSTOVRDNTAXABILITY"), "type_of_supply": t(e, "GSTOVRDNTYPEOFSUPPLY"),
                                "hsn": t(e, "GSTHSNNAME"), "source": t(e, "GSTSOURCETYPE"),
                                "rate_infer": t(e, "GSTRATEINFERAPPLICABILITY"),
                                "rates": {t(r, "GSTRATEDUTYHEAD"): t(r, "GSTRATE")
                                          for r in e.findall("RATEDETAILS.LIST") if t(r, "GSTRATE")}},
                        "bills": [{"name": t(b, "NAME"), "type": t(b, "BILLTYPE"), "amount": t(b, "AMOUNT")}
                                  for b in e.findall("BILLALLOCATIONS.LIST")]})
    inventory = []
    for e in inventory_elements(o):
        amt = t(e, "AMOUNT")
        inventory.append({
            "item": t(e, "STOCKITEMNAME"), "isdeemedpositive": t(e, "ISDEEMEDPOSITIVE"),
            "rate": t(e, "RATE"), "discount": t(e, "DISCOUNT"), "actual_qty": t(e, "ACTUALQTY"),
            "billed_qty": t(e, "BILLEDQTY"), "amount": amt, "paise": money.to_paise(amt) if amt else 0,
            "batches": [{"godown": t(b, "GODOWNNAME"), "batch": t(b, "BATCHNAME"), "actual_qty": t(b, "ACTUALQTY"),
                         "billed_qty": t(b, "BILLEDQTY"), "amount": t(b, "AMOUNT")}
                        for b in e.findall("BATCHALLOCATIONS.LIST")],
            "accounts": [{"ledger": t(a, "LEDGERNAME"), "isdeemedpositive": t(a, "ISDEEMEDPOSITIVE"),
                          "amount": t(a, "AMOUNT")} for a in e.findall("ACCOUNTINGALLOCATIONS.LIST")]})
    reg = o.find("GSTREGISTRATION")
    return {
        "date": t(o, "DATE"), "guid": t(o, "GUID"), "masterid": t(o, "MASTERID"),
        "number": t(o, "VOUCHERNUMBER"), "type": t(o, "VOUCHERTYPENAME"),
        "reference": t(o, "REFERENCE"), "reference_date": t(o, "REFERENCEDATE"),
        "party": t(o, "PARTYLEDGERNAME"), "party_gstin": t(o, "PARTYGSTIN").upper(),
        "state": t(o, "STATENAME"), "place_of_supply": t(o, "PLACEOFSUPPLY"),
        "cmp_gstin": t(o, "CMPGSTIN"),
        "gst_registration": (reg.text or "").strip() if reg is not None else "",
        "narration": t(o, "NARRATION"),
        "optional": t(o, "ISOPTIONAL") == "Yes", "cancelled": t(o, "ISCANCELLED") == "Yes",
        "deleted": t(o, "ISDELETED") == "Yes",
        "entries": entries, "inventory": inventory, "mode": t(o, "VCHENTRYMODE"),
        # Tally's own GST return status: an imported voucher whose charge missed the GST base came back
        # INCLUDED=No, UNCERTAIN=Yes; the screen-entered one INCLUDED=Yes, UNCERTAIN=No.
        "gst_status": {"included": t(o, "VCHGSTSTATUSISINCLUDED"), "uncertain": t(o, "VCHGSTSTATUSISUNCERTAIN"),
                       "excluded": t(o, "VCHGSTSTATUSISEXCLUDED"), "applicable": t(o, "VCHGSTSTATUSISAPPLICABLE")},
    }


_COUNTS = ("CREATED", "ALTERED", "DELETED", "LASTVCHID", "LASTMID", "COMBINED", "IGNORED", "ERRORS",
           "CANCELLED", "EXCEPTIONS")


def parse_import_response(text: str) -> dict:
    """Import response: <RESPONSE><CREATED>n</CREATED>...<ERRORS>n</ERRORS></RESPONSE> (+ LINEERRORs)."""
    out: dict = {"raw": text.strip()[:4000]}
    for k in _COUNTS:
        m = re.search(rf"<{k}>\s*(-?\d+)\s*</{k}>", text)
        out[k.lower()] = int(m.group(1)) if m else None
    out["line_errors"] = [html.unescape(x.strip()) for x in re.findall(r"<LINEERROR>(.*?)</LINEERROR>", text, re.S)]
    # Verified live: a rejected voucher came back with LINEERROR and CREATED=0 but ERRORS=0.
    # So success needs CREATED/ALTERED > 0 AND no LINEERROR; the ERRORS counter alone proves nothing.
    out["ok"] = bool(out["created"] or out["altered"]) and not out["errors"] and not out["line_errors"] \
        and not out["exceptions"]
    return out
