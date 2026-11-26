import json
from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest

from tests.conftest import bill
from tia import cli, report
from tia import validate as V
from tia.state import State

TODAY = date(2026, 11, 24)


def session(sid, bills):
    st = State(sid)
    st.import_extraction(bills, {"pages": len(bills), "offline": False})
    V.run_session(st, today=TODAY)
    return st


def sheet_rows(ws):
    rows = list(ws.iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


@pytest.fixture
def worked(locked):
    """A session with every kind of outcome: approved after an edit and an accepted AI reading,
    an overridden block, a rejection, a skipped duplicate, a bill still blocked, scan text that
    looks like a formula."""
    sid, *_ = locked
    bills = [
        bill(1, total="5030.00"),                                          # wrong total, fixed by AI reading
        bill(2, buyer={"gstin": "08CRLCA7343Q1ZX", "name": "Demo Minerals"}),  # BUYER_NOT_FIRM, overridden
        bill(3),                                                           # rejected
        bill(4, invoice_no="GST/1301", duplicate_of="S-001",
             flags=[{"code": "DUPLICATE", "severity": "block", "msg": "same as S-001"}]),
        bill(5, invoice_no=None, seller={"name": "=HYPERLINK(\"http://x\",\"y\")\x07", "gstin": "08NWKFT4719H1Z9"}),
    ]
    st = session(sid, bills)
    s = st.suggest("S-001", "total", "5024.00", "printed total 5,024.00, read from the scan", source="agent_vision")
    st.decide_suggestion(s["suggestion"], st.bill("S-001")["rev"], accept=True, actor="user")
    st.edit("S-001", st.bill("S-001")["rev"], "buyer.name", "Demo Minerals", actor="user", note="typed")
    for p in st.suggestions(status="pending"):
        st.decide_suggestion(p["id"], st.bill(p["bill_id"])["rev"], accept=False, actor="user")
    st.approve("S-001", st.bill("S-001")["rev"], actor="user", note="checked against the scan")
    st.override("S-002", st.bill("S-002")["rev"], "BUYER_NOT_FIRM", actor="user", note="branch bill, credit there")
    st.reject("S-003", st.bill("S-003")["rev"], actor="user", note="not our bill")
    yield sid, st
    st.close()


def test_report_sheets_values_and_audit_log(worked, tmp_path, capsys):
    sid, st = worked
    v0, n_events = st.version(), len(st.events(limit=10 ** 6))
    assert cli.main(["report", "--session", sid, "--out", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["by_status"]["approved"] == 1 and out["by_status"]["skipped"] == 1
    assert (st.version(), len(st.events(limit=10 ** 6))) == (v0, n_events)  # read-only

    wb = openpyxl.load_workbook(out["xlsx"])
    assert wb.sheetnames == ["Summary", "Invoices", "Line Items", "Changes", "Overrides", "Firm Profile"]
    inv = {r["Bill"]: r for r in sheet_rows(wb["Invoices"])}
    assert [inv[b]["Status"] for b in sorted(inv)] == ["approved", "review", "rejected", "skipped", "review"]
    a = inv["S-001"]
    assert a["Total"] == 5024 and a["Taxable"] == 4258 and a["Round off"] == pytest.approx(-0.44)
    assert isinstance(a["Invoice date"], datetime) and a["Invoice date"].date() == date(2026, 10, 12)
    assert a["Changed in review"] == "buyer.name, total" and a["Review note"] == "checked against the scan"
    assert a["Approved at"] and a["Posted to Tally"] == "not posted" and a["FC Buyer GSTIN"] == "✓"
    assert inv["S-002"]["Overridden"] == "BUYER_NOT_FIRM" and inv["S-002"]["FC Buyer GSTIN"] == "✗"
    assert "BUYER_NOT_FIRM" not in (inv["S-002"]["Blockers (open)"] or "")
    assert inv["S-003"]["Review note"] == "not our bill"
    assert inv["S-004"]["Duplicate of"] == "S-001"
    assert "MISSING_INVOICE_NO" in inv["S-005"]["Blockers (open)"] and inv["S-005"]["Triage"] == "blocked"

    ws = wb["Invoices"]
    hdr = [c.value for c in ws[1]]
    col = {h: i + 1 for i, h in enumerate(hdr)}
    r1 = 2  # S-001
    assert ws.cell(r1, col["Total"]).number_format == "#,##0.00"
    assert ws.cell(r1, col["Invoice date"]).number_format == "DD-MM-YYYY"
    evil = next(r for r in range(2, ws.max_row + 1) if ws.cell(r, 1).value == "S-005")
    c = ws.cell(evil, col["Seller name"])
    assert c.data_type == "s" and c.value == '=HYPERLINK("http://x","y")'  # text, not a formula; \x07 stripped

    ch = sheet_rows(wb["Changes"])
    assert [(r["Field"], r["Old value"], r["New value"]) for r in ch] == \
        [("total", "5030.00", "5024.00"), ("buyer.name", "Demo Minerals", "Demo Minerals")]
    assert ch[0]["How"].startswith("accepted AI scan reading #") and "read from the scan" in ch[0]["Reason / note"]
    assert ch[1]["How"] == "typed in the dashboard"

    ov = sheet_rows(wb["Overrides"])
    assert len(ov) == 1 and ov[0]["Flag"] == "BUYER_NOT_FIRM" and ov[0]["Severity"] == "block"
    assert ov[0]["Why overridden (user's note)"] == "branch bill, credit there" and ov[0]["By"] == "user"

    fp = {r["Field"]: r["Value"] for r in sheet_rows(wb["Firm Profile"])}
    assert fp["gstin"] == "08WKTPB2389Q1ZN" and fp["profile hash (in every log line)"] == st.profile_hash

    items = sheet_rows(wb["Line Items"])
    assert items[0]["Bill"] == "S-001" and items[0]["Taxable"] == 4258

    summ = dict(r for r in wb["Summary"].iter_rows(values_only=True))
    assert summ["Company"] == "Demo Minerals" and summ["  approved"] == 1 and summ["Total of approved bills"] == 5024
    assert summ["Skipped (duplicates)"] == "S-004 = S-001" and summ["Rejected"] == "S-003"

    lines = [json.loads(x) for x in open(out["audit_log"], encoding="utf-8")]
    assert len(lines) == n_events and all(x["profile_hash"] == st.profile_hash for x in lines)
    assert {"approved", "override", "rejected", "suggestion_accepted", "edited"} <= {x["action"] for x in lines}


def test_report_refuses_floats():
    with pytest.raises(report.ReportError):
        report._cell_value(26568.0)
    assert report._cell_value(Decimal("1.50")) == Decimal("1.50")
    assert report.amount("26,568.00") == Decimal("26568.00")
    with pytest.raises(Exception):
        report.amount_q(29.52)


def test_report_needs_a_locked_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    assert cli.main(["report", "--session", "NOPE"]) != 0
    assert json.loads(capsys.readouterr().out)["code"] == "SESSION_NOT_LOCKED"
