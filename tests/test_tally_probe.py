import json

from tests.fake_tally import FakeTally
from tia import cli
from tia.tally.probe import month_window, previous_month, probe
from datetime import date


def test_probe_is_read_only_and_writes_findings(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:
        s = probe(tmp_path / "out", company="Demo Minerals", month="2026-10", port=fake.port, timeout=5)
        assert fake.imports == []
        assert all("<TALLYREQUEST>Export</TALLYREQUEST>" in r for r in fake.requests)
    assert s["ok"], s["error"]
    keys = {p["key"]: p for p in s["probes"]}
    assert keys["company_list"]["ok"] and keys["ledgers"]["ok"] and keys["voucher_types"]["ok"]
    assert keys["voucher_types"]["notes"]["purchase_types_by_parent"] == ["Purchase"]
    assert keys["registrations_taxunit"]["notes"]["gstin_paths"]  # GSTIN found on the TAXUNIT
    assert not keys["compute_version_sysinfo"]["ok"]               # unsupported formula recorded, not fatal
    findings = (tmp_path / "out" / "findings.md").read_text("utf-8")
    assert "| Loaded companies | `GUID` | yes |" in findings
    assert json.loads((tmp_path / "out" / "findings.json").read_text("utf-8"))["company"] == "Demo Minerals"


def test_probe_needs_company_when_several_loaded(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:
        fake.companies.append({"name": "Other", "guid": "x", "gstin": "08CRLCA7343Q1ZX",
                               "state": "Rajasthan", "books_from": "20260401"})
        rc = cli.main(["tally", "probe", "--out", str(tmp_path / "o"), "--port", str(fake.port)])
    out = json.loads(capsys.readouterr().out.strip())
    assert rc == 1 and out["code"] == "TALLY_PROBE_FAILED" and out["companies"] == ["Demo Minerals", "Other"]


def test_probe_reports_unreachable(tmp_path):
    s = probe(tmp_path, port=1, timeout=1)
    assert not s["ok"] and s["code"] == "TALLY_UNREACHABLE" and "9000" in s["hint"]


def test_month_helpers():
    assert previous_month(date(2026, 11, 24)) == "2026-10"
    assert previous_month(date(2026, 1, 5)) == "2025-12"
    assert month_window("2026-02") == ("20260201", "20260228")
    assert month_window("2026-12") == ("20261201", "20261231")
