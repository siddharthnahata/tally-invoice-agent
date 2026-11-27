import pytest

from tests.fake_tally import FakeTally
from tia.parsers import registry
from tia.parsers.tally_einvoice import Template

# synthetic seller template (the real ones live in the user's gitignored state/templates.json)
DEMO_TEMPLATE = Template(
    name="kestrel", seller_gstin="08CRLCA7343Q1ZX", seller_name="Kestrel Chemicals Pvt Ltd",
    gst_rate="5", hsn="25210090", description="Lime Stone Chips (Loose)", unit="MT",
    qty_range=(10, 45), rate_range=(700, 1100), taxable_range=(5000, 200000),
    name_markers=("KESTREL",), layout_markers=("OUTPUT", "25210090"))


@pytest.fixture(autouse=True)
def demo_template(monkeypatch):
    monkeypatch.setattr(registry, "TEMPLATES", {DEMO_TEMPLATE.seller_gstin: DEMO_TEMPLATE})
    return DEMO_TEMPLATE


@pytest.fixture(autouse=True)
def tally_version(monkeypatch):
    """No PowerShell in tests: this computer's TallyPrime is the version the built-in profile was proven on."""
    from tia.tally import profile
    v = {"path": "C:/Program Files/TallyPrime/tally.exe", "product": "TallyPrime",
         "exe_version": profile.BUILTIN["proven_on"]["exe_version"], "file": "tally.exe"}
    monkeypatch.setattr(profile, "read_tally_version", lambda: v)
    profile._release_cache.clear()
    return v


@pytest.fixture
def locked(tmp_path, monkeypatch):
    """A locked session 'S' for Demo Minerals (fake Tally), TIA_HOME in tmp. Yields (session, fake, home)."""
    from tia.session import build_profile, lock, new_session
    from tia.tally.export import TallySession
    monkeypatch.setenv("TIA_HOME", str(tmp_path))
    with FakeTally() as fake:
        ts = TallySession(port=fake.port, timeout=5)
        draft = build_profile(ts, "Demo Minerals", expect_gstin="08WKTPB2389Q1ZN",
                              user_values={"tally_port": str(fake.port), "round_off_ledger": "Round Off"})
        assert draft["problems"] == []
        new_session("S", draft)
        lock("S")
        yield "S", fake, tmp_path


def bill(i, **kw):
    b = {"id": f"S-{i:03d}", "pages": [i], "page_refs": [{"file": "batch.pdf", "page": i}],
         "page_images": [f"pages/p{i:04d}.png"], "source": "ocr",
         "seller": {"name": "Nova Electric Stores", "gstin": "08NWKFT4719H1Z9", "state_code": "08"},
         "buyer": {"name": "Demo Minerals", "gstin": "08WKTPB2389Q1ZN"}, "consignee": {},
         "invoice_no": f"GST/{1300 + i}", "invoice_date": "2026-10-12", "irn": None,
         "items": [{"desc": "cable", "hsn": "85444999", "taxable": "4258.00", "gst_rate": "18"}], "charges": [],
         "taxable_total": "4258.00", "cgst": "383.22", "sgst": "383.22", "igst": "0.00", "cess": "0.00",
         "round_off": "-0.44", "total": "5024.00", "flags": [], "duplicate_of": None,
         "field_sources": {"total": "ocr"}, "review": {"decision": None}}
    b.update(kw)
    return b
