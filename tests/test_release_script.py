"""The DEV release script (not shipped to MAIN): commit subject = first changelog line only, full text in the body."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release_to_main.py"
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="the release script lives in the DEV repo only")


def _mod():
    spec = importlib.util.spec_from_file_location("release_to_main", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_subject_is_the_first_line_and_the_body_holds_everything():
    m = _mod()
    msg = m.commit_message("v9.9.9-beta", "Short summary\n- first change\n- second change")
    subject, blank, *body = msg.splitlines()
    assert subject == "v9.9.9-beta: Short summary" and blank == ""
    assert body == ["Short summary", "- first change", "- second change"]
    one = m.commit_message("v1", "Only one line")
    assert one.splitlines()[0] == "v1: Only one line"


def test_changelog_entry_lists_the_details_under_the_first_line():
    m = _mod()
    e = m.changelog_entry("v9.9.9-beta", "2026-11-27", "Short summary\n- a\nb")
    assert e == "## v9.9.9-beta (2026-11-27)\n\n- Short summary\n  - a\n  - b\n"
