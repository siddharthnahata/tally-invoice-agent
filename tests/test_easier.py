"""v0.4.1 "make it easier, no safety loss": copy-company, auto-picked company + one-sentence start, "Approve all N
clean bills", one yes for ledgers on the TRIAL COPY, plain-language errors, the TallyPrime release."""
import json
import os
import re
from pathlib import Path

import pytest

from tests.conftest import bill
from tests.test_posting import _approve, _load, _setup, fresh_backup
from tests.test_trials import _backup_and_restore
from tia import copycompany as CC
from tia import messages, posting, setup as SU, start as ST
from tia import trials as TR
from tia.cli import main
from tia.dashboard import server as D
from tia.session import require_locked, session_dir, state_dir, value
from tia.state import State
from tia.tally import profile as PF
from tia.tally.export import TallySession

CO = "Demo Minerals"
WIN = pytest.mark.skipif(os.name != "nt", reason="the in-use probe is Windows-only")


def _guid(s):
    return value(require_locked(s)[0], "company_guid")


# ------------------------------------------------------------------------------------------- f. plain messages

def test_every_code_in_tia_has_a_plain_sentence_and_fix_steps():
    codes = set()
    for p in (Path(__file__).resolve().parents[1] / "tia").rglob("*.py"):
        codes |= set(re.findall(r'"([A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+)"', p.read_text("utf-8")))
    missing = sorted(codes - set(messages.M) - messages.NOT_CODES)
    assert not missing, f"add a plain sentence + fix steps to tia/messages.py for: {missing}"
    for code, (say, fix) in messages.M.items():
        assert say.endswith((".", "?")) and code not in say, code         # no codes in the sentence itself
        assert fix and all(x.strip() for x in fix), code


def test_cli_failures_carry_the_plain_sentence_and_steps(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    assert main(["setup", "privacy"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == "CONFIRM_REQUIRED" and out["say"] == "This needs your yes first." and out["fix"]
    e = messages.explain("SOMETHING_NEW", "the thing broke")
    assert e["say"] == "The thing broke." and e["fix"]


# ------------------------------------------------------------------------------------------- 2. Tally release

def test_release_is_read_from_tally_and_shown_with_the_file_version(locked):
    s, fake, home = locked
    status, detail, extra = SU.check_tally(port=fake.port)
    assert "release not reported by Tally" in detail and "tally.exe file version 1.1.7.0" in detail
    PF._release_cache.clear()
    fake.release = "TallyPrime Release 6.0"
    status, detail, extra = SU.check_tally(port=fake.port)
    assert "TallyPrime Release 6.0 (tally.exe file version 1.1.7.0)" in detail
    assert SU.load()["tally_versions"][-1]["release"] == "TallyPrime Release 6.0"
    assert extra["version_notice"] is None                     # proven release unknown: the file versions agree
    assert "9.9" in PF.version_notice({"exe_version": "9.9.0.0", "release": "TallyPrime Release 7.0"})


# ------------------------------------------------------------------------------------------- a. copy-company

@pytest.fixture
def tally_data(locked, monkeypatch):
    """A fake TallyPrime install: tally.ini -> data folder with the live company (by GUID) and another one."""
    s, fake, home = locked
    fresh_backup(s)                                            # setup step 4: tia saw the company open
    tp = home / "TallyPrime"
    data = home / "TallyData"
    tp.mkdir()
    (tp / "tally.ini").write_text("[TALLY]\n;;Specify location of Data files\n;Data=C:\\old\nData=" + str(data)
                                  + "\nServerPort=9000\n", encoding="utf-8")
    monkeypatch.setattr(PF, "read_tally_version", lambda: {"path": str(tp / "tally.exe"), "exe_version": "1.1.7.0",
                                                           "product": "TallyPrime", "file": "tally.exe"})
    live = data / "100001"
    live.mkdir(parents=True)
    (live / "Company.1800").write_bytes(b"\x00hdr" + _guid(s).encode("utf-16-le") + b"\x00")
    (live / "TranMgr.1800").write_bytes(os.urandom(4096))
    other = data / "100000"
    other.mkdir()
    (other / "Company.1800").write_bytes("00000000-1111-2222-3333-444444444444".encode("utf-16-le"))
    return s, fake, home, data, live


def test_copy_company_refuses_a_loaded_company_then_copies_the_shut_one(tally_data):
    s, fake, home, data, live = tally_data
    ts = TallySession(port=fake.port, timeout=5)
    with pytest.raises(SU.SetupError) as e:
        CC.copy(CO, ts=ts)
    assert e.value.code == "COMPANY_IS_LOADED" and "Alt+K" in messages.explain(e.value.code)["fix"][0]
    with pytest.raises(SU.SetupError) as e:
        CC.copy("Never Seen Co", ts=ts)
    assert e.value.code == "COMPANY_GUID_UNKNOWN"
    live_co = fake.companies.pop()                             # the user shuts it (Tally keeps running)
    with pytest.raises(SU.SetupError) as e:
        CC.copy(CO, ts=ts, to=str(data / "copy"))
    assert e.value.code == "COPY_FOLDER_NOT_SEPARATE"
    before = {p.name: p.read_bytes() for p in live.iterdir()}
    r = CC.copy(CO, ts=ts)
    dest = Path(r["copied_to"])
    assert dest.parent == home / "trial_copies" and (dest / "100001" / "TranMgr.1800").read_bytes() == \
        before["TranMgr.1800"]
    assert {p.name: p.read_bytes() for p in live.iterdir()} == before          # live folder only read
    assert not (dest / "100000").exists()                                     # only this company's folder
    assert str(dest) in r["how_to_load"][2] and str(data.resolve()) in r["how_to_load"][3]
    rec = SU.restore_record(live_co["guid"])
    assert rec["method"] == "copy-company" and SU.load()["steps"]["restore_copy"]["status"] == "done"
    with pytest.raises(SU.SetupError) as e:
        CC.copy(CO, ts=ts, to=str(dest))
    assert e.value.code == "COPY_FOLDER_EXISTS"


@WIN
def test_copy_company_refuses_while_the_files_are_held_open(tally_data):
    s, fake, home, data, live = tally_data
    fake.companies.pop()
    ts = TallySession(port=fake.port, timeout=5)
    with open(live / "Company.1800", "rb"):                   # e.g. another TallyPrime has it loaded
        with pytest.raises(SU.SetupError) as e:
            CC.copy(CO, ts=ts)
    assert e.value.code == "COMPANY_IS_LOADED" and not (home / "trial_copies").exists()


@WIN
def test_marking_never_touches_the_live_folder_and_needs_a_yes(tally_data):
    s, fake, home, data, live = tally_data
    co = fake.companies.pop()
    ts = TallySession(port=fake.port, timeout=5)
    with pytest.raises(SU.SetupError) as e:
        CC.mark(CO, ts=ts, confirm=True)
    assert e.value.code == "RESTORE_NOT_RECORDED"
    r = CC.copy(CO, ts=ts)
    with pytest.raises(SU.SetupError) as e:
        CC.mark(CO, ts=ts, confirm=True)                       # nothing loaded yet
    assert e.value.code == "COPY_NOT_LOADED" and e.value.detail["how_to_load"]
    fake.companies.append(co)                                  # a company with this GUID is loaded...
    with open(live / "Company.1800", "rb"):                    # ...from the LIVE folder
        with pytest.raises(SU.SetupError) as e:
            CC.mark(CO, ts=ts, confirm=True)
    assert e.value.code == "COPY_IS_LIVE_FOLDER" and TR.MARKER not in fake.ledgers
    m = CC.mark(CO, ts=ts, confirm=False)                      # Windows cannot tell: the user checks the path
    assert not m["check"]["sure"] and r["copied_to"] in m["ask"] and TR.MARKER not in fake.ledgers
    with open(Path(r["company_folder"]) / "Company.1800", "rb"):   # Tally holds the copy's files
        m = CC.mark(CO, ts=ts, confirm=False)
        assert m["check"]["sure"] and "(yes/no)" in m["ask"]
        m = CC.mark(CO, ts=ts, confirm=True)
    assert m["created"] and SU.copy_record(co["guid"])["folder"] == r["copied_to"]
    assert TR.target(co["guid"], {"ledgers": fake.ledgers})["kind"] == "copy"


def test_tally_ini_data_line_skips_comments(tmp_path):
    ini = tmp_path / "tally.ini"
    ini.write_text(";Data=C:\\nope\nData = D:\\Tally Data \n", encoding="utf-8")
    assert CC.tally_ini_data(ini) == Path("D:\\Tally Data")


# ------------------------------------------------------------------------------------------- b + c. start

@pytest.fixture
def starter(locked, monkeypatch):
    s, fake, home = locked
    _setup(fake)
    batch = [bill(1), bill(2), bill(3, buyer={"name": "?", "gstin": None})]
    calls = []

    def fake_run(session, inputs, **kw):
        calls.append((session, kw.get("check_profile", True)))
        with State(session, check_profile=kw.get("check_profile", True)) as st:
            st.import_extraction([dict(b) for b in batch], {"inputs": inputs})
            if st.firm:
                from tia.validate import run_session
                run_session(st)
        (session_dir(session) / "ocr_cache").mkdir(exist_ok=True)
        return {"pages": 3, "invoices": 3, "triage": None}
    monkeypatch.setattr(ST, "extract_run", fake_run)
    folder = home / "scans"
    folder.mkdir()
    return fake, home, folder, batch, calls


def test_start_picks_the_company_by_buyer_gstin_and_asks_one_line(starter):
    fake, home, folder, batch, calls = starter
    ts = TallySession(port=fake.port, timeout=5)
    r = ST.begin([str(folder)], ts=ts, session="B1")
    assert r["status"] == "confirm" and calls == [("_start-B1", False)]
    line = r["confirm_line"]
    assert line.startswith("Company: Demo Minerals · GSTIN 08WKTPB2389Q1ZN (Rajasthan, Regular)")
    assert "2 of 3 bills addressed to it" in line and "1 of them without a readable buyer GSTIN" in line
    assert line.endswith("(yes/no)") and "\n" not in line
    assert not (session_dir("B1") / "session.json").exists()            # nothing locked before the yes
    c = ST.confirm("B1", ts=ts)
    assert c["company"] == CO and c["bills"] == 3 and calls[-1] == ("B1", True)
    assert any("tia dashboard --session B1" in x for x in c["ai_next"])
    assert not (state_dir() / "_start-B1").exists() and (session_dir("B1") / "ocr_cache").is_dir()
    with State("B1") as st:
        assert {e["profile_hash"] for e in st.events()} == {st.profile_hash}   # no "unlocked" events
        assert st.bills()[0].get("triage")                                     # validated after the lock


def test_start_asks_when_no_or_several_companies_match(starter):
    fake, home, folder, batch, calls = starter
    ts = TallySession(port=fake.port, timeout=5)
    for b in batch:
        b["buyer"] = {"name": "x", "gstin": "08VRMPK5307W1Z8"}
    r = ST.begin([str(folder)], ts=ts, session="B2")
    assert r["status"] == "choose_company" and r["code"] == "NO_COMPANY_MATCH" and "Which company" in r["ask"]
    r = ST.begin([], ts=ts, session="B2", company=CO)                    # the user named it; scans not re-read
    assert r["status"] == "confirm" and len(calls) == 1 and "0 of 3 bills" in r["confirm_line"]
    fake.companies.append({"name": "Second Co", "guid": "5a3e0c1d-0000-4000-8000-0000000000b2",
                           "gstin": "08VRMPK5307W1Z8", "state": "Rajasthan", "books_from": "20260401"})
    batch[0]["buyer"] = {"name": "x", "gstin": "08WKTPB2389Q1ZN"}
    r = ST.begin([str(folder)], ts=ts, session="B3")
    assert r["status"] == "choose_company" and r["code"] == "SEVERAL_COMPANIES_MATCH"
    assert [m["company"] for m in r["matches"]] == ["Second Co", CO]


# ------------------------------------------------------------------------------------------- d. approve all clean

@pytest.fixture
def clean(locked):
    s, fake, home = locked
    _setup(fake)
    with State(s) as st:
        posting.refresh_lists(st)
    _load(s, *[bill(i, triage="auto_ok") for i in (1, 2, 3)], bill(4, triage="needs_review"),
          bill(5, triage="auto_ok", flags=[{"code": "QR_UNREADABLE", "severity": "info", "msg": "x"}]))
    return s, fake


def _tally_ok(st, bid):
    return not D.tally_view(st, st.bill(bid))["warnings"]


def test_clean_bills_need_a_supplier_checked_on_its_own_first(clean):
    s, fake = clean
    with State(s) as st:
        assert _tally_ok(st, "S-001")
        c = D.clean_candidates(st)
        assert c["bills"] == [] and c["waiting"][0]["bills"] == ["S-001", "S-002", "S-003"]
        order = [b["id"] for b in sorted(st.bills(), key=D.review_order)]
        assert order[:2] == ["S-004", "S-005"]                      # flagged bills first
    _approve(s, "S-001")                                            # reviewed on its own (via dashboard)
    with State(s) as st:
        c = D.clean_candidates(st)
        assert [x["id"] for x in c["bills"]] == ["S-002", "S-003"] and c["total"] == "10048.00"
        stale = [dict(x) for x in c["bills"]]
        stale[0]["rev"] += 1
        with pytest.raises(Exception) as e:
            D.approve_clean(st, stale)
        assert e.value.code == "CLEAN_CHANGED" and st.bill("S-002")["status"] == "review"
        r = D.approve_clean(st, c["bills"])
        assert r["approved"] == ["S-002", "S-003"]
        ev = [e for e in st.events() if e["action"] == "approved"]
        assert [(e["bill_id"], e["actor"], e["payload"]["via"]) for e in ev] == [
            ("S-001", "user", "dashboard"), ("S-002", "user", "clean_all"), ("S-003", "user", "clean_all")]
        assert st.bill("S-004")["status"] == "review" and st.bill("S-005")["status"] == "review"
    from tia import mapping
    with pytest.raises(mapping.MappingError) as e:
        mapping.learn(s, "S-002")
    assert e.value.code == "NOT_REVIEWED_ALONE"
    assert mapping.learn(s, "S-001")["ok"]


# ------------------------------------------------------------------------------------------- e. ledgers on the copy

def test_on_the_trial_copy_ledgers_and_post_go_under_one_yes_but_not_on_live(locked):
    s, fake, home = locked
    _setup(fake)
    copy = _backup_and_restore(home, _guid(s))
    ts = TallySession(port=fake.port, timeout=5)
    TR.mark_copy(CO, str(copy), confirm=True, ts=ts)
    _load(s, bill(1))
    _approve(s, "S-001", purchase_ledger="Cables @18% Local")
    p = posting.plan(s)
    assert p["vouchers"][0]["code"] == "MASTERS_MISSING" and p["will_post"] == 0
    w = p["with_masters"]
    assert w["ledgers"] == ["Cables @18% Local"] and w["will_post"] == 1
    assert w["question"] == "Create these 1 ledger(s) in Demo Minerals (TRIAL COPY) and post 1 voucher(s) there? (yes/no)"
    r = posting.post(s, confirm=True, with_masters=True)
    assert r["masters"]["ok"] and "Cables @18% Local" in fake.ledgers
    assert r["posted"] == 1 and r["trial"]["status"] == "awaiting_user", r
    TR.confirm(s, "S-001", "5024.00")
    fake.ledgers.pop(TR.MARKER)                                     # the live company
    fake.ledgers.pop("Cables @18% Local")
    with pytest.raises(posting.PostError) as e:
        posting.post(s, confirm=True, with_masters=True)
    assert e.value.code == "MASTERS_SEPARATE_ON_LIVE"
    assert posting.plan(s)["with_masters"] is None
