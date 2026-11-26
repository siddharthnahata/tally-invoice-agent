"""`tia tally calibrate-masters`: create what the calibration needs on the TEST company, after the user's yes.

Instead of asking the user to create exact names by hand, calibration lists every master its steps use (unit,
godown, stock item, ledgers), says which exist, and creates the missing ones only:
- on the calibration TEST company: the one recorded in state/tally_calibration.json, or, before the first
  calibration, a company whose name contains "test", that is the only company loaded and that has no purchase
  vouchers other than CAL-/E2E- ones in its current period (NOT_TEST_COMPANY otherwise);
- only with --confirm, after the list was shown and the user said yes;
- never altering an existing master (an existing one with other settings is reported, not changed).
Every created master is re-exported and checked. Real companies: tia never creates stock items, units or godowns.

Company features (GST on, inventory on, multiple godowns) are switched on by the user with F11; the list says
when one is off.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal

from ..session import SessionError, firm_in_tally, require_locked, state_dir, value
from . import masters as M
from .calibrate import MASTERS as BASE_LEDGERS
from .calibrate_acc import GST_LEDGER, NO_HSN_LEDGER, NO_HSN_PARENT, RATE, SAC
from .calibrate_item import FREIGHT_LEDGER, FREIGHT_PARENT, GODOWN, ITEM
from .export import TallySession

UNIT = ("MT", "Metric Ton", 3, "MTS-METRIC TON")
ITEM_HSN, ITEM_RATE = "25210090", Decimal("5")
GST_LEDGER_PARENT = "Indirect Expenses"
CAL_PREFIXES = ("CAL-", "E2E-")


@dataclass
class Need:
    kind: str          # unit | godown | stock_item | ledger
    name: str
    used_by: str
    show: list[tuple[str, str]]
    xml: str
    check: dict        # what the re-export must show

    def as_dict(self, exists: bool | None = None, problem: str | None = None) -> dict:
        d = {"kind": self.kind, "name": self.name, "used_by": self.used_by,
             "settings": [f"{k}: {v}" for k, v in self.show]}
        if exists is not None:
            d["exists"] = exists
        if problem:
            d["problem"] = problem
        return d


def needed(books_from: str) -> list[Need]:
    af = books_from or "20260401"
    item_gst = M.GstDetails("Goods", ITEM_HSN, ITEM_RATE, af)
    svc_gst = M.GstDetails("Services", SAC, RATE, af)
    blank_gst = M.GstDetails("Goods", "", Decimal("18"), af)
    out = [
        Need("unit", UNIT[0], "item invoices (quantities with 3 decimals)",
             [("Symbol", UNIT[0]), ("Formal name", UNIT[1]), ("Decimal places", str(UNIT[2])), ("UQC", UNIT[3])],
             M.unit_master(*UNIT, applicable_from=af), {"decimals": UNIT[2], "uqc": UNIT[3]}),
        Need("godown", GODOWN, "item invoices (stock goes into this godown)", [("Name", GODOWN), ("Under", "Primary")],
             M.godown_master(GODOWN), {}),
        Need("stock_item", ITEM, "item invoices",
             [("Name", ITEM), ("Units", UNIT[0]), ("GST", "Applicable, Goods"), ("HSN", ITEM_HSN),
              ("Rate", "IGST 5% (CGST 2.5% + SGST 2.5%)")],
             M.stock_item_master(ITEM, UNIT[0], item_gst), {"unit": UNIT[0], "hsn": ITEM_HSN, "IGST": "5"}),
    ]
    for m in BASE_LEDGERS:
        out.append(Need("ledger", m.name, "accounting/item invoices (base calibration)",
                        [("Under", m.parent), ("Kind", m.kind)] + ([("GSTIN", m.gstin), ("State", m.state)]
                                                                   if m.gstin else []),
                        m.xml(af), {"parent": m.parent}))
    out += [
        Need("ledger", GST_LEDGER, "accounting invoices (GST status Included)",
             M.describe_gst_ledger(GST_LEDGER, GST_LEDGER_PARENT, svc_gst, affects_stock=False),
             M.gst_ledger(GST_LEDGER, GST_LEDGER_PARENT, svc_gst, affects_stock=False),
             {"parent": GST_LEDGER_PARENT, "type_of_supply": "Services", "hsn": SAC, "IGST": "18"}),
        Need("ledger", NO_HSN_LEDGER, "accounting invoices into a ledger with blank HSN (bills with several HSNs)",
             M.describe_gst_ledger(NO_HSN_LEDGER, NO_HSN_PARENT, blank_gst, affects_stock=False),
             M.gst_ledger(NO_HSN_LEDGER, NO_HSN_PARENT, blank_gst, affects_stock=False),
             {"parent": NO_HSN_PARENT, "type_of_supply": "Goods", "hsn": "", "IGST": "18"}),
        Need("ledger", FREIGHT_LEDGER, "item invoices with freight (inside the GST base)",
             [("Under", FREIGHT_PARENT), ("GST applicability", "Not Applicable"),
              ("Include in assessable value calculation for", "GST"), ("Appropriate to", "Goods"),
              ("Method of calculation", "Based on Value")],
             M.additional_expense_ledger(FREIGHT_LEDGER, FREIGHT_PARENT, appropriate_to="Goods",
                                         method="Based on Value"), {"parent": FREIGHT_PARENT}),
    ]
    return out


def _calibration() -> dict:
    try:
        return json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def assert_test_company(ts: TallySession, profile: dict) -> dict:
    """Refuse unless the session's company is the calibration test company (see module doc)."""
    company, guid = value(profile, "company_name"), value(profile, "company_guid")
    info = firm_in_tally(ts, profile)
    if len(info["loaded_companies"]) > 1:
        raise SessionError("OTHER_COMPANIES_LOADED", "creating calibration masters needs the test company loaded "
                           "alone: shut the other companies in TallyPrime and run this again",
                           {"loaded": info["loaded_companies"]})
    cal = _calibration()
    if cal.get("test_company_guid"):
        if cal["test_company_guid"] != guid:
            raise SessionError("NOT_TEST_COMPANY", f"{company!r} is not the calibration test company "
                               f"({cal.get('test_company')!r}); calibration masters are created only there")
        return {"why": "recorded calibration test company"}
    if "test" not in company.lower():
        raise SessionError("NOT_TEST_COMPANY", f"{company!r}: the company's name must say it is a test company "
                           "(e.g. 'TIA Test Co') before tia creates calibration masters in it")
    frm, to = ts.current_period(company)
    real = [v for v in ts.purchase_vouchers(company, frm, to, slug="calmasters_empty_check")
            if not (v.get("reference") or "").upper().startswith(CAL_PREFIXES)]
    if real:
        raise SessionError("NOT_TEST_COMPANY", f"{company!r} already has {len(real)} purchase voucher(s) that are "
                           "not calibration vouchers: use an empty test company")
    return {"why": "name says test, loaded alone, no purchase vouchers"}


def _state(ts: TallySession, company: str) -> dict:
    return {"units": ts.units(company), "godowns": ts.godowns(company), "items": ts.stock_items(company),
            "ledgers": ts.ledger_gst(company), "settings": ts.ledger_settings(company)}


def _problem(n: Need, s: dict) -> tuple[bool, str | None]:
    """(exists, problem with its settings or None)."""
    c = n.check
    if n.kind == "unit":
        u = s["units"].get(n.name)
        if not u:
            return False, None
        bad = [f"{k} {u[k]!r}, needs {c[k]!r}" for k in ("decimals",) if u[k] != c[k]]
        if not (u["uqc"] or "").upper().startswith(c["uqc"].split("-")[0]):
            bad.append(f"UQC {u['uqc'] or '(blank)'!r}, needs {c['uqc']!r}")
        return True, "; ".join(bad) or None
    if n.kind == "godown":
        return n.name in s["godowns"], None
    if n.kind == "stock_item":
        it = s["items"].get(n.name)
        if not it:
            return False, None
        bad = []
        if it["unit"] != c["unit"]:
            bad.append(f"unit {it['unit']!r}, needs {c['unit']!r}")
        if it["hsn"] != c["hsn"]:
            bad.append(f"HSN {it['hsn'] or '(blank)'}, needs {c['hsn']}")
        if Decimal((it["gst_rates"].get("IGST") or "0").strip() or "0") != Decimal(c["IGST"]):
            bad.append(f"IGST {it['gst_rates'].get('IGST') or '(none)'}%, needs {c['IGST']}%")
        return True, "; ".join(bad) or None
    led = s["ledgers"].get(n.name) or s["settings"].get(n.name)
    if not led:
        return False, None
    bad = []
    if led.get("parent") != c["parent"]:
        bad.append(f"under {led.get('parent')!r}, needs {c['parent']!r}")
    if "type_of_supply" in c:
        g = s["ledgers"].get(n.name) or {}
        if g.get("type_of_supply") != c["type_of_supply"] or (g.get("hsn") or "") != c["hsn"] or \
                Decimal((g.get("rates", {}).get("IGST") or "0").strip() or "0") != Decimal(c["IGST"]):
            bad.append(f"GST details {g.get('type_of_supply') or '-'} / HSN {g.get('hsn') or '(blank)'} / IGST "
                       f"{(g.get('rates') or {}).get('IGST') or '-'}%, needs {c['type_of_supply']} / HSN "
                       f"{c['hsn'] or '(blank)'} / IGST {c['IGST']}%")
    return True, "; ".join(bad) or None


def plan_and_create(session: str, *, confirm: bool, ts: TallySession) -> dict:
    profile, _ = require_locked(session)
    company = value(profile, "company_name")
    why = assert_test_company(ts, profile)
    feats = ts.company_features(company)
    needs = needed(value(profile, "books_from"))
    before = _state(ts, company)
    rows = []
    for n in needs:
        exists, problem = _problem(n, before)
        rows.append((n, exists, problem))
    to_create = [n for n, ex, _ in rows if not ex]
    out = {"company": company, "test_company": why["why"],
           "features": {k: v for k, v in feats.items()},
           "masters": [n.as_dict(ex, pr) for n, ex, pr in rows],
           "to_create": [n.name for n in to_create],
           "existing_with_other_settings": [{"name": n.name, "problem": pr} for n, ex, pr in rows if ex and pr]}
    if not confirm:
        return {"ok": True, **out, "writes": "none: show the list to the user; add --confirm only after they said yes"}
    created = []
    for n in to_create:                       # units and godowns before the stock item that uses them
        firm_in_tally(ts, profile)            # re-checked before every write
        r = ts.import_xml(f"calmaster_{n.kind}_{n.name}", M.import_envelope(company, "All Masters", n.xml))
        created.append({"name": n.name, "kind": n.kind, "created": r["created"], "errors": r["errors"],
                        "line_errors": r["line_errors"]})
    after = _state(ts, company)
    checks = []
    for n in needs:
        exists, problem = _problem(n, after)
        checks.append({"name": n.name, "kind": n.kind, "ok": exists and not problem,
                       "actual": "missing after import" if not exists else (problem or "as listed")})
    ok = all(c["ok"] for c in checks if c["name"] in out["to_create"])
    return {"ok": ok, **out, "created": created, "checks": checks,
            **({} if ok else {"code": "CALIBRATION_MASTERS_FAILED"})}
