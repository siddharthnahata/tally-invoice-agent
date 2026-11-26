"""First-run checklist (`tia setup`, state/setup.json) and the backup gate for writes to a real company."""
import json
import os
import re
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

from tests.conftest import bill
from tests.test_posting import _approve, _calibrate, _load, _setup, fresh_backup
from tia import posting, setup as SU
from tia.cli import main
from tia.session import require_locked, state_dir, value

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    """Never touch the real state/ folder (the `locked` fixture sets the same TIA_HOME)."""
    monkeypatch.setenv("TIA_HOME", str(tmp_path))


@pytest.fixture
def ready_bill(locked):
    """One approved bill for Demo Minerals; calibration passed on ANOTHER (test) company; no backup recorded."""
    s, fake, home = locked
    _setup(fake)
    _calibrate(fake.port, backup=False)
    _load(s, bill(1))
    _approve(s, "S-001")
    return s, fake


def _guid(s):
    return value(require_locked(s)[0], "company_guid")


# ------------------------------------------------------------------------------------------- backup gate

def test_no_backup_refuses_post_and_masters_and_writes_nothing(ready_bill):
    s, fake = ready_bill
    n = len(fake.vouchers) if hasattr(fake, "vouchers") else None
    with pytest.raises(SU.SetupError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "BACKUP_REQUIRED" and "Alt+Y" in e.value.message
    with pytest.raises(SU.SetupError) as e:
        posting.create_masters(s, confirm=True)
    assert e.value.code == "BACKUP_REQUIRED"
    if n is not None:
        assert len(fake.vouchers) == n
    p = posting.plan(s)                                       # the dry run says so before the user says "post"
    assert p["backup"]["ok"] is False and p["backup"]["code"] == "BACKUP_REQUIRED"


def test_backup_older_than_24_hours_asks_again(ready_bill):
    s, fake = ready_bill
    rec = fresh_backup(s)
    d = SU.load()
    d["backups"][rec["guid"]]["recorded_at"] = SU._iso(SU._now() - timedelta(hours=25))
    SU.save(d)
    with pytest.raises(SU.SetupError) as e:
        posting.post(s, confirm=True)
    assert e.value.code == "BACKUP_TOO_OLD" and "24 h" in e.value.message
    st = SU.status_report()
    row = next(r for r in st["steps"] if r["id"] == "backup")
    assert row["status"] == "pending" and not st["ready"]   # re-prompted on the checklist too
    fresh_backup(s)                                           # today's backup recorded again: posting goes ahead
    r = posting.post(s, confirm=True)
    assert r["ok"] and r["results"]["S-001"]["status"] == "posted"


def test_backup_just_under_24_hours_is_accepted():
    now = SU._now()
    d = SU.load()
    d["backups"]["g1"] = {"company": "X", "guid": "g1", "folder": "f", "recorded_at": SU._iso(now - timedelta(hours=23))}
    SU.save(d)
    assert SU.backup_status("g1", now=now)["ok"]
    assert SU.backup_status("g1", now=now + timedelta(hours=2))["code"] == "BACKUP_TOO_OLD"
    assert SU.backup_status("other", now=now)["code"] == "BACKUP_REQUIRED"


def test_test_company_needs_no_backup(ready_bill):
    s, fake = ready_bill
    c = json.loads((state_dir() / "tally_calibration.json").read_text("utf-8"))
    c["test_company_guid"] = _guid(s)                          # this session IS the calibration test company
    (state_dir() / "tally_calibration.json").write_text(json.dumps(c), encoding="utf-8")
    assert SU.backup_status(_guid(s))["ok"]
    r = posting.post(s, confirm=True)
    assert r["ok"] and r["results"]["S-001"]["status"] == "posted"


def test_record_backup_checks_the_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with pytest.raises(SU.SetupError) as e:
        SU.record_backup("Real Co", "g-real", str(tmp_path / "nope"))
    assert e.value.code == "BACKUP_FOLDER_MISSING"
    folder = tmp_path / "bk"
    folder.mkdir()
    with pytest.raises(SU.SetupError) as e:
        SU.record_backup("Real Co", "g-real", str(folder))          # empty
    assert e.value.code == "BACKUP_NOT_TODAY"
    old = folder / "TBK10001.001"
    old.write_bytes(b"x")
    t = time.time() - 3 * 86400
    os.utime(old, (t, t))
    with pytest.raises(SU.SetupError) as e:
        SU.record_backup("Real Co", "g-real", str(folder))          # written 3 days ago
    assert e.value.code == "BACKUP_NOT_TODAY"
    (folder / "Company 10001").mkdir()
    (folder / "Company 10001" / "TBK10001.001").write_bytes(b"y")   # backup in a sub-folder, written now
    rec = SU.record_backup("Real Co", "g-real", str(folder))
    assert rec["newest_file"] == "TBK10001.001" and SU.backup_status("g-real")["ok"]
    assert next(r for r in SU.status_report()["steps"] if r["id"] == "backup")["status"] == "done"


# ------------------------------------------------------------------------------------------- checklist

@pytest.mark.parametrize("env,system,version,needle", [
    ({"CLAUDE_CODE_REMOTE": "true"}, "Linux", (3, 12), "cloud"),
    ({}, "Linux", (3, 12), "not Windows"),
    ({}, "Darwin", (3, 12), "not Windows"),
    ({"SSH_CONNECTION": "1.2.3.4 5 6.7.8.9 22"}, "Windows", (3, 12), "SSH"),
    ({}, "Windows", (3, 9), "too old"),
])
def test_environment_refuses_remote_and_old_python(env, system, version, needle):
    status, why = SU.check_environment(env, system, version)
    assert status == "failed" and needle in why


def test_environment_ok_on_local_windows():
    assert SU.check_environment({}, "Windows", (3, 12))[0] == "done"


def test_mandatory_steps_cannot_be_skipped_and_summary_lists_skips(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    for ref in (1, "tally", 4, 5, 9):
        with pytest.raises(SU.SetupError) as e:
            SU.skip(ref, "in a hurry")
        assert e.value.code == "SETUP_STEP_MANDATORY"
    with pytest.raises(SU.SetupError) as e:
        SU.skip(7, " ")
    assert e.value.code == "SETUP_REASON_REQUIRED"
    with pytest.raises(SU.SetupError) as e:
        SU.mark_done(4)                                      # a checked step is never just "marked done"
    assert e.value.code == "SETUP_STEP_CHECKED"
    with pytest.raises(SU.SetupError):
        SU.mark_done(5)
    # every mandatory step done, two recommended ones skipped
    d = SU.load()
    for sid in ("environment", "dependencies", "tally", "test_company"):
        SU._set(d, SU.BY_ID[sid], "done", "ok")
    SU.save(d)
    folder = tmp_path / "bk"
    folder.mkdir()
    (folder / "TBK1.001").write_bytes(b"x")
    SU.record_backup("Real Co", "g-real", str(folder))
    SU.acknowledge_privacy(offline=True)
    SU.mark_done(8)
    SU.skip(6, "first batch is small; checking in the live books")
    r = SU.skip("gstp", "no portal checks wanted")
    assert r["ready"] and r["next"] is None
    assert r["summary"].startswith("You're ready — say 'start a batch'.")
    assert "first batch is small" in r["summary"] and "no portal checks wanted" in r["summary"]
    assert any(line.startswith("– 7") and "skipped (no portal" in line for line in r["checklist"])
    assert SU.load()["steps"]["privacy"]["offline_preferred"] is True


def test_checklist_is_resumable_and_points_to_the_next_step(tmp_path, monkeypatch):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    monkeypatch.setitem(SU.AUTO, "tally", lambda h, p: ("failed", "TallyPrime does not answer", {}))
    monkeypatch.setitem(SU.AUTO, "gstp", lambda h, p: ("pending", "not installed", {}))
    monkeypatch.setitem(SU.AUTO, "environment", lambda h, p: ("done", "Windows", {}))
    r = SU.run_checks()
    assert r["next"]["n"] == 3 and not r["ready"]
    assert r["checklist"][0].startswith("✓ 1 MANDATORY") and r["checklist"][2].startswith("✗ 3 MANDATORY")
    assert json.loads(SU.path().read_text("utf-8"))["steps"]["tally"]["status"] == "failed"
    # later: Tally fixed; a step already done is not re-run unless asked
    calls = []
    monkeypatch.setitem(SU.AUTO, "tally", lambda h, p: calls.append(1) or ("done", "1 company loaded", {}))
    monkeypatch.setitem(SU.AUTO, "environment", lambda h, p: calls.append("env") or ("done", "Windows", {}))
    r = SU.run_checks()
    assert calls == [1] and r["steps"][2]["status"] == "done" and r["next"]["n"] == 4


def test_cli_setup(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    assert main(["setup", "skip", "--step", "5", "--reason", "x"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == "SETUP_STEP_MANDATORY"
    assert main(["setup", "privacy"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "CONFIRM_REQUIRED"
    assert main(["setup", "privacy", "--acknowledge"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["command"] == "setup privacy" and out["steps"][8]["status"] == "done"


def test_requirements_match_pyproject():
    text = (ROOT / "pyproject.toml").read_text("utf-8")
    deps = re.search(r"^dependencies = \[(.*?)^\]", text, re.S | re.M).group(1)
    assert sorted(re.findall(r'"([^"]+)"', deps)) == sorted(r[0] for r in SU.REQUIREMENTS)


def test_setup_runs_before_the_libraries_are_installed():
    """`python -m tia setup` must work on a fresh Python: tia.setup and tia.cli import no third-party library."""
    third = [r[1] for r in SU.REQUIREMENTS]
    code = "import sys, tia.cli, tia.setup; print(sorted(m for m in sys.modules if m.split('.')[0] in %r))" % third
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "[]", r.stdout + r.stderr
