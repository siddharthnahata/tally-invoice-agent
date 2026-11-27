"""A stateful fake TallyPrime HTTP server for tests.

Response shapes follow what a live TallyPrime returned (see docs/tally-integration.md):
company GSTIN on TAXUNIT (GSTREGNUMBER + TAXREGISTRATION attribute), state/registration
type in GSTREGISTRATIONDETAILS.LIST, ledger GSTIN in LEDGSTREGDETAILS.LIST, master
PARTYGSTIN blank, '&#4;' control references in values, the period trap.

Imports are applied to in-memory state, so the calibration flow can be dry-run offline.
The sign convention it applies (debit = negative AMOUNT) is the HYPOTHESIS under test;
only the live calibration proves it.
"""
from __future__ import annotations

import re
import threading
import xml.etree.ElementTree as ET
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

from tia.tally.client import sanitize

ENV = ('<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER>'
       '<BODY><DESC></DESC><DATA><COLLECTION>{}</COLLECTION></DATA></BODY></ENVELOPE>')
ERR = ('<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER>'
       '<BODY><DATA><LINEERROR>{}</LINEERROR></DATA></BODY></ENVELOPE>')


def e(s) -> str:
    return escape(str(s), {'"': "&quot;"})


class FakeTally:
    def __init__(self, companies=None, period=("20260401", "20270331"), period_trap=False):
        self.companies = companies or [
            {"name": "Demo Minerals", "guid": "5a3e0c1d-0000-4000-8000-00000000d3e0",
             "gstin": "08WKTPB2389Q1ZN", "state": "Rajasthan", "books_from": "20260401"}]
        self.period = period
        self.period_trap = period_trap
        # references Tally would mark 'Uncertain' for GST returns (real Tally: e.g. a charge missing from the base)
        self.gst_uncertain: set[str] = set()
        self.release: str | None = None        # what $$SysInfo:Version answers (None: unknown function)
        self.ledgers: dict[str, dict] = {
            "Cash": {"parent": "Cash-in-Hand"},
            "Profit & Loss A/c": {"parent": "Primary"},
        }
        self.vouchers: list[dict] = []
        # inventory (item-invoice mode): name -> {unit, hsn, opening (qty Decimal), opening_value}
        self.stock_items: dict[str, dict] = {}
        self.units: dict[str, int] = {"MT": 3, "Nos": 0}
        self.unit_uqc: dict[str, str] = {"MT": "MTS-METRIC TON", "Nos": "NOS-NUMBERS"}
        self.requests: list[str] = []
        self.imports: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self._send("<RESPONSE>TallyPrime Server is Running</RESPONSE>")

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
                fake.requests.append(body)
                self._send(fake.respond(body))

            def _send(self, text: str):
                data = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]

    # ---------------------------------------------------------------- routing
    def respond(self, body: str) -> str:
        if "<TALLYREQUEST>Import Data</TALLYREQUEST>" in body:
            self.imports.append(body)
            return self.do_import(body)
        if "<TALLYREQUEST>Export</TALLYREQUEST>" not in body:
            return ERR.format("Unknown Request")
        root = ET.fromstring(sanitize(body))
        coll = root.find(".//COLLECTION")
        obj_type = coll.findtext("TYPE")
        company = root.findtext(".//SVCURRENTCOMPANY") or (self.companies[0]["name"] if self.companies else "")
        comp = next((c for c in self.companies if c["name"] == company), None)
        compute = coll.findtext("COMPUTE")
        if obj_type == "Company":
            return self.export_companies(compute, company, body)
        if comp is None:
            return ERR.format(f"Could not set 'SVCurrentCompany' to '{company}'")
        if obj_type == "TaxUnit":
            return ENV.format(
                '<TAXUNIT NAME="Default Tax Unit" RESERVEDNAME="" TAXTYPE=""><GSTREGNUMBER/>'
                '<PARENT>&#4; Primary</PARENT></TAXUNIT>'
                f'<TAXUNIT NAME="{e(comp["state"])} Registration" TAXTYPE="GST" TAXREGISTRATION="{comp["gstin"]}">'
                f'<GUID>{comp["guid"]}-000000cd</GUID><GSTREGNUMBER>{comp["gstin"]}</GSTREGNUMBER>'
                f'<GSTREGISTRATIONDETAILS.LIST><FROMDATE>{comp["books_from"]}</FROMDATE>'
                f'<STATE>{e(comp["state"])}</STATE><PLACEOFSUPPLY>{e(comp["state"])}</PLACEOFSUPPLY>'
                '<REGISTRATIONTYPE>Regular</REGISTRATIONTYPE></GSTREGISTRATIONDETAILS.LIST></TAXUNIT>')
        if obj_type == "VoucherType":
            return ENV.format('<VOUCHERTYPE NAME="Purchase" RESERVEDNAME="Purchase"><PARENT>Purchase</PARENT>'
                              '</VOUCHERTYPE><VOUCHERTYPE NAME="Sales"><PARENT>Sales</PARENT></VOUCHERTYPE>')
        if obj_type == "StockItem":
            return ENV.format("".join(self.stock_xml(n, s) for n, s in self.stock_items.items()))
        if obj_type == "Unit":
            return ENV.format("".join(f'<UNIT NAME="{e(n)}"><NAME>{e(n)}</NAME><ORIGINALNAME>{e(n)}</ORIGINALNAME>'
                                      f'<ISSIMPLEUNIT>Yes</ISSIMPLEUNIT><DECIMALPLACES> {d}</DECIMALPLACES>'
                                      f'<REPORTINGUQCDETAILS.LIST><REPORTINGUQCNAME>{e(self.unit_uqc.get(n, ""))}'
                                      '</REPORTINGUQCNAME></REPORTINGUQCDETAILS.LIST></UNIT>'
                                      for n, d in self.units.items()))
        if obj_type == "Godown":
            return ENV.format("".join(f'<GODOWN NAME="{e(g)}"><PARENT/></GODOWN>'
                                      for g in comp.get("godowns", ["Main Location"])))
        if obj_type == "Ledger":
            return ENV.format("".join(self.ledger_xml(n, l, "TIAISDR" in body) for n, l in self.ledgers.items()))
        if obj_type == "Bill":
            return ENV.format("".join(
                f'<BILL NAME="{e(v["reference"])}"><NAME>{e(v["reference"])}</NAME><PARENT>{e(v["party"])}</PARENT>'
                f'<BILLDATE>{v["date"]}</BILLDATE><CLOSINGBALANCE>{v["lines"][0]["amount"]}</CLOSINGBALANCE></BILL>'
                for v in self.vouchers))
        if obj_type == "Voucher":
            frm = root.findtext(".//SVFROMDATE")
            to = root.findtext(".//SVTODATE")
            if self.period_trap or not (self.period[0] <= frm <= self.period[1]):
                frm, to = self.period  # Tally serves its own current period
            return ENV.format("".join(self.voucher_xml(v) for v in self.vouchers if frm <= v["date"] <= to))
        return ERR.format(f"Unknown Type: {obj_type}")

    def export_companies(self, compute, company, body):
        if compute:
            key, formula = [x.strip() for x in compute.split(":", 1)]
            values = {"##SVFromDate": self.period[0], "##SVToDate": self.period[1],
                      "##SVCurrentCompany": company,
                      **({"$$SysInfo:Version": self.release} if self.release else {})}
            if formula not in values:
                return ERR.format(f"Unknown function: {formula}")
            target = re.search(r'\$Name = "([^"]*)"', body)
            comps = [c for c in self.companies if not target or c["name"] == target.group(1).replace("&amp;", "&")]
            return ENV.format("".join(f'<COMPANY NAME="{e(c["name"])}"><NAME>{e(c["name"])}</NAME>'
                                      f'<{key}>{values[formula]}</{key}></COMPANY>' for c in comps))
        return ENV.format("".join(
            f'<COMPANY NAME="{e(c["name"])}" RESERVEDNAME=""><STARTINGFROM TYPE="Date">{c["books_from"]}</STARTINGFROM>'
            f'<BOOKSFROM TYPE="Date">{c["books_from"]}</BOOKSFROM><NAME>{e(c["name"])}</NAME>'
            f'<BASICCOMPANYFORMALNAME>{e(c["name"])}</BASICCOMPANYFORMALNAME><GUID>{c["guid"]}</GUID>'
            f'<STATENAME>{e(c["state"])}</STATENAME><ISGSTON>Yes</ISGSTON>'
            + "".join(f"<{k}>{v}</{k}>" for k, v in c.get("features", {}).items())
            + '</COMPANY>' for c in self.companies))

    # ---------------------------------------------------------------- masters/vouchers
    def balance(self, name: str) -> Decimal:
        return sum((Decimal(l["amount"]) for v in self.vouchers if not v.get("optional")
                    for l in v["lines"] + [{"ledger": i["ledger"], "amount": i["amount"]}
                                           for i in v.get("inventory", [])]
                    if l["ledger"] == name), Decimal("0"))

    def stock_xml(self, name: str, s: dict) -> str:
        moves = [i for v in self.vouchers for i in v.get("inventory", []) if i["item"] == name]
        qty = s.get("opening", Decimal(0)) + sum((i["qty"] for i in moves), Decimal(0))
        val = s.get("opening_value", Decimal(0)) + sum((-Decimal(i["amount"]) for i in moves), Decimal(0))
        unit = s["unit"]
        closing = "" if qty == 0 else f" {qty:.3f} {unit}"
        cval = "" if val == 0 else f"{-val:.2f}"
        return (f'<STOCKITEM NAME="{e(name)}"><PARENT/><BASEUNITS>{e(unit)}</BASEUNITS>'
                '<GSTAPPLICABLE>&#4; Applicable</GSTAPPLICABLE>'
                f'<HSNDETAILS.LIST><HSNCODE>{s.get("hsn", "")}</HSNCODE></HSNDETAILS.LIST>'
                + ("<GSTDETAILS.LIST><STATEWISEDETAILS.LIST>" + "".join(
                    f"<RATEDETAILS.LIST><GSTRATEDUTYHEAD>{e(h)}</GSTRATEDUTYHEAD><GSTRATE>{r}</GSTRATE>"
                    "</RATEDETAILS.LIST>" for h, r in s["rates"].items()) + "</STATEWISEDETAILS.LIST></GSTDETAILS.LIST>"
                   if s.get("rates") else "") +
                f'<CLOSINGBALANCE>{closing}</CLOSINGBALANCE><CLOSINGVALUE>{cval}</CLOSINGVALUE></STOCKITEM>')

    def ledger_xml(self, name: str, l: dict, with_balance: bool) -> str:
        parts = [f'<LEDGER NAME="{e(name)}" RESERVEDNAME=""><PARENT>{e(l["parent"])}</PARENT>'
                 f'<PARTYGSTIN></PARTYGSTIN><GSTDUTYHEAD>{e(l.get("duty_head", ""))}</GSTDUTYHEAD>'
                 f'<TAXTYPE>{e(l.get("tax_type", ""))}</TAXTYPE>'
                 f'<AFFECTSSTOCK>{"Yes" if l.get("affects_stock") else "No"}</AFFECTSSTOCK>'
                 f'<APPROPRIATEFOR>{e(l.get("appropriate_for", ""))}</APPROPRIATEFOR>'
                 f'<GSTAPPROPRIATETO>{e(l.get("appropriate_to", ""))}</GSTAPPROPRIATETO>'
                 f'<EXCISEALLOCTYPE>{e(l.get("method", ""))}</EXCISEALLOCTYPE>']
        parts.append("<LEDGSTREGDETAILS.LIST>" + (
            f'<GSTREGISTRATIONTYPE>{e(l["reg_type"])}</GSTREGISTRATIONTYPE>'
            f'<PLACEOFSUPPLY>{e(l["pos"])}</PLACEOFSUPPLY><GSTIN>{l["gstin"]}</GSTIN>' if l.get("gstin") else "     ")
            + "</LEDGSTREGDETAILS.LIST>")
        if l.get("state"):
            parts.append(f'<LEDMAILINGDETAILS.LIST><STATE>{e(l["state"])}</STATE></LEDMAILINGDETAILS.LIST>')
        parts.append(l.get("gst_xml", ""))
        if with_balance:
            b = self.balance(name)
            parts.append(f'<CLOSINGBALANCE>{"" if b == 0 else f"{b:.2f}"}</CLOSINGBALANCE>'
                         f'<TIAISDR>{"Yes" if b < 0 else "No"}</TIAISDR>')
        return "".join(parts) + "</LEDGER>"

    def voucher_xml(self, v: dict) -> str:
        inv = v.get("inventory", [])
        purch: dict[str, Decimal] = {}
        for i in inv:          # real Tally: an item invoice's ALLLEDGERENTRIES also holds the purchase-ledger line
            purch[i["ledger"]] = purch.get(i["ledger"], Decimal(0)) + Decimal(i["amount"])
        tag = "ALLLEDGERENTRIES.LIST" if inv else "LEDGERENTRIES.LIST"
        all_lines = v["lines"] + [{"ledger": k, "dp": "Yes", "amount": f"{a:.2f}"} for k, a in purch.items()]
        lines = "".join(f'<{tag}><LEDGERNAME>{e(l["ledger"])}</LEDGERNAME>'
                        f'<ISDEEMEDPOSITIVE>{l["dp"]}</ISDEEMEDPOSITIVE><AMOUNT>{l["amount"]}</AMOUNT>'
                        f'{l.get("gst_xml", "")}</{tag}>' for l in all_lines)
        lines += "".join(
            f'<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>{e(i["item"])}</STOCKITEMNAME><ISDEEMEDPOSITIVE>Yes'
            f'</ISDEEMEDPOSITIVE><RATE>{e(i["rate"])}</RATE><DISCOUNT>{i["discount"]}</DISCOUNT>'
            f'<AMOUNT>{i["amount"]}</AMOUNT><ACTUALQTY>{e(i["qty_text"])}</ACTUALQTY>'
            f'<BILLEDQTY>{e(i["qty_text"])}</BILLEDQTY>'
            f'<BATCHALLOCATIONS.LIST><GODOWNNAME>{e(i["godown"])}</GODOWNNAME></BATCHALLOCATIONS.LIST>'
            f'<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>{e(i["ledger"])}</LEDGERNAME><ISDEEMEDPOSITIVE>Yes'
            f'</ISDEEMEDPOSITIVE><AMOUNT>{i["amount"]}</AMOUNT></ACCOUNTINGALLOCATIONS.LIST>'
            '</ALLINVENTORYENTRIES.LIST>' for i in inv)
        if not inv:   # live TallyPrime (E2E, vouchers 13/14): an accounting invoice exports one EMPTY inventory tag
            lines += "<ALLINVENTORYENTRIES.LIST> </ALLINVENTORYENTRIES.LIST>"
        return (f'<VOUCHER VCHTYPE="{e(v["type"])}"><DATE>{v["date"]}</DATE><GUID>g-{v["number"]}</GUID>'
                f'<VOUCHERNUMBER>{v["number"]}</VOUCHERNUMBER><VOUCHERTYPENAME>{e(v["type"])}</VOUCHERTYPENAME>'
                f'<REFERENCE>{e(v["reference"])}</REFERENCE><PARTYLEDGERNAME>{e(v["party"])}</PARTYLEDGERNAME>'
                f'<PARTYGSTIN>{v["party_gstin"]}</PARTYGSTIN><NARRATION>{e(v["narration"])}</NARRATION>'
                f'<ISOPTIONAL>{"Yes" if v.get("optional") else "No"}</ISOPTIONAL>'
                f'<ISCANCELLED>No</ISCANCELLED><ISDELETED>No</ISDELETED>'
                f'<VCHENTRYMODE>{v.get("mode", "")}</VCHENTRYMODE>'
                '<VCHGSTSTATUSISAPPLICABLE>Yes</VCHGSTSTATUSISAPPLICABLE>'
                + ('<VCHGSTSTATUSISINCLUDED>No</VCHGSTSTATUSISINCLUDED><VCHGSTSTATUSISUNCERTAIN>Yes'
                   '</VCHGSTSTATUSISUNCERTAIN>' if v["reference"] in self.gst_uncertain else
                   '<VCHGSTSTATUSISINCLUDED>Yes</VCHGSTSTATUSISINCLUDED><VCHGSTSTATUSISUNCERTAIN>No'
                   '</VCHGSTSTATUSISUNCERTAIN>')
                + f'{lines}</VOUCHER>')

    def do_import(self, body: str) -> str:
        root = ET.fromstring(sanitize(body))
        company = root.findtext(".//SVCURRENTCOMPANY")
        if company not in [c["name"] for c in self.companies]:
            return f"<RESPONSE><LINEERROR>Could not set SVCurrentCompany to {e(company)}</LINEERROR></RESPONSE>"
        created, errors, line_errors = 0, 0, []
        comp = next(c for c in self.companies if c["name"] == company)
        for u in root.iter("UNIT"):
            name = u.get("NAME")
            if name in self.units:
                errors += 1
                line_errors.append(f"Unit '{name}' already exists")
                continue
            self.units[name] = int(u.findtext("DECIMALPLACES") or 0)
            self.unit_uqc[name] = u.findtext("REPORTINGUQCDETAILS.LIST/REPORTINGUQCNAME") or ""
            created += 1
        for g in root.iter("GODOWN"):
            gd = comp.setdefault("godowns", ["Main Location"])
            if g.get("NAME") in gd:
                errors += 1
                line_errors.append(f"Godown '{g.get('NAME')}' already exists")
                continue
            gd.append(g.get("NAME"))
            created += 1
        for si in root.iter("STOCKITEM"):
            name = si.get("NAME")
            if name in self.stock_items or si.findtext("BASEUNITS") not in self.units:
                errors += 1
                line_errors.append(f"Stock Item '{name}': exists or unit missing")
                continue
            self.stock_items[name] = {"unit": si.findtext("BASEUNITS"), "hsn": si.findtext("HSNDETAILS.LIST/HSNCODE"),
                                      "rates": {r.findtext("GSTRATEDUTYHEAD"): r.findtext("GSTRATE")
                                                for r in si.iter("RATEDETAILS.LIST")}}
            created += 1
        for led in root.iter("LEDGER"):
            name = led.get("NAME")
            if name in self.ledgers:
                errors += 1
                line_errors.append(f"Ledger '{name}' already exists")
                continue
            reg, mail = led.find("LEDGSTREGDETAILS.LIST"), led.find("LEDMAILINGDETAILS.LIST")
            self.ledgers[name] = {
                "parent": led.findtext("PARENT"), "duty_head": led.findtext("GSTDUTYHEAD") or "",
                "tax_type": led.findtext("TAXTYPE") or "",
                "gstin": reg.findtext("GSTIN") if reg is not None else "",
                "reg_type": reg.findtext("GSTREGISTRATIONTYPE") if reg is not None else "",
                "pos": reg.findtext("PLACEOFSUPPLY") if reg is not None else "",
                "state": mail.findtext("STATE") if mail is not None else "",
                "affects_stock": led.findtext("AFFECTSSTOCK") == "Yes",
                # GST details as sent (gst_ledger): echoed back verbatim on export
                "gst_xml": "".join(ET.tostring(c, encoding="unicode") for c in led
                                   if c.tag in ("GSTAPPLICABLE", "GSTTYPEOFSUPPLY", "GSTDETAILS.LIST",
                                                "HSNDETAILS.LIST"))}
            created += 1
        for v in root.iter("VOUCHER"):
            gst_tags = ("GSTOVRDNTAXABILITY", "GSTOVRDNTYPEOFSUPPLY", "GSTHSNNAME", "GSTSOURCETYPE",
                        "GSTRATEINFERAPPLICABILITY", "RATEDETAILS.LIST")
            lines = [{"ledger": l.findtext("LEDGERNAME"), "dp": l.findtext("ISDEEMEDPOSITIVE"),
                      "amount": l.findtext("AMOUNT"),     # a line's GST details are stored as sent (live: same)
                      "gst_xml": "".join(ET.tostring(c, encoding="unicode") for c in l if c.tag in gst_tags)}
                     for l in v.findall("LEDGERENTRIES.LIST")]
            inv = []
            for i in v.findall("ALLINVENTORYENTRIES.LIST"):
                q = i.findtext("BILLEDQTY")
                inv.append({"item": i.findtext("STOCKITEMNAME"), "rate": i.findtext("RATE"),
                            "discount": i.findtext("DISCOUNT") or "", "amount": i.findtext("AMOUNT"), "qty_text": q,
                            "qty": Decimal(q.split()[0]), "godown": i.findtext("BATCHALLOCATIONS.LIST/GODOWNNAME"),
                            "ledger": i.findtext("ACCOUNTINGALLOCATIONS.LIST/LEDGERNAME")})
            missing = [l["ledger"] for l in lines if l["ledger"] not in self.ledgers] + \
                [i["ledger"] for i in inv if i["ledger"] not in self.ledgers]
            if missing:
                errors += 1
                line_errors.append(f"Ledger '{missing[0]}' does not exist!")
                continue
            if any(i["item"] not in self.stock_items for i in inv):
                errors += 1
                line_errors.append("Stock Item does not exist!")
                continue
            if sum(Decimal(l["amount"]) for l in lines) + sum(Decimal(i["amount"]) for i in inv) != 0:
                errors += 1
                line_errors.append("Voucher totals do not match!")
                continue
            self.vouchers.append({"date": v.findtext("DATE"), "type": v.findtext("VOUCHERTYPENAME"),
                                  "number": len(self.vouchers) + 1, "reference": v.findtext("REFERENCE"),
                                  "party": v.findtext("PARTYLEDGERNAME"), "party_gstin": v.findtext("PARTYGSTIN"),
                                  "narration": v.findtext("NARRATION") or "", "lines": lines, "inventory": inv,
                                  "mode": v.findtext("VCHENTRYMODE") or ""})
            created += 1
        le = "".join(f"<LINEERROR>{e(x)}</LINEERROR>" for x in line_errors)
        return (f"<RESPONSE>{le}<CREATED>{created}</CREATED><ALTERED>0</ALTERED><DELETED>0</DELETED>"
                f"<LASTVCHID>{len(self.vouchers)}</LASTVCHID><LASTMID>0</LASTMID><COMBINED>0</COMBINED>"
                f"<IGNORED>0</IGNORED><ERRORS>{errors}</ERRORS><CANCELLED>0</CANCELLED>"
                "<EXCEPTIONS>0</EXCEPTIONS></RESPONSE>")

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
