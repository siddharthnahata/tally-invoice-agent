"""Calibration on a new install: dates inside the test company's period, masters created on the TEST company
only (after the list was shown), and the blank-HSN accounting-invoice step."""
import json
from datetime import date

import pytest

from tests.fake_tally import FakeTally
from tia.session import SessionError, build_profile, lock, new_session, state_dir
from tia.tally import caldates
from tia.tally import calmasters as CM
from tia.tally.calibrate import BILLS, Calibration
from tia.tally.export import TallySession

FIRM = "08WKTPB2389Q1ZN"


# ------------------------------------------------------------------------------------------- dates

@pytest.mark.parametrize("period,today,window", [
    (("20260401", "20270331"), date(2026, 11, 26), ("20261101", "20261126")),   # this month so far
    (("20260401", "20270331"), date(2026, 12, 3), ("20261101", "20261130")),    # 3 days in: previous month
    (("20270401", "20280331"), date(2027, 4, 2), ("20270401", "20270402")),     # new FY, no earlier month
    (("20250401", "20260331"), date(2026, 11, 26), ("20260301", "20260331")),   # period in the past
    (("20260401", "20260430"), date(2026, 11, 26), ("20260401", "20260430")),
])
def test_window_inside_the_period_and_not_after_today(period, today, window):
    assert caldates.choose_window(*period, today=today) == window


def test_template_dates_keep_their_offsets_and_clip_to_the_window():
    w = ("20261101", "20261126")
    assert caldates.actual("20261025", w) == "20261101"
    assert caldates.actual("20261031", w) == "20261107"
    short = ("20270401", "20270402")
    assert caldates.actual("20261025", short) == "20270401"
    assert caldates.actual("20261031", short) == "20270402"           # clipped, still inside the period


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally(companies=[{"name": "TIA Test Co", "guid": "00000000-0000-4000-8000-0000000000aa",
                               "gstin": FIRM, "state": "Rajasthan", "books_from": "20260401"}],
                   period=("20270401", "20280331")) as fake:
        ts = TallySession(port=fake.port, timeout=5)
        draft = build_profile(ts, "TIA Test Co", expect_gstin=FIRM)
        assert draft["problems"] == []
        new_session("CAL", draft)
        lock("CAL")
        yield fake, ts, tmp_path


def test_calibration_vouchers_are_dated_inside_the_current_period(env):
    fake, ts, home = env
    cal = Calibration("CAL", ts)
    assert cal.masters()
    for bill in BILLS:
        assert cal.post_bill(bill), [r for r in cal.state["rows"] if not r["pass"]]
    dates = sorted(v["date"] for v in fake.vouchers)
    assert dates and all("20270401" <= d <= "20280331" for d in dates)          # not October 2026
    stored = json.loads((state_dir() / "calibration_dates.json").read_text("utf-8"))
    w = stored["00000000-0000-4000-8000-0000000000aa"]["window"]
    assert all(w[0] <= d <= w[1] for d in dates)
    assert Calibration("CAL", ts).window == tuple(w)                       # the same window on every later run


# ------------------------------------------------------------------------------------------- masters

def test_masters_listed_then_created_only_after_confirm(env):
    fake, ts, home = env
    r = CM.plan_and_create("CAL", confirm=False, ts=ts)
    names = r["to_create"]
    assert {"Main", "Lime Stone Chips", "Repairs & Maintenance @18%", "Purchase @18% (blank HSN)",
            "Freight Inward", "Kestrel Chemicals Pvt Ltd"} <= set(names)
    assert "MT" not in names                                    # the fake already has MT with 3 decimals
    assert fake.imports == [] and "writes" in r
    item = next(m for m in r["masters"] if m["name"] == "Lime Stone Chips")
    assert "HSN: 25210090" in item["settings"]
    r = CM.plan_and_create("CAL", confirm=True, ts=ts)
    assert r["ok"], r["checks"]
    assert fake.stock_items["Lime Stone Chips"]["unit"] == "MT"
    assert fake.stock_items["Lime Stone Chips"]["rates"]["IGST"] == "5"
    assert "Main" in fake.companies[0]["godowns"]
    assert "Purchase @18% (blank HSN)" in fake.ledgers
    n = len(fake.imports)
    r = CM.plan_and_create("CAL", confirm=True, ts=ts)          # nothing left to create; nothing altered
    assert r["ok"] and r["to_create"] == [] and len(fake.imports) == n


def test_unit_with_other_settings_is_reported_not_changed(env):
    fake, ts, home = env
    fake.units["MT"] = 2
    r = CM.plan_and_create("CAL", confirm=False, ts=ts)
    assert any(x["name"] == "MT" and "decimals" in x["problem"] for x in r["existing_with_other_settings"])
    assert "MT" not in r["to_create"]


def test_masters_refused_on_a_real_looking_company(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:                                  # "Demo Minerals": no "test" in the name
        ts = TallySession(port=fake.port, timeout=5)
        new_session("S", build_profile(ts, "Demo Minerals", expect_gstin=FIRM))
        lock("S")
        with pytest.raises(SessionError) as e:
            CM.plan_and_create("S", confirm=True, ts=ts)
        assert e.value.code == "NOT_TEST_COMPANY" and fake.imports == []


def test_masters_refused_on_a_test_named_company_with_real_vouchers(env):
    fake, ts, home = env
    fake.ledgers["Some Party"] = {"parent": "Sundry Creditors"}
    fake.vouchers.append({"date": "20270410", "type": "Purchase", "number": 1, "reference": "INV/77",
                          "party": "Some Party", "party_gstin": "", "narration": "", "mode": "",
                          "lines": [{"ledger": "Some Party", "dp": "No", "amount": "100.00"}], "inventory": []})
    with pytest.raises(SessionError) as e:
        CM.plan_and_create("CAL", confirm=True, ts=ts)
    assert e.value.code == "NOT_TEST_COMPANY" and fake.imports == []


def test_masters_refused_on_another_company_once_a_test_company_is_recorded(env):
    fake, ts, home = env
    d = state_dir()
    (d / "tally_calibration.json").write_text(json.dumps({"passed": True, "test_company": "Other Test",
                                                          "test_company_guid": "ffff"}), encoding="utf-8")
    with pytest.raises(SessionError) as e:
        CM.plan_and_create("CAL", confirm=True, ts=ts)
    assert e.value.code == "NOT_TEST_COMPANY"


# ------------------------------------------------------------------------------------------- blank HSN

def _calibrated(env):
    fake, ts, home = env
    cal = Calibration("CAL", ts)
    assert CM.plan_and_create("CAL", confirm=True, ts=ts)["ok"]
    assert cal.masters()
    (state_dir() / "tally_calibration.json").write_text(json.dumps({
        "passed": True, "tally_host": "127.0.0.1", "tally_port": fake.port, "test_company": "TIA Test Co",
        "test_company_guid": "00000000-0000-4000-8000-0000000000aa",
        "modes": {"accounting_invoice": {"passed": True, "gst_status": {"passed": True}}}}), encoding="utf-8")
    return fake, ts


def test_blank_hsn_step_records_a_pass_only_when_included(env):
    from tia.tally.calibrate_acc import AccCalibration
    fake, ts = _calibrated(env)
    rec = AccCalibration("CAL", ts, party="Kestrel Chemicals Pvt Ltd").blank_hsn()
    assert rec["passed"], rec
    v = next(v for v in fake.vouchers if v["reference"] == "CAL-ACC/008")
    assert "20270401" <= v["date"] <= "20280331"
    c = json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    assert c["modes"]["accounting_invoice"]["ledger_without_hsn"]["passed"] is True
    assert c["modes"]["accounting_invoice"]["ledger_without_hsn"]["evidence"] == "CAL-ACC/008"


def test_blank_hsn_step_uncertain_is_recorded_as_not_passed(env):
    from tia.tally.calibrate_acc import AccCalibration
    fake, ts = _calibrated(env)
    fake.gst_uncertain.add("CAL-ACC/008")
    rec = AccCalibration("CAL", ts, party="Kestrel Chemicals Pvt Ltd").blank_hsn()
    assert rec["passed"] is False and any("GST status" in f for f in rec["failed"])
    c = json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    assert c["modes"]["accounting_invoice"]["ledger_without_hsn"]["passed"] is False
    from tia.posting import blank_hsn_ok
    profile = {"fields": {"company_guid": {"value": "some-real-company"}}}
    assert blank_hsn_ok(profile) is False                      # LEDGER_HSN_NOT_CALIBRATED stays for real companies


def test_hand_entry_guide_carries_the_real_date(env):
    from tia.tally.calibrate_acc import AccCalibration
    from tia.tally.calibrate_item import ItemCalibration
    fake, ts = _calibrated(env)
    a = AccCalibration("CAL", ts, party="Kestrel Chemicals Pvt Ltd").hand_entry()
    i = ItemCalibration("CAL", ts, party="Kestrel Chemicals Pvt Ltd").hand_entry()
    assert a["reference"] == "CAL-ACC/004" and a["date"][-4:] in ("2027", "2028") and a["total"] == "12000.00"
    assert i["reference"] == "CAL-ITEM/004" and "Lime Stone Chips: 30.000 MT @ 815.00, discount 2 %" in i["lines"][0]
