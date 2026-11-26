"""Full calibration flow against the stateful fake Tally (no live Tally needed)."""
import json
import os
import stat

import pytest

from tests.fake_tally import FakeTally
from tia import cli
from tia.session import SessionError, build_profile, firm_in_tally, lock, new_session, require_locked
from tia.tally.calibrate import BILLS, Calibration, calibration_passed
from tia.tally.dupcheck import fetch_books, month_chunks, padded_window
from tia.tally.export import TallyError, TallySession

FIRM = "08WKTPB2389Q1ZN"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:
        ts = TallySession(port=fake.port, timeout=5, capture_dir=tmp_path / "capture",
                          capture_keep_company="Demo Minerals")
        yield fake, ts, tmp_path


def _locked(ts, sid="calib"):
    draft = build_profile(ts, "Demo Minerals", expect_name="Demo Minerals", expect_gstin=FIRM)
    assert draft["problems"] == []
    new_session(sid, draft)
    return lock(sid)


def test_profile_fields_and_sources(env):
    fake, ts, _ = env
    draft = build_profile(ts, "Demo Minerals", expect_gstin=FIRM)
    f = draft["fields"]
    assert f["gstin"] == {"value": FIRM, "source": "tally"}
    assert f["pan"] == {"value": "WKTPB2389Q", "source": "derived"}
    assert f["state_code"]["value"] == "08" and f["state"]["value"] == "Rajasthan"
    assert f["gst_registration_type"]["value"] == "Regular"
    assert f["purchase_voucher_types"]["value"] == ["Purchase"]
    assert f["default_purchase_voucher_type"]["value"] == "Purchase"
    assert f["current_period_from"]["value"] == "20260401"
    assert f["tally_version"]["source"] == "not set"


def test_profile_refuses_wrong_gstin_or_name(env):
    _, ts, _ = env
    with pytest.raises(SessionError) as e:
        build_profile(ts, "Demo Minerals", expect_gstin="08CRLCA7343Q1ZX")
    assert e.value.code == "FIRM_MISMATCH"
    with pytest.raises(SessionError) as e:
        build_profile(ts, "Demo Minerals", expect_name="Demo Minerals Pvt Ltd")
    assert e.value.code == "FIRM_MISMATCH"
    with pytest.raises(SessionError) as e:
        build_profile(ts, "Nope Ltd")
    assert e.value.code == "COMPANY_NOT_LOADED"


def test_user_cannot_override_tally_value(env):
    _, ts, _ = env
    with pytest.raises(SessionError, match="cannot be overridden"):
        build_profile(ts, "Demo Minerals", user_values={"gstin": "08CRLCA7343Q1ZX"})
    d = build_profile(ts, "Demo Minerals", user_values={"pincode": "311001"})
    assert d["fields"]["pincode"] == {"value": "311001", "source": "user"}


def test_lock_is_read_only_and_tamper_is_detected(env):
    _, ts, home = env
    r = _locked(ts)
    path = home / "state" / "calib" / "firm_profile.json"
    assert not os.access(path, os.W_OK)
    profile, meta = require_locked("calib")
    assert meta["firm_profile_sha256"] == r["session"]["firm_profile_sha256"]
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    path.write_text(path.read_text("utf-8").replace(FIRM, "08CRLCA7343Q1ZX"), encoding="utf-8")
    with pytest.raises(SessionError) as e:
        require_locked("calib")
    assert e.value.code == "FIRM_PROFILE_TAMPERED"


def test_tampered_profile_blocks_cli_commands(env, capsys):
    fake, ts, home = env
    _locked(ts)
    path = home / "state" / "calib" / "firm_profile.json"
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    path.write_text(path.read_text("utf-8") + " ", encoding="utf-8")
    for argv in (["session", "show", "--session", "calib"],
                 ["tally", "calibrate", "--session", "calib", "--confirm", "--port", str(fake.port)]):
        assert cli.main(argv) == 1
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert out["code"] == "FIRM_PROFILE_TAMPERED"
    assert fake.imports == []


def test_session_cannot_be_relocked_or_reused(env):
    _, ts, _ = env
    _locked(ts)
    with pytest.raises(SessionError) as e:
        new_session("calib", build_profile(ts, "Demo Minerals"))
    assert e.value.code == "SESSION_EXISTS"


def test_firm_changed_in_tally(env):
    fake, ts, _ = env
    _locked(ts)
    profile, _ = require_locked("calib")
    assert firm_in_tally(ts, profile)["ok"]
    fake.companies = [{"name": "Demo Minerals", "guid": "another-guid", "gstin": FIRM,
                       "state": "Rajasthan", "books_from": "20260401"}]
    with pytest.raises(SessionError) as e:
        firm_in_tally(ts, profile)
    assert e.value.code == "FIRM_CHANGED_IN_TALLY"


def test_calibration_refuses_with_other_company_loaded(env):
    fake, ts, _ = env
    _locked(ts)
    fake.companies.append({"name": "Real Client Ltd", "guid": "x", "gstin": "08CRLCA7343Q1ZX",
                           "state": "Rajasthan", "books_from": "20240401"})
    with pytest.raises(SessionError) as e:
        Calibration("calib", ts).masters()
    assert e.value.code == "OTHER_COMPANIES_LOADED"
    assert fake.imports == []


def test_full_calibration_dry_run(env):
    fake, ts, home = env
    _locked(ts)
    cal = Calibration("calib", ts)
    assert cal.masters()
    for bill in BILLS:
        assert cal.post_bill(bill), [r for r in cal.state["rows"] if not r["pass"]]
    assert len(fake.vouchers) == 3
    assert cal.bills()
    imports_before = len(fake.imports)
    assert cal.duplicate()
    assert len(fake.imports) == imports_before            # duplicate blocked before any import
    assert cal.error_example()                             # LINEERROR captured, nothing created
    assert len(fake.vouchers) == 3
    assert cal.finalize()["passed"] is False               # period test not run yet
    fake.period = ("20260401", "20260430")                 # user moves the period with Alt+F2
    assert cal.period_trap()
    fin = cal.finalize()
    assert fin["passed"] and calibration_passed("127.0.0.1", fake.port)
    # balances: Kestrel Cr 55,396.00 ; Round Off Dr 0.10 (−0.40 then +0.50)
    rows = {r["test"]: r for r in cal.state["rows"]}
    assert rows["3b balance Round Off"]["expected"] == "₹0.10 Dr"
    assert rows["3b balance Kestrel Chemicals Pvt Ltd"]["expected"] == "₹55,396.00 Cr"
    # narration carries the profile hash; posted.jsonl written
    _, meta = require_locked("calib")
    assert all(meta["firm_profile_sha256"][:12] in v["narration"] for v in fake.vouchers)
    assert len((home / "state" / "posted.jsonl").read_text("utf-8").splitlines()) == 3
    # rerun posts nothing new
    fake.period = ("20260401", "20270331")
    cal2 = Calibration("calib", ts)
    for bill in BILLS:
        assert cal2.post_bill(bill)
    assert len(fake.vouchers) == 3


def test_uncertain_gst_status_fails_the_post(env):
    fake, ts, _ = env
    _locked(ts)
    cal = Calibration("calib", ts)
    assert cal.masters()
    fake.gst_uncertain.add(BILLS[0][3])                   # Tally marks this voucher Uncertain
    assert not cal.post_bill(BILLS[0])
    row = {r["test"]: r for r in cal.state["rows"]}[f"3{BILLS[0][0]} Tally GST status"]
    assert not row["pass"] and "GST_STATUS_UNCERTAIN" in row["actual"]


def test_finalize_keeps_the_item_invoice_record(env):
    fake, ts, home = env
    _locked(ts)
    cal = Calibration("calib", ts)
    assert cal.masters()
    for bill in BILLS:
        assert cal.post_bill(bill)
    cal.bills(); cal.duplicate(); cal.error_example()
    fake.period = ("20260401", "20260430")
    cal.period_trap()
    p = home / "state" / "tally_calibration.json"
    assert cal.finalize()["passed"]
    first = json.loads(p.read_text("utf-8"))
    acc = first["modes"]["accounting_invoice"]
    assert acc["gst_status"] == {"passed": True, "rows": 3}           # every bill read back Included
    assert acc["charges"]["passed"] is False
    first["modes"]["item_invoice"] = {"passed": True, "rows": 114}
    p.write_text(json.dumps(first), encoding="utf-8")
    assert cal.finalize()["passed"]                                   # re-run must not wipe the item record
    assert json.loads(p.read_text("utf-8"))["modes"]["item_invoice"] == {"passed": True, "rows": 114}


def test_capture_redacts_other_companies(env):
    fake, ts, home = env
    fake.companies.append({"name": "Real Client Ltd", "guid": "x", "gstin": "08CRLCA7343Q1ZX",
                           "state": "Rajasthan", "books_from": "20240401"})
    ts.companies()
    text = "".join(p.read_text("utf-8") for p in (home / "capture").glob("*.response.xml"))
    assert "Demo Minerals" in text and "Real Client Ltd" not in text


def test_period_trap_by_returned_dates(env):
    fake, ts, _ = env
    _locked(ts)
    Calibration("calib", ts).masters()
    Calibration("calib", ts).post_bill(BILLS[0])           # October voucher exists
    fake.period_trap = True                                # Tally ignores SVFROMDATE/SVTODATE
    with pytest.raises(TallyError) as e:
        fetch_books(ts, "Demo Minerals", ["20261025"])
    assert e.value.code == "TALLY_PERIOD" and "Alt+F2" in e.value.message


def test_windows_and_chunks():
    assert padded_window(["20261025"]) == ("20260901", "20261130")
    assert padded_window(["20261231", "20270105"]) == ("20261101", "20270228")
    assert month_chunks("20260901", "20261130") == [("20260901", "20260930"), ("20261001", "20261031"),
                                                    ("20261101", "20261130")]
    assert month_chunks("20260315", "20260402") == [("20260315", "20260331"), ("20260401", "20260402")]
