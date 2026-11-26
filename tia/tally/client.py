"""Transport to TallyPrime's HTTP gateway. See docs/tally-integration.md.

`fetch_tally_xml()` is the only function that talks to Tally. It never raises: it
always returns {"ok": True, "text": ...} or {"ok": False, "error": ..., "kind": ...}.
Every request and (masked) response is appended to logs/tally_YYYYMMDD.xml.log.
"""
from __future__ import annotations

import hashlib
import os
import re
import socket
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as _escape

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9000
DEFAULT_TIMEOUT = 30


def home() -> Path:
    """Working root for state/, logs/, out/ (TIA_HOME, else the current directory)."""
    return Path(os.environ.get("TIA_HOME") or Path.cwd())


def xml_escape(s: str) -> str:
    """Escape & < > " ' . Company names may contain double spaces and parentheses: keep them."""
    return _escape(s, {'"': "&quot;", "'": "&apos;"})


# ---------------------------------------------------------------- masking

_SECRET_TAG = re.compile(
    r"ACCOUNTNUMBER|ACCOUNTNO|ACCNO|ACCNUMBER|BANKACC|IFSC|MICR|SWIFT|IBAN|BSRCODE|"
    r"CHEQUENUMBER|INSTRUMENTNUMBER|UPIID|VPA|PASSWORD|PASSWD|SERIALNUMBER|ACCOUNTID",
    re.IGNORECASE,
)
# Free-text tags where a bank account number may be typed (e.g. "HDFC A/c 50100123456789").
_FREE_TEXT_TAG = re.compile(r"^(NAME|LEDGERNAME|PARTYLEDGERNAME|PARTYNAME|NARRATION|ADDRESS|"
                            r"BASICBUYERADDRESS|MAILINGNAME|BANKNAME|REMARKS?)$", re.IGNORECASE)
_LONG_DIGITS = re.compile(r"(?<![\d.])\d{9,18}(?![\d.])")
_ELEMENT = re.compile(r"<(?P<tag>[A-Za-z0-9_.]+)(?P<attrs>\s[^<>]*)?>(?P<val>[^<]*)</(?P=tag)>")
_NAME_ATTR = re.compile(r'(\sNAME=")([^"]*)(")')


def _mask_value(v: str) -> str:
    s = v.strip()
    return "****" if len(s) <= 4 else "*" * (len(s) - 4) + s[-4:]


def _mask_digits(text: str) -> str:
    return _LONG_DIGITS.sub(lambda m: _mask_value(m.group(0)), text)


def mask_sensitive(xml_text: str) -> str:
    """Mask bank account numbers, IFSC/MICR, cheque numbers, passwords and serials.

    Deterministic (same input → same output), so masked fixtures stay cross-consistent.
    """
    def element(m: re.Match) -> str:
        tag, attrs, val = m.group("tag"), m.group("attrs") or "", m.group("val")
        if val.strip() and _SECRET_TAG.search(tag):
            val = _mask_value(val)
        elif _FREE_TEXT_TAG.match(tag):
            val = _mask_digits(val)
        return f"<{tag}{attrs}>{val}</{tag}>"

    out = _ELEMENT.sub(element, xml_text)
    # NAME="..." attributes on opening tags that have children (e.g. <LEDGER NAME="...">)
    return re.sub(r"<[A-Za-z0-9_.]+\s[^<>]*>",
                  lambda m: _NAME_ATTR.sub(lambda a: a.group(1) + _mask_digits(a.group(2)) + a.group(3), m.group(0)),
                  out)


# ---------------------------------------------------------------- logging

def _log(direction: str, url: str, body: str) -> None:
    try:
        d = home() / "logs"
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"tally_{datetime.now():%Y%m%d}.xml.log"
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n<!-- {datetime.now().isoformat(timespec='seconds')} {direction} {url} "
                    f"{len(body)} chars -->\n{mask_sensitive(body)}\n")
    except OSError:
        pass  # logging must never break a request


# ---------------------------------------------------------------- decoding

_BAD_CHAR_REFS = re.compile(r"&#(?:x0*[0-8bBcCeEfF]|x0*1[0-9a-fA-F]|0*[0-8]|0*1[124-9]|0*2[0-9]|0*3[01]);")
_BAD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def decode(raw: bytes) -> str:
    """Tally answers in UTF-8 or UTF-16 depending on version/report. Detect, don't guess."""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    if raw[:200].count(b"\x00") > 20:
        return raw.decode("utf-16-le", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8", errors="replace")


def sanitize(xml_text: str) -> str:
    """Drop control characters Tally emits (e.g. &#4; for 'Not Applicable') that break XML parsers."""
    return _BAD_CHARS.sub("", _BAD_CHAR_REFS.sub("", xml_text))


def parse(xml_text: str) -> ET.Element | None:
    try:
        return ET.fromstring(sanitize(xml_text))
    except ET.ParseError:
        return None


def tally_error(xml_text: str) -> str | None:
    """Tally reports failures inside a 200 response. Return the message, or None."""
    m = re.search(r"<LINEERROR>(.*?)</LINEERROR>", xml_text, re.S)
    if m:
        return m.group(1).strip()
    if re.search(r"<STATUS>\s*0\s*</STATUS>", xml_text):
        d = re.search(r"<DATA>(.*?)</DATA>", xml_text, re.S)
        return (d.group(1).strip() if d else "") or "Tally returned STATUS 0"
    m = re.search(r"(Unknown Request[^<]*|Could not find[^<]*|Could not set[^<]*)", xml_text)
    return m.group(1).strip() if m else None


# ---------------------------------------------------------------- transport

def _url(host: str, port: int) -> str:
    return f"http://{host}:{port}"


def fetch_tally_xml(xml: str, *, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                    timeout: float = DEFAULT_TIMEOUT, retries: int = 1,
                    read_only: bool = False) -> dict:
    """POST an XML envelope to Tally. Never raises.

    read_only=True refuses anything that is not an Export request (used by the probe).
    retries applies to connection failures and timeouts only. Import requests must
    pass retries=0: a timed-out import may still have been applied by Tally.
    """
    if read_only:
        m = re.search(r"<TALLYREQUEST>\s*([^<]*?)\s*</TALLYREQUEST>", xml, re.I)
        if not m or m.group(1).lower() != "export":
            return {"ok": False, "kind": "refused", "error": "read-only mode: only Export requests are allowed"}
    url = _url(host, port)
    body = xml.encode("utf-8")
    _log("REQUEST", url, xml)
    last_error = {"ok": False, "kind": "unreachable", "error": "no attempt made"}
    for attempt in range(retries + 1):
        t0 = time.monotonic()
        try:
            req = urllib.request.Request(url, data=body, method="POST",
                                         headers={"Content-Type": "text/xml; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = decode(resp.read())
            _log("RESPONSE", url, text)
            return {"ok": True, "text": text, "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "attempts": attempt + 1}
        except urllib.error.HTTPError as e:
            return {"ok": False, "kind": "http", "error": f"Tally answered HTTP {e.code}"}
        except (socket.timeout, TimeoutError):
            last_error = {"ok": False, "kind": "timeout", "error": f"no answer from Tally within {timeout:g} s"}
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                last_error = {"ok": False, "kind": "timeout", "error": f"no answer from Tally within {timeout:g} s"}
            else:
                last_error = {"ok": False, "kind": "unreachable",
                              "error": f"cannot reach Tally at {url} ({reason})"}
    _log("ERROR", url, last_error["error"])
    return last_error


def ping(*, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 5) -> dict:
    """GET / — Tally answers '<RESPONSE>TallyPrime Server is Running</RESPONSE>'. Never raises."""
    url = _url(host, port)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return {"ok": True, "text": decode(resp.read()).strip(), "headers": dict(resp.headers.items())}
    except Exception as e:  # noqa: BLE001 - ping must never raise
        return {"ok": False, "kind": "unreachable", "error": f"cannot reach Tally at {url} ({e})"}


# ---------------------------------------------------------------- export envelopes

def collection_name(base: str, definition: str) -> str:
    """Unique, namespaced collection name: 'TIA <base> <hash of definition>'.

    Tally caches a collection's definition by NAME for the life of Tally.exe, so two
    different FETCH/FILTER/COMPUTE definitions must never share a name. Hashing the
    definition into the name makes that automatic, including across code changes.
    """
    h = hashlib.sha1(definition.encode("utf-8")).hexdigest()[:8]
    return f"TIA {base} {h}"


def export_collection(base: str, obj_type: str, *, fetch: list[str] | None = None,
                      native_methods: list[str] | None = None, computes: dict[str, str] | None = None,
                      filters: dict[str, str] | None = None, company: str | None = None,
                      from_date: str | None = None, to_date: str | None = None) -> tuple[str, str]:
    """Build a Collection export envelope. Returns (collection name, xml).

    filters: {formula name suffix: TDL formula}, e.g. {"IsPurchase": "$$IsPurchase:$VoucherTypeName"}.
    Dates are YYYYMMDD.
    """
    parts = [f"<TYPE>{xml_escape(obj_type)}</TYPE>"]
    if fetch:
        parts.append(f"<FETCH>{xml_escape(', '.join(fetch))}</FETCH>")
    for nm in native_methods or []:
        parts.append(f"<NATIVEMETHOD>{xml_escape(nm)}</NATIVEMETHOD>")
    for key, formula in (computes or {}).items():
        parts.append(f"<COMPUTE>{xml_escape(key)} : {xml_escape(formula)}</COMPUTE>")
    definition = obj_type + "|" + "".join(parts) + "|" + repr(sorted((filters or {}).items()))
    name = collection_name(base, definition)
    formula_names = {k: f"{name.replace(' ', '')}{k}" for k in (filters or {})}
    for k in filters or {}:
        parts.append(f"<FILTER>{formula_names[k]}</FILTER>")
    systems = "".join(f'<SYSTEM TYPE="Formulae" NAME="{formula_names[k]}">{xml_escape(f)}</SYSTEM>'
                      for k, f in (filters or {}).items())
    static = ["<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"]
    if company:
        static.append(f"<SVCURRENTCOMPANY>{xml_escape(company)}</SVCURRENTCOMPANY>")
    if from_date:
        static.append(f'<SVFROMDATE TYPE="Date">{from_date}</SVFROMDATE>')
    if to_date:
        static.append(f'<SVTODATE TYPE="Date">{to_date}</SVTODATE>')
    xml = (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        f"<TYPE>Collection</TYPE><ID>{xml_escape(name)}</ID></HEADER>"
        f"<BODY><DESC><STATICVARIABLES>{''.join(static)}</STATICVARIABLES>"
        f'<TDL><TDLMESSAGE><COLLECTION NAME="{xml_escape(name)}" ISMODIFY="No">{"".join(parts)}</COLLECTION>'
        f"{systems}</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )
    return name, xml
