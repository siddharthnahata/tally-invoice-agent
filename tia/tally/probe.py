"""`tia tally probe`: read-only discovery against a live TallyPrime.

Sends Export requests only (enforced by fetch_tally_xml(read_only=True)), saves every
request and masked response under tests/fixtures/tally_live/, and reports which
candidate fields actually come back non-empty. The saved pairs become the mock Tally's
replay data, and the confirmed field names go into docs/tally-integration.md.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from .. import gstin as G
from .. import money
from .client import (DEFAULT_HOST, DEFAULT_PORT, export_collection, fetch_tally_xml,
                     mask_sensitive, parse, ping, tally_error)

# Candidate FETCH fields. Unknown names are expected to come back empty or absent;
# finding out which ones Tally fills is the point of the probe.
COMPANY_FIELDS = [
    "NAME", "GUID", "BASICCOMPANYFORMALNAME", "MAILINGNAME", "COMPANYNUMBER",
    "STARTINGFROM", "BOOKSFROM", "ENDINGAT", "LASTVOUCHERDATE",
    "STATENAME", "COUNTRYNAME", "PINCODE", "ADDRESS.LIST", "EMAIL", "INCOMETAXNUMBER",
    "ISGSTON", "GSTREGISTRATIONNUMBER", "GSTREGISTRATIONTYPE", "GSTAPPLICABLEDATE",
    "GSTSTATE", "CMPGSTIN", "TAXUNITNAME", "GSTREGISTRATIONDETAILS.LIST",
    "COMPANYGSTREGDETAILS.LIST", "TAXREGISTRATIONDETAILS.LIST", "CMPGSTREGDETAILS.LIST",
]

LEDGER_FIELDS = [
    "NAME", "GUID", "PARENT", "PARTYGSTIN", "GSTREGISTRATIONTYPE", "LEDSTATENAME", "STATENAME",
    "COUNTRYNAME", "PINCODE", "ADDRESS.LIST", "LEDMAILINGDETAILS.LIST", "LEDGSTREGDETAILS.LIST",
    "GSTDUTYHEAD", "TAXTYPE", "GSTAPPLICABLE", "TYPEOFSUPPLY", "GSTTYPEOFSUPPLY", "ISBILLWISEON",
    "ROUNDINGMETHOD", "ROUNDINGLIMIT", "RATEOFTAXCALCULATION", "GSTDETAILS.LIST",
]

VOUCHER_TYPE_FIELDS = ["NAME", "GUID", "PARENT", "NUMBERINGMETHOD", "ISACTIVE", "ISDEEMEDPOSITIVE",
                       "AFFECTSSTOCK"]

VOUCHER_FIELDS = [
    "DATE", "GUID", "MASTERID", "ALTERID", "VOUCHERNUMBER", "VOUCHERTYPENAME",
    "REFERENCE", "REFERENCEDATE", "PARTYLEDGERNAME", "PARTYNAME", "PARTYGSTIN", "STATENAME",
    "PLACEOFSUPPLY", "GSTREGISTRATIONTYPE", "CMPGSTIN", "CMPGSTSTATE", "CMPGSTREGISTRATIONTYPE",
    "GSTREGISTRATION", "NARRATION", "ISOPTIONAL", "ISCANCELLED", "ISDELETED", "ISINVOICE",
    "PERSISTEDVIEW", "VCHENTRYMODE", "IRNACKNO", "IRN",
    "ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST", "ALLINVENTORYENTRIES.LIST",
]

# (key, TDL formula, what it is for). Each runs in its own request so one unsupported
# formula cannot spoil the others.
COMPANY_COMPUTES = [
    ("period_from_var", "##SVFromDate", "current period start (system variable)"),
    ("period_to_var", "##SVToDate", "current period end (system variable)"),
    ("period_from_fn", "$$SystemPeriodFrom", "current period start (function)"),
    ("period_to_fn", "$$SystemPeriodTo", "current period end (function)"),
    ("current_company", "##SVCurrentCompany", "company Tally treats as current"),
    ("version_release", "$$ProdInfo:ProdReleaseAsStr", "Tally release (speculative)"),
    ("version_sysinfo", "$$SysInfo:Version", "Tally version (speculative)"),
]


@dataclass
class ProbeResult:
    key: str
    title: str
    ok: bool = False
    error: str | None = None
    objects: int = 0
    fields: list[dict] = field(default_factory=list)   # {field, found, example}
    notes: dict = field(default_factory=dict)
    files: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- XML helpers

def _objects(root: ET.Element | None, obj_tag: str | None = None) -> list[ET.Element]:
    """Objects inside <COLLECTION>, or every element named obj_tag."""
    if root is None:
        return []
    out: list[ET.Element] = []
    for coll in root.iter("COLLECTION"):
        out.extend(list(coll))
    if not out and obj_tag:
        out = list(root.iter(obj_tag))
    return out


def flatten(el: ET.Element, prefix: str = "") -> list[tuple[str, str]]:
    """(path, value) for every non-empty text and attribute below el (el's own tag excluded)."""
    out: list[tuple[str, str]] = []
    for k, v in el.attrib.items():
        if v.strip():
            out.append((f"{prefix}@{k}", v.strip()))
    for child in el:
        p = f"{prefix}{child.tag}"
        if child.text and child.text.strip():
            out.append((p, child.text.strip()))
        out.extend(flatten(child, p + "/"))
    return out


def _matches(path: str, candidate: str) -> bool:
    return (path == candidate or path.startswith(candidate + "/") or path == "@" + candidate
            or path.startswith(candidate + ".LIST/"))


def field_report(objs: list[ET.Element], candidates: list[str]) -> list[dict]:
    flat = [flatten(o) for o in objs]
    rows = []
    for c in candidates:
        example, count = None, 0
        for pairs in flat:
            hits = [(p, v) for p, v in pairs if _matches(p, c)]
            if hits:
                count += 1
                if example is None:
                    p, v = hits[0]
                    sub = p[len(c) + 1:] if p.startswith(c + "/") else ""
                    example = (f"{sub}={v}" if sub else v)[:80]
        rows.append({"field": c, "found": count > 0, "in_objects": count, "example": example})
    return rows


def gstin_paths(objs: list[ET.Element]) -> dict[str, int]:
    """Which tags hold GSTIN-shaped values: how Tally exposes registrations."""
    c: Counter = Counter()
    for o in objs:
        for p, v in flatten(o):
            if G.PATTERN.match(v.strip().upper()):
                c[p] += 1
    return dict(c)


def _text(el: ET.Element, tag: str) -> str:
    x = el.find(tag)
    return (x.text or "").strip() if x is not None and x.text else ""


def _yes(el: ET.Element, tag: str) -> bool:
    return _text(el, tag).lower() == "yes"


# ---------------------------------------------------------------- analysis

def analyse_vouchers(objs: list[ET.Element], from_date: str, to_date: str,
                     duty_heads: dict[str, str]) -> dict:
    dates = [_text(v, "DATE") for v in objs if _text(v, "DATE")]
    outside = [d for d in dates if not (from_date <= d <= to_date)]
    live = [v for v in objs if not (_yes(v, "ISOPTIONAL") or _yes(v, "ISCANCELLED") or _yes(v, "ISDELETED"))]
    signs: Counter = Counter()
    balanced = unbalanced = unparsable = 0
    with_split = 0
    modes: Counter = Counter()
    for v in live:
        party = _text(v, "PARTYLEDGERNAME")
        entries = v.findall("ALLLEDGERENTRIES.LIST") or v.findall("LEDGERENTRIES.LIST")
        inv = v.findall("ALLINVENTORYENTRIES.LIST")
        modes["item invoice" if inv else "accounting invoice"] += 1
        alloc = [a for i in inv for a in i.findall("ACCOUNTINGALLOCATIONS.LIST")]
        amounts, heads = [], set()
        for e in entries + alloc:
            name = _text(e, "LEDGERNAME")
            amt = _text(e, "AMOUNT")
            role = "party" if name and name == party else ("tax" if name in duty_heads else "other")
            if name in duty_heads:
                heads.add(duty_heads[name])
            try:
                p = money.to_paise(amt) if amt else 0
            except money.MoneyError:
                unparsable += 1
                continue
            amounts.append(p)
            sign = "negative" if p < 0 else ("positive" if p > 0 else "zero")
            signs[f"{role}: ISDEEMEDPOSITIVE={_text(e, 'ISDEEMEDPOSITIVE') or '?'}, AMOUNT {sign}"] += 1
        if amounts:
            if sum(amounts) == 0:
                balanced += 1
            else:
                unbalanced += 1
        if heads:
            with_split += 1
    return {
        "requested_window": f"{from_date}..{to_date}",
        "returned_dates": f"{min(dates)}..{max(dates)}" if dates else None,
        "dates_outside_window": len(outside),
        "period_trap": bool(outside),
        "vouchers": len(objs),
        "optional": sum(_yes(v, "ISOPTIONAL") for v in objs),
        "cancelled": sum(_yes(v, "ISCANCELLED") for v in objs),
        "deleted": sum(_yes(v, "ISDELETED") for v in objs),
        "live": len(live),
        "with_reference": sum(bool(_text(v, "REFERENCE")) for v in live),
        "with_partygstin": sum(bool(_text(v, "PARTYGSTIN")) for v in live),
        "voucher_types": dict(Counter(_text(v, "VOUCHERTYPENAME") for v in objs)),
        "entry_modes": dict(modes),
        "with_tax_split_via_gstdutyhead": with_split,
        "ledger_lines_balanced_vouchers": balanced,
        "ledger_lines_unbalanced_vouchers": unbalanced,
        "unparsable_amounts": unparsable,
        "sign_patterns": dict(signs.most_common()),
    }


def analyse_ledgers(objs: list[ET.Element]) -> tuple[dict, dict[str, str]]:
    duty: dict[str, str] = {}
    master_partygstin = reg_gstin = 0
    for l in objs:
        name = l.get("NAME") or _text(l, "NAME")
        head = _text(l, "GSTDUTYHEAD")
        if head and name:
            duty[name] = head
        master_partygstin += bool(_text(l, "PARTYGSTIN"))
        reg_gstin += any(_text(r, "GSTIN") for r in l.findall("LEDGSTREGDETAILS.LIST"))
    return ({
        "ledgers": len(objs),
        "gstdutyhead_values": dict(Counter(duty.values())),
        "master_partygstin_nonempty": master_partygstin,
        "ledgstregdetails_gstin_nonempty": reg_gstin,
        "parents": dict(Counter(_text(l, "PARENT") for l in objs).most_common(15)),
    }, duty)


# ---------------------------------------------------------------- runner

def previous_month(today: date | None = None) -> str:
    d = (today or date.today()).replace(day=1) - timedelta(days=1)
    return f"{d:%Y-%m}"


def month_window(month: str) -> tuple[str, str]:
    y, m = (int(x) for x in month.split("-"))
    first = date(y, m, 1)
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return f"{first:%Y%m%d}", f"{nxt - timedelta(days=1):%Y%m%d}"


class Prober:
    def __init__(self, out_dir: Path, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 timeout: float = 120):
        self.out, self.host, self.port, self.timeout = Path(out_dir), host, port, timeout
        self.out.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.results: list[ProbeResult] = []

    def _save(self, slug: str, request: str, response: str | None) -> list[str]:
        self.n += 1
        stem = f"{self.n:02d}_{slug}"
        files = []
        (self.out / f"{stem}.request.xml").write_text(request, encoding="utf-8")
        files.append(f"{stem}.request.xml")
        if response is not None:
            (self.out / f"{stem}.response.xml").write_text(mask_sensitive(response), encoding="utf-8")
            files.append(f"{stem}.response.xml")
        return files

    def run(self, key: str, title: str, base: str, obj_type: str, candidates: list[str] | None = None,
            **kw) -> tuple[ProbeResult, list[ET.Element]]:
        name, xml = export_collection(base, obj_type, **kw)
        res = fetch_tally_xml(xml, host=self.host, port=self.port, timeout=self.timeout, read_only=True)
        r = ProbeResult(key, title)
        r.notes["collection"] = name
        r.files = self._save(key, xml, res.get("text"))
        objs: list[ET.Element] = []
        if not res["ok"]:
            r.error = res["error"]
        else:
            err = tally_error(res["text"])
            root = parse(res["text"])
            if err:
                r.error = err
            elif root is None:
                r.error = "response is not well-formed XML"
            else:
                r.ok = True
                objs = _objects(root, obj_type.upper())
                r.objects = len(objs)
                if candidates:
                    r.fields = field_report(objs, candidates)
        self.results.append(r)
        return r, objs


def probe(out_dir: str | Path, *, company: str | None = None, month: str | None = None,
          host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 120) -> dict:
    p = Prober(Path(out_dir), host, port, timeout)
    pong = ping(host=host, port=port)
    p._save("ping", f"GET http://{host}:{port}/", pong.get("text") or pong.get("error"))
    if not pong["ok"]:
        return {"ok": False, "code": "TALLY_UNREACHABLE", "error": pong["error"],
                "hint": "Open TallyPrime, load a company, and enable its HTTP server on port 9000 "
                        "(F1 Help > Settings > Connectivity > Client/Server configuration: "
                        "TallyPrime acts as Server or Both). Check the exact menu in your release."}

    # 1. companies
    r, comps = p.run("company_list", "Loaded companies", "Probe Company List", "Company",
                     COMPANY_FIELDS, fetch=COMPANY_FIELDS)
    names = [c.get("NAME") or _text(c, "NAME") for c in comps]
    r.notes["loaded"] = names
    r.notes["gstin_paths"] = gstin_paths(comps)
    if not r.ok:
        return _finish(p, pong, error=f"company list failed: {r.error}")
    if not names:
        return _finish(p, pong, error="no company is loaded in Tally")
    if company is None:
        if len(names) > 1:
            return _finish(p, pong, error="several companies are loaded; rerun with --company",
                           extra={"companies": names})
        company = names[0]
    elif company not in names:
        return _finish(p, pong, error=f"company {company!r} is not loaded", extra={"companies": names})

    r, comps_all = p.run("company_all_methods", "Company: every native method", "Probe Company All",
                         "Company", native_methods=["*"])
    if r.ok:
        sel = [c for c in comps_all if (c.get("NAME") or _text(c, "NAME")) == company] or comps_all
        flat = flatten(sel[0]) if sel else []
        r.notes["nonempty_methods"] = len({p_.split("/")[0] for p_, _ in flat})
        r.notes["gstin_paths"] = gstin_paths(sel)
        r.notes["date_like"] = {k: v for k, v in flat if re.fullmatch(r"\d{8}", v)}

    for key, formula, what in COMPANY_COMPUTES:
        tag = "TIAVAL"
        r, objs = p.run(f"compute_{key}", f"Compute {formula} ({what})", f"Probe {key}", "Company",
                        fetch=["NAME", tag], computes={tag: formula}, company=company)
        if r.ok:
            vals = [_text(o, tag) for o in objs if (o.get("NAME") or _text(o, "NAME")) == company] or \
                   [_text(o, tag) for o in objs]
            v = next((x for x in vals if x), None)
            r.fields = [{"field": formula, "found": v is not None, "in_objects": sum(bool(x) for x in vals),
                         "example": v}]

    # 2. GST registrations (TallyPrime 3.0+ can hold several per company)
    for obj_type in ("TaxUnit", "GSTRegistration"):
        r, objs = p.run(f"registrations_{obj_type.lower()}", f"GST registrations as {obj_type}",
                        f"Probe {obj_type}", obj_type, native_methods=["*"], company=company)
        if r.ok:
            r.notes["gstin_paths"] = gstin_paths(objs)
            r.notes["names"] = [o.get("NAME") or _text(o, "NAME") for o in objs][:20]

    # 3. ledgers
    r, ledgers = p.run("ledgers", "Ledgers", "Probe Ledgers", "Ledger", LEDGER_FIELDS,
                       fetch=LEDGER_FIELDS, company=company)
    duty: dict[str, str] = {}
    if r.ok:
        r.notes["stats"], duty = analyse_ledgers(ledgers)
        r.notes["gstin_paths"] = gstin_paths(ledgers)
    r, objs = p.run("ledger_primary_group", "Ledger primary group (compute)", "Probe Ledger Primary",
                    "Ledger", fetch=["NAME", "PARENT", "TIAPRIMARY"],
                    computes={"TIAPRIMARY": "$_PrimaryGroup"}, company=company)
    if r.ok:
        r.fields = field_report(objs, ["TIAPRIMARY"])
        r.notes["primary_groups"] = dict(Counter(_text(o, "TIAPRIMARY") for o in objs).most_common(15))

    # 4. voucher types
    r, vts = p.run("voucher_types", "Voucher types", "Probe Voucher Types", "VoucherType",
                   VOUCHER_TYPE_FIELDS, fetch=VOUCHER_TYPE_FIELDS, company=company)
    if r.ok:
        pairs = [((v.get("NAME") or _text(v, "NAME")), _text(v, "PARENT")) for v in vts]
        r.notes["purchase_types_by_parent"] = [n for n, par in pairs if par == "Purchase"]
        r.notes["name_says_purchase_but_parent_differs"] = [
            f"{n} -> {par}" for n, par in pairs if n and "purchase" in n.lower() and par != "Purchase"]

    # 5. one month of purchase vouchers
    month = month or previous_month()
    f, t = month_window(month)
    r, vchs = p.run(f"purchase_vouchers_{f[:6]}", f"Purchase vouchers {month}", "Probe Purchase Vouchers",
                    "Voucher", VOUCHER_FIELDS, fetch=VOUCHER_FIELDS,
                    filters={"IsPurchase": "$$IsPurchase:$VoucherTypeName"},
                    company=company, from_date=f, to_date=t)
    if r.ok:
        r.notes["stats"] = analyse_vouchers(vchs, f, t, duty)
        r.notes["gstin_paths"] = gstin_paths(vchs)

    return _finish(p, pong, company=company, month=month)


def _finish(p: Prober, pong: dict, *, error: str | None = None, company: str | None = None,
            month: str | None = None, extra: dict | None = None) -> dict:
    summary = {
        "ok": error is None,
        "error": error,
        "company": company,
        "month": month,
        "server": pong.get("text"),
        "out_dir": str(p.out),
        "probes": [r.__dict__ for r in p.results],
        **(extra or {}),
    }
    (p.out / "findings.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    (p.out / "findings.md").write_text(render_markdown(summary), encoding="utf-8")
    summary["findings_md"] = str(p.out / "findings.md")
    return summary


def render_markdown(s: dict) -> str:
    lines = ["# Tally probe findings", "",
             f"- Server: `{s.get('server')}`", f"- Company: `{s.get('company')}`",
             f"- Month probed: `{s.get('month')}`"]
    if s.get("error"):
        lines.append(f"- **Stopped:** {s['error']}")
    if s.get("companies"):
        lines.append(f"- Loaded companies: {', '.join(s['companies'])}")
    lines += ["", "| Probe | Field | Found | Example |", "|---|---|---|---|"]
    for r in s["probes"]:
        status = "ok" if r["ok"] else f"ERROR: {r['error']}"
        if not r["fields"]:
            lines.append(f"| {r['title']} | ({r['objects']} objects) | {status} | |")
        for fr in r["fields"]:
            ex = (fr["example"] or "").replace("|", "\\|")
            lines.append(f"| {r['title']} | `{fr['field']}` | {'yes' if fr['found'] else 'no'} | {ex} |")
    lines += ["", "## Notes per probe", ""]
    for r in s["probes"]:
        if r["notes"]:
            lines.append(f"### {r['title']}")
            lines.append("```json")
            lines.append(json.dumps(r["notes"], indent=2, ensure_ascii=False))
            lines.append("```")
    return "\n".join(lines) + "\n"


def findings_table(s: dict) -> str:
    """Short plain-text table for the terminal."""
    rows = [("probe", "field", "found", "example")]
    for r in s["probes"]:
        if not r["ok"]:
            rows.append((r["key"], "-", "ERROR", (r["error"] or "")[:60]))
            continue
        for fr in r["fields"]:
            rows.append((r["key"], fr["field"], "yes" if fr["found"] else "no", (fr["example"] or "")[:50]))
    w = [max(len(str(x[i])) for x in rows) for i in range(3)]
    return "\n".join(f"{a:<{w[0]}}  {b:<{w[1]}}  {c:<{w[2]}}  {d}" for a, b, c, d in rows)
