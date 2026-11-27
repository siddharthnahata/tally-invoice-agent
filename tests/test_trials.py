"""Copy-first posting (v0.4): the restored copy is marked TRIAL COPY; the first bill of each posting mode is posted
there ALONE, read back, and checked by the user in the Day Book; live posting needs a fresh backup AND a passed
trial on the copy for every mode it posts. No test company, no hand-typed vouchers."""
import os
import time
from datetime import timedelta

import pytest

from tests.conftest import bill
from tests.test_posting import ITEM_BILL, _approve, _load, _setup
from tia import posting, setup as SU
from tia import trials as TR
from tia.session import require_locked, value
from tia.state import State
from tia.tally import profile as PF
from tia.tally.export import TallySession

CO = "Demo Minerals"


def _guid(s):
    return value(require_locked(s)[0], "company_guid")


def _backup_and_restore(home, guid):
    bk = home / "bk"
    bk.mkdir(exist_ok=True)
    (bk / "TBK10000.001").write_bytes(b"backup")
    SU.record_backup(CO, guid, str(bk))
    copy = home / "TrialCopy"
    (copy / "10000").mkdir(parents=True, exist_ok=True)
    (copy / "10000" / "Company.1800").write_bytes(b"restored")
    SU.record_restore(CO, str(copy), live_data=str(home / "TallyData"))
    return copy


@pytest.fixture
def copy_env(locked):
    """The restored copy of Demo Minerals, marked TRIAL COPY; three approved bills (2 accounting, 1 item+freight)."""
    s, fake, home = locked
    _setup(fake, inventory=True)
    copy = _backup_and_restore(home, _guid(s))
    ts = TallySession(port=fake.port, timeout=5)
    assert TR.mark_copy(CO, str(copy), confirm=True, ts=ts)["created"]
    _load(s, bill(1), bill(2), bill(3, **ITEM_BILL))
    for b in ("S-001", "S-002", "S-003"):
        _approve(s, b)
    return s, fake, home


# ------------------------------------------------------------------------------------------- setup: copy-first

def test_restore_must_go_into_a_separate_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with pytest.raises(SU.SetupError) as e:
        SU.record_restore("Real Co", str(tmp_path))
    assert e.value.code == "RESTORE_NEEDS_BACKUP"
    bk = tmp_path / "bk"
    bk.mkdir()
    (bk / "TBK1.001").write_bytes(b"x")
    SU.record_backup("Real Co", "g-real", str(bk))
    with pytest.raises(SU.SetupError) as e:
        SU.record_restore("Real Co", str(bk))                                   # into the backup folder
    assert e.value.code == "COPY_FOLDER_NOT_SEPARATE"
    live = tmp_path / "Data"
    (live / "copy").mkdir(parents=True)
    with pytest.raises(SU.SetupError) as e:
        SU.record_restore("Real Co", str(live / "copy"), live_data=str(live))    # inside the live data folder
    assert e.value.code == "COPY_FOLDER_NOT_SEPARATE"
    empty = tmp_path / "copy"
    empty.mkdir()
    with pytest.raises(SU.SetupError) as e:
        SU.record_restore("Real Co", str(empty), live_data=str(live))
    assert e.value.code == "RESTORE_NOT_TODAY"
    old = empty / "100000"
    old.mkdir()
    (old / "Company.1800").write_bytes(b"x")
    t = time.time() - 3 * 86400
    os.utime(old / "Company.1800", (t, t))
    with pytest.raises(SU.SetupError) as e:
        SU.record_restore("Real Co", str(empty), live_data=str(live))
    assert e.value.code == "RESTORE_NOT_TODAY"
    (old / "Tranmgr.1800").write_bytes(b"y")
    rec = SU.record_restore("Real Co", str(empty), live_data=str(live))
    assert rec["guid"] == "g-real" and SU.BY_ID["restore_copy"].id in SU.load()["steps"]


def test_marking_the_copy_needs_it_loaded_alone_in_the_recorded_folder_and_a_yes(locked):
    s, fake, home = locked
    ts = TallySession(port=fake.port, timeout=5)
    with pytest.raises(SU.SetupError) as e:
        TR.mark_copy(CO, str(home / "x"), confirm=True, ts=ts)
    assert e.value.code == "RESTORE_NOT_RECORDED"
    copy = _backup_and_restore(home, _guid(s))
    with pytest.raises(SU.SetupError) as e:
        TR.mark_copy(CO, str(home / "elsewhere"), confirm=True, ts=ts)
    assert e.value.code == "COPY_FOLDER_MISMATCH"
    r = TR.mark_copy(CO, str(copy), confirm=False, ts=ts)                     # dry run: shows, writes nothing
    assert "writes" in r and TR.MARKER not in fake.ledgers and r["marker"]["under"] == "Suspense A/c"
    fake.companies.append({"name": "Other Co", "guid": "ffff", "gstin": "08VRMPK5307W1Z8", "state": "Rajasthan",
                           "books_from": "20260401"})
    with pytest.raises(SU.SetupError) as e:
        TR.mark_copy(CO, str(copy), confirm=True, ts=ts)
    assert e.value.code == "OTHER_COMPANIES_LOADED" and TR.MARKER not in fake.ledgers
    fake.companies.pop()
    r = TR.mark_copy(CO, str(copy), confirm=True, ts=ts)
    assert r["created"] and fake.ledgers[TR.MARKER]["parent"] == "Suspense A/c"
    assert SU.copy_record(_guid(s))["folder"] == str(copy.resolve())
    assert SU.load()["steps"]["mark_copy"]["status"] == "done"


def test_target_is_the_copy_only_with_the_marker_and_the_record(copy_env):
    s, fake, home = copy_env
    guid = _guid(s)
    assert TR.target(guid, {"ledgers": fake.ledgers})["kind"] == "copy"
    assert TR.target(guid, {"ledgers": {}})["kind"] == "live"                 # the live company has no marker
    d = SU.load()
    d["copies"].pop(guid)
    SU.save(d)
    with pytest.raises(TR.TrialError) as e:
        TR.target(guid, {"ledgers": fake.ledgers})
    assert e.value.code == "COPY_NOT_RECORDED"


# ------------------------------------------------------------------------------------------- trial posts

def test_first_bill_of_each_mode_goes_alone_and_waits_for_the_users_day_book_check(copy_env):
    s, fake, home = copy_env
    p = posting.plan(s)
    assert p["target"]["kind"] == "copy" and p["backup"]["ok"]                 # a copy needs no backup
    assert p["trial"]["bill"] == "S-001" and p["will_post"] == 1
    assert {v["bill"]: v.get("held", False) for v in p["vouchers"]} == {"S-001": False, "S-002": True,
                                                                        "S-003": True}
    r = posting.post(s, confirm=True)
    assert r["posted"] == 1 and r["held"] == 2 and len(fake.vouchers) == 1, r
    assert r["trial"]["status"] == "awaiting_user" and "Day Book" in r["trial"]["ask_user"]
    assert "GST/1301" in r["trial"]["ask_user"] and "5024.00" in r["trial"]["ask_user"]
    with State(s) as st:
        b = st.bill("S-001")
    assert b["status"] == "approved" and b["copy_post"]["status"] == "posted"   # still approved: live comes later
    with pytest.raises(TR.TrialError) as e:                                     # nothing else until the user checks
        posting.post(s, confirm=True)
    assert e.value.code == "TRIAL_AWAITING_CONFIRMATION" and len(fake.vouchers) == 1
    with pytest.raises(TR.TrialError) as e:
        TR.confirm(s, "S-001", "5042.00")                                       # misread: look again
    assert e.value.code == "TRIAL_TOTAL_DIFFERS"
    assert TR.confirm(s, "S-001", "5024.00")["trial"]["status"] == "passed"
    # next: the item invoice with freight is a new mode -> its own trial, alone (S-002 waits)
    r = posting.post(s, confirm=True)
    assert r["trial"]["bill"] == "S-003" and r["trial"]["mode"] == "item_invoice_charges"
    assert r["results"]["S-002"]["status"] == "held" and r["results"]["S-003"]["readback"]["ok"], r
    assert TR.confirm(s, "S-003", "25684.00")["ok"]
    r = posting.post(s, confirm=True)                                           # all modes proven: the rest posts
    assert r["trial"] is None and r["results"]["S-002"]["status"] == "posted" and r["posted"] == 1
    st = TR.status(s)
    assert st["modes"]["accounting_invoice"]["status"] == "passed"
    assert st["modes"]["item_invoice"]["status"] == "not tried yet"
    with State(s) as stt:
        assert [e["actor"] for e in stt.events() if e["action"] == "trial_confirmed"] == ["ai", "ai"]


def test_live_needs_a_fresh_backup_and_a_passed_trial_per_mode_on_the_copy(copy_env):
    s, fake, home = copy_env
    posting.post(s, confirm=True)                                               # trial S-001 on the copy
    TR.confirm(s, "S-001", "5024.00")
    # the user now loads the LIVE company: no marker, and none of the copy's vouchers
    fake.ledgers.pop(TR.MARKER)
    fake.vouchers.clear()
    d = SU.load()
    d["backups"][_guid(s)]["recorded_at"] = SU._iso(SU._now() - timedelta(hours=25))
    SU.save(d)
    assert posting.plan(s)["target"]["kind"] == "live"
    with pytest.raises(SU.SetupError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "BACKUP_TOO_OLD" and not fake.vouchers
    bk = home / "bk"
    (bk / "TBK10000.002").write_bytes(b"today")
    SU.record_backup(CO, _guid(s), str(bk))
    r = posting.post(s, confirm=True)
    # accounting invoices passed their trial on the copy: both go live (the copy post of S-001 does not block it);
    # the item invoice with freight never had a trial on the copy: refused
    assert r["results"]["S-001"]["status"] == "posted" and r["results"]["S-002"]["status"] == "posted", r
    assert r["results"]["S-003"]["code"] == "TRIAL_ON_COPY_REQUIRED" and r["trial"] is None
    with State(s) as st:
        assert st.bill("S-001")["status"] == "posted" and st.bill("S-001")["copy_post"]["status"] == "posted"


def test_a_failed_trial_stops_every_post_until_the_user_decides(copy_env):
    s, fake, home = copy_env
    fake.gst_uncertain.add("GST/1301")                                          # Tally keeps it out of GST returns
    r = posting.post(s, confirm=True)
    assert not r["ok"] and r["trial"]["status"] == "failed" and "Uncertain" in r["trial"]["problems"]
    assert "nothing else posts" in r["trial"]["stop"]
    with pytest.raises(TR.TrialError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "TRIAL_FAILED" and len(fake.vouchers) == 1
    fake.ledgers.pop(TR.MARKER)                                                 # not on the live company either
    with pytest.raises(TR.TrialError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "TRIAL_FAILED"
    fake.ledgers[TR.MARKER] = {"parent": "Suspense A/c"}
    assert TR.reset(s, "accounting_invoice", confirm=False)["code"] == "CONFIRM_REQUIRED"
    assert TR.reset(s, "accounting_invoice", confirm=True)["ok"]
    fake.gst_uncertain.clear()
    r = posting.post(s, confirm=True)                                           # S-001 is in the copy already
    assert r["trial"]["bill"] == "S-002" and r["trial"]["status"] == "awaiting_user"


def test_the_user_can_fail_a_trial_from_the_day_book(copy_env):
    s, fake, home = copy_env
    posting.post(s, confirm=True)
    with pytest.raises(TR.TrialError):
        TR.fail(s, "S-001", " ")
    r = TR.fail(s, "S-001", "the party should be Nova Electric (Jaipur)")
    assert r["trial"]["status"] == "failed" and "Jaipur" in r["trial"]["reason"]
    with pytest.raises(TR.TrialError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "TRIAL_FAILED"


def test_copy_and_live_never_loaded_together(copy_env):
    s, fake, home = copy_env
    fake.companies.append(dict(fake.companies[0]))                             # same GUID loaded twice
    with pytest.raises(posting.PostError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "COPY_AND_LIVE_LOADED" and not fake.vouchers


# ------------------------------------------------------------------------------------------- built-in profile

def test_other_tally_version_is_a_notice_not_a_block(copy_env, monkeypatch):
    s, fake, home = copy_env
    assert posting.plan(s)["version_notice"] is None
    monkeypatch.setattr(PF, "read_tally_version", lambda: {"exe_version": "9.9.9.0", "product": "TallyPrime"})
    p = posting.plan(s)
    assert "9.9.9.0" in p["version_notice"] and PF.BUILTIN["proven_on"]["exe_version"] in p["version_notice"]
    assert "\n" not in p["version_notice"] and p["will_post"] == 1
    r = posting.post(s, confirm=True)
    assert r["posted"] == 1 and "9.9.9.0" in r["version_notice"]
    monkeypatch.setattr(PF, "read_tally_version", lambda: None)
    assert "could not read" in posting.plan(s)["version_notice"]


def test_setup_records_the_tally_version(locked, monkeypatch):
    s, fake, home = locked
    status, detail, extra = SU.check_tally(port=fake.port)
    assert status == "done" and extra["version_notice"] is None
    assert SU.load()["tally_versions"][-1]["exe_version"] == PF.BUILTIN["proven_on"]["exe_version"]
    monkeypatch.setattr(PF, "read_tally_version", lambda: {"exe_version": "7.0.0.1", "product": "TallyPrime"})
    status, detail, extra = SU.check_tally(port=fake.port)
    assert status == "done" and "7.0.0.1" in detail
    assert [v["exe_version"] for v in SU.load()["tally_versions"]][-2:] == [
        PF.BUILTIN["proven_on"]["exe_version"], "7.0.0.1"]


def test_accounting_invoice_with_charges_is_outside_the_profile():
    with pytest.raises(PF.CalibrationGateError) as e:
        PF.check_mode("accounting_invoice", has_charges=True)
    assert e.value.code == "CHARGES_NOT_CALIBRATED"
    assert PF.check_mode("item_invoice", has_charges=True)
