import pytest

from tia import gstin as G

VALID = [
    "08CRLCA7343Q1ZX",  # Kestrel Chemicals (seller in the sample PDF)
    "08WKTPB2389Q1ZN",  # Demo Minerals (buyer in the sample PDF)
    "08NRKPW3472F1ZZ",
    "08NWKFT4719H1Z9",
    "08VRMPK5307W1Z8",
    "27AAPFU0939F1ZV",
    "29AAGCB7383J1Z4",
]


@pytest.mark.parametrize("g", VALID)
def test_valid(g):
    r = G.check(g)
    assert r.ok and r.code is None and r.state_code == g[:2]
    assert G.is_valid(g)
    assert G.check_char(g[:14]) == g[14]


def test_normalize_spaces_and_case():
    assert G.is_valid(" 08crlca 7343-q1zx ")
    assert G.normalize(None) == ""


@pytest.mark.parametrize("raw,code", [
    ("", "GSTIN_FORMAT"),
    (None, "GSTIN_FORMAT"),
    ("08WKTPB2389Q1Z", "GSTIN_FORMAT"),          # 14 chars: check digit missing
    ("08WKTPB2389Q1ZNN", "GSTIN_FORMAT"),        # 16 chars
    ("0EWKTPB2389Q1ZN", "GSTIN_FORMAT"),         # letter in state code
    ("08WKTPB2389Q1XI", "GSTIN_FORMAT"),         # 14th char must be Z
    ("08WKTPB2389Q0ZI", "GSTIN_FORMAT"),         # entity number cannot be 0
    ("00WKTPB2389Q1ZI", "GSTIN_STATE"),          # state 00 does not exist
    ("08WKTPB2389Q1Z5", "GSTIN_CHECKSUM"),       # Orbit #675: buyer GSTIN written ...Q1Z5
    ("08MWOPT3614K1ZX", "GSTIN_CHECKSUM"),
])
def test_invalid(raw, code):
    r = G.check(raw)
    assert not r.ok and r.code == code and r.msg
    assert r.state_code is None


def test_check_char_rejects_bad_input():
    with pytest.raises(ValueError):
        G.check_char("08WKTPB2389Q1")
    with pytest.raises(ValueError):
        G.check_char("08WKTPB2389Q1#")


def test_repair_valid_input_unchanged():
    r = G.repair("08WKTPB2389Q1ZN")
    assert r.gstin == "08WKTPB2389Q1ZN" and not r.changed


@pytest.mark.parametrize("raw,changes", [
    ("0EWKTPB2389Q1ZN", [(2, "E", "8")]),                    # E -> 8 in a digit slot
    ("O8WKTPB23B9Q1ZN", [(1, "O", "0"), (10, "B", "8")]),    # O -> 0, B -> 8
    ("08WKTP82389Q12N", [(7, "8", "B"), (14, "2", "Z")]),    # 8 -> B in a letter slot, 2 -> Z
    ("08CRLCA7343Q1ZX", []),
    ("O8CRLC47343Q1ZX", [(1, "O", "0"), (7, "4", "A")]),
    ("08VRMPKS3O7W1Z8", [(8, "S", "5"), (10, "O", "0")]),
    ("08NWKFT47I9H1Z9", [(10, "I", "1")]),
])
def test_repair_ocr_confusions(raw, changes):
    r = G.repair(raw)
    assert r is not None and G.is_valid(r.gstin)
    assert r.changes == changes


def test_repair_letter_in_pan_digit_slot():
    r = G.repair("08WKTPBZ389Q1ZN")
    assert r.gstin == "08WKTPB2389Q1ZN" and r.changes == [(8, "Z", "2")]


def test_repair_never_invents_check_digit():
    # Wrong check character: no repair, even though recomputing would "fix" it.
    assert G.repair("08WKTPB2389Q1Z5") is None
    # Check character itself misread as a digit/letter: still never touched.
    assert G.repair("08CRLCA7343Q1Z8") is None
    # Missing check character: never filled in.
    assert G.repair("08WKTPB2389Q1Z") is None


def test_repair_rejects_when_checksum_still_fails():
    # A genuinely different digit (7 instead of 2) is not an OCR confusion.
    assert G.repair("08WKTPB7389Q1ZI") is None


def test_repair_limits_number_of_changes():
    raw = "OEWKTP8Z3B9Q1ZN"  # 5 confusions
    assert G.repair(raw) is None
    assert G.repair(raw, max_changes=5).gstin == "08WKTPB2389Q1ZN"


def test_repair_wrong_length():
    assert G.repair("") is None
    assert G.repair(None) is None
    assert G.repair("08WKTPB2389Q1ZNX") is None


def test_state_helpers():
    assert G.state_code("08WKTPB2389Q1ZN") == "08"
    assert G.state_name("08WKTPB2389Q1ZN") == "Rajasthan"
    assert G.state_name("27") == "Maharashtra"
    assert G.state_name("38") == "Ladakh"
    assert G.state_name("97") == "Other Territory"
    assert G.state_name("99") == "Centre Jurisdiction"
    assert G.state_name("00") is None
    assert G.state_name(None) is None
    assert G.state_code("00XXXX") is None
    assert G.state_code("") is None
    assert len(G.STATES) == 40 and all(f"{i:02d}" in G.STATES for i in range(1, 39))


def test_pan():
    assert G.pan("08WKTPB2389Q1ZN") == "WKTPB2389Q"
    assert G.pan("08WKTPB2389Q1Z") is None


FIRM = "08WKTPB2389Q1ZN"  # Demo Minerals, Rajasthan


def _other(state: str, entity: str = "1") -> str:
    """A valid GSTIN with the firm's PAN in another state / registration."""
    first14 = state + G.pan(FIRM) + entity + "Z"
    return first14 + G.check_char(first14)


def test_relation_same_and_unrelated():
    assert G.relation(FIRM, FIRM) == "same"
    assert G.relation(" 08wktpb2389q1zn", FIRM) == "same"
    assert G.relation("08CRLCA7343Q1ZX", FIRM) == "unrelated"


def test_relation_same_pan_different_state():
    branch = _other("27")
    assert G.is_valid(branch)
    assert G.relation(branch, FIRM) == "other_registration"


def test_relation_same_pan_same_state_second_registration():
    assert G.relation(_other("08", "2"), FIRM) == "other_registration"


def test_relation_needs_two_valid_gstins():
    assert G.relation("08WKTPB2389Q1Z5", FIRM) is None
    assert G.relation(FIRM, None) is None


def test_suggest_known_for_handwritten_check_digit():
    # Orbit #675: buyer GSTIN written ...Q1Z5; the locked firm GSTIN is one character away.
    assert G.suggest_known("08WKTPB2389Q1Z5", FIRM) == FIRM
    assert G.suggest_known("08WKTPB2389Q1Z5", FIRM) != G.repair("08WKTPB2389Q1Z5")  # repair refuses


@pytest.mark.parametrize("raw,known", [
    (FIRM, FIRM),                        # already valid: nothing to suggest
    ("08WKTPB2389Q1Z", FIRM),            # wrong length
    ("08WKTPB2386Q1Z5", FIRM),           # two characters off
    ("08WKTPB2389Q1Z5", "08WKTPB2389Q1Z5"),  # known GSTIN itself invalid
    (None, FIRM),
])
def test_suggest_known_refuses(raw, known):
    assert G.suggest_known(raw, known) is None


def test_same_state():
    assert G.same_state("08CRLCA7343Q1ZX", "08WKTPB2389Q1ZN") is True
    assert G.same_state("27AAPFU0939F1ZV", "08WKTPB2389Q1ZN") is False
    assert G.same_state("08", "08WKTPB2389Q1ZN") is True
    assert G.same_state(None, "08WKTPB2389Q1ZN") is None


def test_repair_tries_every_reading_and_needs_a_unique_answer():
    # '0' in a letter slot may be O, D or Q: only Q validates here
    r = G.repair("D8WKTPB238901ZN")
    assert r.gstin == "08WKTPB2389Q1ZN" and (12, "0", "Q") in r.changes
    # letter look-alike in a letter slot (O read for Q)
    assert G.repair("08WKTPB2389O1ZN").gstin == "08WKTPB2389Q1ZN"
    # the check character is never changed, so a wrong printed check digit stays invalid
    assert G.repair("08WKTPB2389Q1Z5") is None


def test_repair_refuses_when_two_readings_validate(monkeypatch):
    real = G.check

    def two_valid(s):
        if s in ("08WKTPB2389O1ZN", "08WKTPB2389D1ZI"):
            return G.GstinCheck(s, True)
        return real(s)
    monkeypatch.setattr(G, "check", two_valid)
    assert G.repair("08WKTPB238901ZN") is None
