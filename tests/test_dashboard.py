"""Dashboard over real HTTP: security, approve flow, live version, help, post dry run, ledgers."""
import json
import threading
import urllib.error
import urllib.request

import cv2
import numpy as np
import pytest

from tests.conftest import bill
from tests.test_posting import _calibrate, _setup
from tia import ledgermap, posting
from tia.dashboard.server import make_server, url_of
from tia.session import session_dir
from tia.state import State

DUP = {"code": "DUPLICATE", "severity": "block", "msg": "duplicate of S-001 (same IRN)"}


@pytest.fixture
def dash(locked):
    sid, fake, home = locked
    _setup(fake)
    _calibrate(fake.port)
    with State(sid) as st:
        posting.refresh_lists(st)
        st.import_extraction([bill(1, irn="ab" * 32), bill(2), bill(3, irn="ab" * 32, duplicate_of="S-001", flags=[DUP])],
                             {"pages": 3})
    pdir = session_dir(sid) / "pages"
    pdir.mkdir(parents=True, exist_ok=True)
    ok, png = cv2.imencode(".png", np.full((20, 20, 3), 255, np.uint8))
    (pdir / "p0001.png").write_bytes(png.tobytes())
    httpd = make_server(sid, 0, token="tok123")
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    port = httpd.server_address[1]
    yield Client(port), fake, sid
    httpd.shutdown()
    httpd.server_close()


class Client:
    def __init__(self, port):
        self.port = port
        self.base = f"http://127.0.0.1:{port}"

    def req(self, path, body=None, *, token="tok123", click=True, origin=None, host=None, site="same-origin"):
        h = {}
        if token:
            h["X-TIA-Token"] = token
        if host:
            h["Host"] = host
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
            h["Origin"] = origin or self.base
            h["Sec-Fetch-Site"] = site
            if click:
                h["X-TIA-Click"] = "1"
        r = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                ct = resp.headers.get("Content-Type", "")
                raw = resp.read()
                return resp.status, (json.loads(raw) if "json" in ct else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


def approve(c, bid, rev, note=None):
    """What the page does: approve with the digest of the Tally side it showed."""
    d = c.req(f"/api/bill/{bid}")[1]["tally"]["digest"]
    return c.req(f"/api/bill/{bid}/approve", {"rev": rev, "note": note, "side_digest": d})


def test_security(dash):
    c, *_ = dash
    assert c.req("/api/state", token=None)[0] == 401
    assert c.req("/api/state", token="wrong")[0] == 401
    assert c.req("/?t=wrong", token=None)[0] == 401
    st, body = c.req("/?t=tok123", token=None)
    assert st == 200 and b"/static/app.js" in body
    assert c.req("/api/state", host="evil.example:80")[1]["code"] == "BAD_HOST"  # DNS rebinding
    # writes must come from a click on the page itself
    assert c.req("/api/bill/S-001/approve", {"rev": 1}, click=False)[1]["code"] == "NOT_A_CLICK"
    assert c.req("/api/bill/S-001/approve", {"rev": 1}, origin="http://evil.example")[1]["code"] == "NOT_A_CLICK"
    assert c.req("/api/bill/S-001/approve", {"rev": 1}, site="cross-site")[1]["code"] == "NOT_A_CLICK"
    assert c.req("/static/../server.py")[0] == 404
    assert c.req("/page/p0001.png")[0] == 200 and c.req("/page/p0009.png")[0] == 404
    assert make_server.__module__  # bound to loopback only:
    assert url_of.__name__


def test_binds_loopback_only(locked):
    sid, *_ = locked
    State(sid).close()
    httpd = make_server(sid)
    try:
        assert httpd.server_address[0] == "127.0.0.1"
        assert url_of(httpd).startswith(f"http://127.0.0.1:{httpd.server_address[1]}/?t=")
        assert len(url_of(httpd).split("t=")[1]) >= 30
    finally:
        httpd.server_close()


def test_state_and_approve_flow(dash):
    c, _fake, sid = dash
    st, s = c.req("/api/state")
    assert s["overview"]["bills"] == 3 and s["firm"]["locked"]
    assert [g["kind"] for g in s["duplicates"]] == ["in_batch"] and s["duplicates"][0]["bills"] == ["S-001", "S-003"]
    v0 = c.req("/api/version")[1]["version"]
    # the AI suggests from its side; version moves so the page refreshes
    with State(sid) as stt:
        stt.suggest("S-001", "total", "5024.00", "QR total confirms the printed figure")
    assert c.req("/api/version")[1]["version"] > v0
    st, r = approve(c, "S-001", 1)
    assert st == 409 and r["code"] == "PENDING_SUGGESTIONS"
    sug = c.req("/api/bill/S-001")[1]["bill"]["suggestions"][0]
    assert c.req(f"/api/suggestion/{sug['id']}", {"rev": 1, "accept": True})[0] == 200
    st, r = approve(c, "S-001", 1)
    assert r["code"] == "STALE_BILL"  # accepting changed the bill (rev 2)
    assert c.req("/api/bill/S-001/approve", {"rev": 2, "side_digest": "old"})[1]["code"] == "TALLY_SIDE_CHANGED"
    st, r = approve(c, "S-001", 2, "ok")
    assert st == 200 and r["status"] == "approved"
    with State(sid) as stt:
        ev = [e for e in stt.events() if e["action"] == "approved"][0]
        assert ev["actor"] == "user" and ev["payload"]["via"] == "dashboard"
    # duplicate: blocked until overridden with a note
    assert c.req("/api/bill/S-003/override", {"rev": 1, "code": "DUPLICATE", "note": ""})[1]["code"] == "NOTE_REQUIRED"
    assert c.req("/api/bill/S-003/override", {"rev": 1, "code": "DUPLICATE", "note": "two deliveries"})[0] == 200
    assert c.req("/api/bill/S-002/edit", {"rev": 1, "field": "total", "value": 5024.5})[1]["code"] == "BAD_VALUE"
    assert c.req("/api/bill/S-002/edit", {"rev": 1, "field": "total", "value": "5024.50"})[0] == 200
    assert c.req("/api/bill/S-002/reject", {"rev": 2, "note": "not ours"})[1]["status"] == "rejected"
    assert c.req("/api/bill/S-002/reopen", {})[1]["status"] == "review"


def test_bill_detail_tally_side(dash):
    c, *_ = dash
    t = c.req("/api/bill/S-002")[1]["tally"]
    s = t["side"]
    assert s["mode"] == "accounting_invoice" and s["party_ledger"] == "Nova Electric Stores"
    assert s["tax_ledgers"] == {"CGST": "Input CGST", "SGST/UTGST": "Input SGST"}
    assert t["sources"]["party_ledger"] == "auto"
    assert t["info"]["Nova Electric Stores"]["gstin"] == "08NWKFT4719H1Z9"
    assert t["info"]["Input CGST"]["duty_head"] == "CGST"
    assert c.req("/api/bill/NOPE")[1]["code"] == "NO_SUCH_BILL"


def test_tally_side_edit_warnings_and_blocked_approval(dash):
    c, *_ = dash
    r = c.req("/api/bill/S-002/edit", {"rev": 1, "field": "tally.purchase_ledger", "value": "Plain Expenses"})[1]
    t = c.req("/api/bill/S-002")[1]
    assert t["bill"]["field_sources"]["tally.purchase_ledger"] == "user"
    assert t["bill"]["original_values"]["tally.purchase_ledger"] == {"value": None, "source": "extracted"}
    codes = [w["code"] for w in t["tally"]["warnings"]]
    assert "LEDGER_GST_NOT_APPLICABLE" in codes
    st, r = approve(c, "S-002", r["rev"])
    assert r["code"] == "TALLY_SIDE_BLOCKED"
    rev = t["bill"]["rev"]
    c.req("/api/bill/S-002/edit", {"rev": rev, "field": "tally.party_ledger", "value": "Input CGST"})
    codes = [w["code"] for w in c.req("/api/bill/S-002")[1]["tally"]["warnings"]]
    assert "PARTY_GSTIN_MISMATCH" in codes and "WRONG_GROUP" in codes


def test_original_value_kept_on_edit(dash):
    c, *_ = dash
    c.req("/api/bill/S-002/edit", {"rev": 1, "field": "total", "value": "5024.50"})
    c.req("/api/bill/S-002/edit", {"rev": 2, "field": "total", "value": "5024.00"})
    b = c.req("/api/bill/S-002")[1]["bill"]
    assert b["original_values"]["total"] == {"value": "5024.00", "source": "ocr"}
    assert b["field_sources"]["total"] == "user"


def test_help_and_events(dash):
    c, _fake, sid = dash
    st, r = c.req("/api/help", {"bill_id": "S-003", "context": {"code": "DUPLICATE", "msg": "dup"}})
    assert st == 200 and "DUPLICATE" in r["message"] and "S-003" in r["message"] and f"#{r['event_id']}" in r["message"]
    ev = c.req("/api/events?since=0")[1]["events"]
    assert ev[-1]["action"] == "help_requested" and ev[-1]["actor"] == "user"
    with State(sid) as stt:
        assert stt.summary()["open_help_requests"][-1]["payload"]["code"] == "DUPLICATE"


def test_ready_to_post_is_read_only(dash):
    c, _fake, sid = dash
    approve(c, "S-002", 1, "fine")
    p = c.req("/api/ready")[1]
    assert p["count"] == 1 and p["company"] == "Demo Minerals" and p["total"] == "5024.00"
    assert p["by_mode"] == {"accounting_invoice": 1, "item_invoice": 0} and "chat" in p["how"]
    # review only: no post / run / check actions on the dashboard
    for path in ("/api/post/confirm", "/api/check/firm", "/api/check/ledgers"):
        assert c.req(path, {})[1]["code"] == "NOT_FOUND"
    # a bill changed after approval drops out until re-approved
    with State(sid) as st:
        row = st.db.execute("SELECT data FROM bills WHERE id='S-002'").fetchone()
        d = json.loads(row["data"])
        d["invoice_no"] = "X"
        st.db.execute("UPDATE bills SET data=? WHERE id='S-002'", (json.dumps(d),))
    p = c.req("/api/ready")[1]
    assert p["count"] == 0 and p["bills"][0]["problem"]["code"] == "EDITED_AFTER_APPROVAL"


def test_search_refetches_once_then_says_missing(dash):
    c, fake, _ = dash
    r = c.req("/api/search?kind=ledger&q=nova")[1]
    assert [x["name"] for x in r["results"]] == ["Nova Electric Stores"] and not r["refetched"]
    assert r["results"][0]["info"]["group"] == "Sundry Creditors"
    fake.ledgers["Freight Charges"] = {"parent": "Direct Expenses"}
    r = c.req("/api/search?kind=ledger&q=freight&refetch=1")[1]
    assert r["refetched"] and r["results"][0]["name"] == "Freight Charges"
    r = c.req("/api/search?kind=ledger&q=zzz&refetch=1")[1]
    assert r["results"] == [] and r["missing"].startswith("Not in Tally: will be created")
    r = c.req("/api/search?kind=stock&q=zzz&refetch=1")[1]
    assert "never creates stock items" in r["missing"]


# ---------------------------------------------------------------- ledger mapping (pure)

LEDGERS = {
    "Nova Electric Stores": {"parent": "Sundry Creditors", "gstin": "08NWKFT4719H1Z9", "gst_state": "Rajasthan"},
    "Calib Interstate Traders": {"parent": "Sundry Creditors", "gstin": "27AAFCT1234K1ZB", "gst_state": "Rajasthan"},
    "Kestrel Chemicals Pvt Ltd": {"parent": "Sundry Creditors", "gstin": ""},
    "Purchase @18% Local": {"parent": "Purchase Accounts"},
    "Purchase @5% Local": {"parent": "Purchase Accounts"},
    "Purchase @5% Interstate": {"parent": "Purchase Accounts"},
    "Input CGST": {"parent": "Duties & Taxes", "duty_head": "CGST"},
    "Input SGST": {"parent": "Duties & Taxes", "duty_head": "SGST/UTGST"},
    "Input IGST": {"parent": "Duties & Taxes", "duty_head": "IGST"},
    "Round Off": {"parent": "Indirect Expenses"},
}
FIRM = {"state_code": "08", "round_off_ledger": "Round Off", "default_purchase_voucher_type": "Purchase"}


def test_party_match_rules():
    assert ledgermap.party_match({"gstin": "08NWKFT4719H1Z9"}, LEDGERS)["status"] == "exists"
    m = ledgermap.party_match({"gstin": "27AAFCT1234K1ZB"}, LEDGERS)
    assert m["state_ok"] is False and m["gstin_state"] == "Maharashtra"  # ledger state ≠ GSTIN state
    m = ledgermap.party_match({"gstin": "08CRLCA7343Q1ZX", "name": "KESTREL CHEMICALS PRIVATE LIMITED"}, LEDGERS)
    assert m["status"] == "name_only" and "blank" in m["msg"]  # never used automatically
    assert ledgermap.party_match({"gstin": "08WKTPB2389Q1ZN", "name": "New Co"}, LEDGERS)["status"] == "create"


def test_mapping_and_purchase_by_rate():
    bills = [bill(1), bill(2, seller={"name": "Calib", "gstin": "27AAFCT1234K1ZB"},
                         items=[{"gst_rate": "5"}], cgst="0.00", sgst="0.00", igst="212.90"),
             bill(3, status="skipped")]
    for b in bills:
        b.setdefault("status", "review")
    m = ledgermap.mapping(bills, LEDGERS, FIRM)
    assert len(m["sellers"]) == 2 and m["tax"]["CGST"]["status"] == "ok" and m["tax"]["Cess"]["status"] == "missing"
    inter = next(r for r in m["sellers"] if r["supply"] == "interstate")
    assert inter["purchase"][0]["ledger"] == "Purchase @5% Interstate"
    local = next(r for r in m["sellers"] if r["supply"] == "local")
    assert local["purchase"][0]["ledger"] == "Purchase @18% Local"
    assert ledgermap.mapping(bills, None, FIRM)["sellers"][0]["party"]["status"] == "not_checked"


def test_will_post_as_problems():
    w = ledgermap.will_post_as(bill(1, igst="766.44", cgst="0.00", sgst="0.00", round_off="-0.44"), LEDGERS, FIRM)
    assert w["balanced"] and any("IGST on a local purchase" in p for p in w["problems"])
    w = ledgermap.will_post_as(bill(1, total="5030.00"), LEDGERS, FIRM)
    assert not w["balanced"] and any("UNBALANCED by 6.00" in p for p in w["problems"])
    w = ledgermap.will_post_as(bill(1, items=[{"gst_rate": "5"}, {"gst_rate": "18"}]), LEDGERS, FIRM)
    assert any("several GST rates" in p for p in w["problems"])


def test_not_stock_answer_is_a_click_and_saved_per_supplier(dash):
    from tia import mapping
    from tia.session import require_locked, value
    c, fake, sid = dash
    assert c.req("/api/bill/S-002/not_stock", {"confirm": True}, click=False)[0] == 403    # never without a click
    st, r = c.req("/api/bill/S-002/not_stock", {"confirm": True})
    assert st == 200 and r["stock_treatment"]["value"] == "not_stock"
    guid = value(require_locked(sid)[0], "company_guid")
    assert mapping.stock_treatment(guid, "08NWKFT4719H1Z9")["bill"] == "S-002"
    st, r = c.req("/api/bill/S-002/not_stock", {"confirm": False})
    assert st == 200 and mapping.stock_treatment(guid, "08NWKFT4719H1Z9") is None
