"""`tia portal check` (gstp sidecar, faked), exact 2B matching, badges, `tia 2b unmatched/show`. Synthetic data."""
import json
from datetime import date, datetime

import pytest

from tests.conftest import bill
from tia import gstin as G
from tia import portal, validate
from tia.posting import bill_digest
from tia.state import State

FIRM = "08WKTPB2389Q1ZN"
SELLER = "08NWKFT4719H1Z9"
OTHER = "08AAKCS1234Q1Z" + G.check_char("08AAKCS1234Q1Z")
TODAY = date(2026, 11, 26)


def doc(no, value="5024.00", taxable="4258.00", cgst="383.22", sgst="383.22", gstin=SELLER, irn=None, **kw):
    return {"section": "b2b", "supplier_gstin": gstin, "supplier_name": "NOVA ELECTRIC STORES",
            "doc_type": "invoice", "doc_number": no, "doc_date": "2026-10-12", "doc_value": float(value),
            "taxable_value": float(taxable), "igst": 0, "cgst": float(cgst), "sgst": float(sgst), "cess": 0,
            "irn": irn, **kw}


def gstp_out(code=0, periods=None, gstins=None, logged=FIRM, logout=True, warnings=()):
    return {"schema": "gstp/1", "ok": code == 0, "exit_code": code, "message": None if code == 0 else "failed",
            "logged_in_gstin": logged, "started_at": "2026-11-26T10:00:00", "finished_at": "2026-11-26T10:02:00",
            "login": {"detected": True, "detected_by": None, "waited_seconds": 30}, "logout": {},
            "logout_confirmed": logout, "warnings": list(warnings),
            "gstr2b": periods or {}, "gstin": gstins or {}}


def period(status="ok", b2b=()):
    return {"status": status, "message": None, "summary_counts": {}, "fetched_counts": {}, "b2b": list(b2b),
            "b2ba": [], "cdnr": [], "cdnra": []}


def lookup(cls="active", status="ok", cxdt=None):
    return {"status": status, "details": None if status != "ok" else
            {"status_class": cls, "status": cls.title(), "cancellation_date": cxdt, "legal_name": "X"},
            "filing": [], "fetched_at": datetime.now().isoformat(timespec="seconds")}


class Runner:
    def __init__(self, out, rc=None):
        self.out, self.rc, self.calls = out, rc, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        f = cmd[cmd.index("--out") + 1]
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(self.out, fh)
        return type("P", (), {"returncode": self.out["exit_code"] if self.rc is None else self.rc})()


@pytest.fixture
def sess(locked, monkeypatch):
    s, fake, home = locked
    monkeypatch.setenv("TIA_GSTP", "gstp-fake")
    with State(s) as st:
        st.import_extraction([bill(1), bill(2), bill(3, seller={"name": "Other Co", "gstin": OTHER},
                                                         invoice_no="OC-9", invoice_date="2026-09-30")], {})
        validate.run_session(st, today=TODAY)          # as after `tia extract`
    return s


def test_periods_and_command(sess):
    with State(sess) as st:
        bills = st.bills()
    assert portal.periods_for(bills, TODAY) == ["092026", "102026", "112026"]   # earliest first, no future months
    r = Runner(gstp_out(periods={"102026": period(b2b=[doc("GST/1301")])}))
    portal.check(sess, runner=r, today=TODAY)
    cmd = r.calls[0]
    assert cmd[:2] == ["gstp-fake", "run"] and cmd[cmd.index("--expect-gstin") + 1] == FIRM
    assert cmd[cmd.index("--periods") + 1] == "092026,102026,112026"
    assert cmd[cmd.index("--lookup") + 1] == ",".join(sorted([SELLER, OTHER]))


def test_exact_match_badges_and_unmatched(sess):
    with State(sess) as st:
        before = {b["id"]: (b["rev"], bill_digest(b, {})) for b in st.bills()}
    out = gstp_out(periods={"092026": period(b2b=[doc("OC-9", gstin=OTHER, value="5025.50")]),
                            "102026": period(b2b=[doc(" gst/1301 ")]), "112026": period("not_generated")},
                   gstins={SELLER: lookup(), OTHER: lookup(status="error")})
    r = portal.check(sess, runner=Runner(out), today=TODAY)
    assert r["ok"] and r["applied"]["matched"] == 1 and r["applied"]["unmatched"] == 2
    with State(sess) as st:
        b1, b2, b3 = st.bill("S-001"), st.bill("S-002"), st.bill("S-003")
        assert [x["label"] for x in b1["portal_badges"]] == ["GSTIN active", "2B: Matched 10-2026"]
        assert b1["portal"]["2b"]["row"] == "102026/b2b/1"
        assert [x["label"] for x in b2["portal_badges"]][1] == "2B: not found yet (11-2026, 12-2026 not available)"
        # OC-9: total differs by ₹1.50 -> not an exact match; its lookup failed -> "couldn't check", never invalid
        assert [x["label"] for x in b3["portal_badges"]] == ["GSTIN: couldn't check", "2B: not found yet (11-2026 not available)"]
        assert "seller_status" not in b3
        # badges are information: no new revision, approval digest unchanged
        assert b1["rev"] == before["S-001"][0] and bill_digest(b1, {}) == before["S-001"][1]
        assert st.checks()["portal"]["ok"]
    u = portal.unmatched(sess)
    assert [x["bill"] for x in u["unmatched"]] == ["S-002", "S-003"]
    assert u["unmatched"][1]["same_supplier_rows_in_window"] == 1
    sh = portal.show(sess, OTHER)
    assert sh["rows"][0]["row"] == "092026/b2b/1" and sh["rows"][0]["doc_value"] == "5025.50"
    assert sh["rows"][0]["matched_bill"] is None and sh["bills"][0]["bill"] == "S-003"


def test_irn_match_ambiguity_and_amount_tolerance(sess):
    with State(sess) as st:
        b = st.bill("S-001")
        st.edit("S-001", b["rev"], "irn", "a" * 64, actor="user")
    out = gstp_out(periods={"102026": period(b2b=[doc("DIFFERENT-NO", irn="A" * 64, value="5024.90"),
                                                  doc("GST/1302"), doc("GST/1302")])})
    portal.check(sess, runner=Runner(out), today=TODAY)
    with State(sess) as st:
        assert st.bill("S-001")["portal"]["2b"]["status"] == "matched"          # IRN, within ₹1
        m2 = st.bill("S-002")["portal"]["2b"]
    assert m2["status"] == "unmatched" and m2["why"] == "2 or more 2B rows match exactly"


def test_cancelled_seller_blocks_and_revokes_approval(sess):
    with State(sess) as st:
        b = st.bill("S-001")
        st.approve("S-001", b["rev"], actor="user", tally={"mode": "accounting_invoice"})
    out = gstp_out(gstins={SELLER: lookup("cancelled", cxdt="2026-10-01")})
    r = portal.check(sess, runner=Runner(out), today=TODAY)
    assert r["applied"]["status_changed"] == 2
    with State(sess) as st:
        b = st.bill("S-001")
        assert b["status"] == "review" and "SELLER_GSTIN_CANCELLED" in [f["code"] for f in b["flags"]]
        assert b["portal_badges"][0] == {"label": "GSTIN cancelled 2026-10-01", "kind": "bad"}
        assert any(e["action"] == "approval_revoked" for e in st.events(bill_id="S-001"))
    # cached for 7 days: the next run does not look the seller up again, and the same status changes nothing
    run = Runner(gstp_out())
    r = portal.check(sess, runner=run, today=TODAY)
    assert "--lookup" not in run.calls[0][:run.calls[0].index("--out")] or OTHER in run.calls[0][-1]
    assert SELLER in r["from_cache"] and r["applied"]["status_changed"] == 0


@pytest.mark.parametrize("code,err", [(3, "PORTAL_WINDOW_CLOSED"), (4, "PORTAL_LOGIN_TIMEOUT"),
                                      (6, "PORTAL_SESSION_EXPIRED"), (7, "PORTAL_BLOCKED"), (8, "PORTAL_PARTIAL"),
                                      (1, "GSTP_ERROR")])
def test_exit_codes(sess, code, err):
    out = gstp_out(code, periods={"102026": period(b2b=[doc("GST/1301")])}, logout=False)
    r = portal.check(sess, runner=Runner(out), today=TODAY)
    assert not r["ok"] and r["code"] == err and r["exit_code"] == code
    assert portal.LOGOUT_WARNING in r["warnings"]
    with State(sess) as st:                      # fetched items with status ok are still used
        assert st.bill("S-001")["portal"]["2b"]["status"] == "matched"


def test_wrong_client_uses_nothing(sess):
    for out in (gstp_out(5, periods={"102026": period(b2b=[doc("GST/1301")])}),
                gstp_out(0, periods={"102026": period(b2b=[doc("GST/1301")])}, logged=OTHER)):
        r = portal.check(sess, runner=Runner(out), today=TODAY)
        assert r["code"] == "PORTAL_WRONG_CLIENT" and r["used"] == "nothing" and FIRM in r["error"]
        with State(sess) as st:
            assert "portal" not in st.bill("S-001")
    assert not portal.store_path(sess).exists()


def test_no_output_bad_schema_not_installed_and_purge(sess, monkeypatch):
    class Silent(Runner):
        def __call__(self, cmd, **kw):
            return type("P", (), {"returncode": 1})()
    with pytest.raises(portal.PortalError) as e:
        portal.check(sess, runner=Silent(None), today=TODAY)
    assert e.value.code == "GSTP_NO_OUTPUT"
    with pytest.raises(portal.PortalError) as e:
        portal.check(sess, runner=Runner(dict(gstp_out(), schema="gstp/9")), today=TODAY)
    assert e.value.code == "GSTP_BAD_OUTPUT"
    monkeypatch.delenv("TIA_GSTP")
    monkeypatch.setattr(portal.shutil, "which", lambda n: None)
    with pytest.raises(portal.PortalError) as e:
        portal.check(sess, today=TODAY)
    assert e.value.code == "GSTP_NOT_INSTALLED" and "Ask the user" in e.value.message
    monkeypatch.setenv("TIA_GSTP", "gstp-fake")
    portal.check(sess, runner=Runner(gstp_out(periods={"102026": period(b2b=[doc("GST/1301")])})), today=TODAY)
    assert portal.store_path(sess).exists()
    assert not list(portal.store_path(sess).parent.glob("gstp_*.json"))     # raw output not kept by default
    assert "2b.json" in portal.purge(sess)["deleted"] and not portal.store_path(sess).exists()
