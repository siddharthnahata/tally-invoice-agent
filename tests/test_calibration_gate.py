"""Per-mode calibration gate, incl. charges (freight etc.), which are calibrated separately."""
import json

import pytest

from tia.session import state_dir
from tia.tally.calibrate import ACCOUNTING_GST_FINDING, CalibrationGateError, check_mode_calibrated
from tia.tally.verify import gst_status_problem
from tia.tally.calibrate_item import CHARGES_ITEM_FINDING, CHARGES_NEVER_TESTED

HOST, PORT = "127.0.0.1", 9000
GST_OK = {"passed": True}


def _write(tmp_path, monkeypatch, cal):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "tally_calibration.json").write_text(json.dumps(cal), encoding="utf-8")


def _cal(**modes):
    return {"passed": True, "tally_host": HOST, "tally_port": PORT, "modes": modes}


def _code(mode, charges):
    with pytest.raises(CalibrationGateError) as e:
        check_mode_calibrated(HOST, PORT, mode, has_charges=charges)
    return e.value.code


def test_no_calibration_file_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    assert _code("accounting_invoice", False) == "NOT_CALIBRATED"


def test_other_tally_install_refuses(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, {**_cal(), "tally_port": 9001})
    assert _code("accounting_invoice", False) == "NOT_CALIBRATED"


def test_bills_with_charges_refused_until_charges_pass(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, _cal(
        accounting_invoice={"passed": True, "charges": CHARGES_NEVER_TESTED, "gst_status": GST_OK},
        item_invoice={"passed": True, "charges": CHARGES_ITEM_FINDING, "gst_status": GST_OK}))
    assert check_mode_calibrated(HOST, PORT, "item_invoice", has_charges=False)["passed"] is True
    assert check_mode_calibrated(HOST, PORT, "accounting_invoice", has_charges=False)["passed"] is True
    assert _code("item_invoice", True) == "CHARGES_NOT_CALIBRATED"
    assert _code("accounting_invoice", True) == "CHARGES_NOT_CALIBRATED"
    with pytest.raises(CalibrationGateError) as e:
        check_mode_calibrated(HOST, PORT, "item_invoice", has_charges=True)
    assert "23,961.00" in e.value.msg                  # the user sees why


def test_mode_without_charges_record_refuses_charges(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, _cal(item_invoice={"passed": True, "gst_status": GST_OK}))
    assert _code("item_invoice", True) == "CHARGES_NOT_CALIBRATED"


def test_charges_pass_only_when_recorded_passed(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, _cal(item_invoice={"passed": True, "charges": {"passed": True},
                                                     "gst_status": GST_OK}))
    assert check_mode_calibrated(HOST, PORT, "item_invoice", has_charges=True)


def test_mode_missing_or_failed_refuses(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, _cal(item_invoice={"passed": False, "missing": ["6"]}))
    assert _code("item_invoice", False) == "MODE_NOT_CALIBRATED"
    _write(tmp_path, monkeypatch, _cal())
    assert _code("item_invoice", False) == "MODE_NOT_CALIBRATED"
    assert _code("receipt_note", False) == "UNKNOWN_MODE"


def test_old_file_without_modes_is_refused_gst_status_unproven(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, {"passed": True, "tally_host": HOST, "tally_port": PORT})
    assert _code("accounting_invoice", False) == "GST_STATUS_NOT_CALIBRATED"
    assert _code("item_invoice", False) == "MODE_NOT_CALIBRATED"


def test_mode_with_uncertain_gst_status_is_blocked(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, _cal(accounting_invoice={"passed": True, "gst_status": ACCOUNTING_GST_FINDING},
                                       item_invoice={"passed": True, "gst_status": GST_OK}))
    with pytest.raises(CalibrationGateError) as e:
        check_mode_calibrated(HOST, PORT, "accounting_invoice", has_charges=False)
    assert e.value.code == "GST_STATUS_NOT_CALIBRATED" and "Uncertain" in e.value.msg.replace("UNCERTAIN", "Uncertain")
    assert check_mode_calibrated(HOST, PORT, "item_invoice", has_charges=False)


def test_gst_status_problem():
    assert gst_status_problem({"gst_status": {"included": "Yes", "uncertain": "No"}}) is None
    assert gst_status_problem({"gst_status": {"included": "No", "uncertain": "Yes"}}) == "GST_STATUS_UNCERTAIN"
    assert gst_status_problem({"gst_status": {"included": "Yes", "uncertain": "Yes"}}) == "GST_STATUS_UNCERTAIN"
    assert gst_status_problem({"gst_status": {"included": "No", "uncertain": "No"}}) == "GST_STATUS_NOT_INCLUDED"
    assert gst_status_problem({"gst_status": {"included": "", "uncertain": ""}}) == "GST_STATUS_MISSING"
    assert gst_status_problem({}) == "GST_STATUS_MISSING"
    outside = {"gst_status": {"included": "No", "uncertain": "No", "excluded": "No", "applicable": ""}}
    assert gst_status_problem(outside) == "GST_STATUS_NOT_APPLICABLE"            # CAL-ACC/006
    ok = {"gst_status": {"included": "Yes", "uncertain": "No", "excluded": "No", "applicable": "Yes"}}
    assert gst_status_problem(ok) is None
