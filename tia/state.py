"""The one shared session state: state/<session>/session.db (SQLite).

The dashboard and the CLI read and write ONLY through this module.

Concurrency: WAL mode, busy_timeout, and every write is one `BEGIN IMMEDIATE` transaction
that also appends its event, so a change and its audit line commit together or not at all.
Each bill has a revision number; approving or deciding on a suggestion must name the
revision the user was looking at, otherwise STALE_BILL (nobody approves a bill that changed
under them).

Authority:
  - only actor "user" can approve, reject, override a flag, edit a field or accept a
    suggestion; those functions refuse any other actor;
  - the AI writes suggestions (field, value, reason) and help answers, never decisions;
  - "system" writes extraction / validation / Tally check results.
Every event row carries the locked firm-profile hash (rule 9).
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from . import money
from .session import SessionError, require_locked, session_dir, short_hash

ACTORS = ("user", "ai", "system")
STATUSES = ("review", "approved", "rejected", "skipped", "posted")
AMOUNT_FIELDS = {"taxable_total", "cgst", "sgst", "igst", "cess", "round_off", "total"}
# the bill's Tally side (tia/posting.py): what the user approves together with the figures
TALLY_FIELDS = {"tally.mode", "tally.voucher_type", "tally.party_ledger", "tally.purchase_ledger",
                "tally.tax_ledgers", "tally.round_off_ledger", "tally.charge_ledgers", "tally.items",
                "tally.cost_centre"}
EDITABLE = AMOUNT_FIELDS | TALLY_FIELDS | {"invoice_no", "invoice_date", "seller.gstin", "seller.name", "buyer.gstin",
                                           "buyer.name", "consignee.gstin", "place_of_supply", "irn", "items",
                                           "charges"}
SUGGESTION_SOURCES = {"ai", "agent_vision", "system", "mapping"}
TALLY_ITEM_KEYS = {"stock_item", "godown", "purchase_ledger"}
TAX_HEADS = {"CGST", "SGST/UTGST", "IGST", "Cess"}
ITEM_KEYS = {"desc", "hsn", "qty", "unit", "rate", "discount", "taxable", "gst_rate"}
CHARGE_KEYS = {"desc", "hsn", "amount", "gst_rate"}  # freight, cartage, packing: own ledger, inside the GST base
# extraction-time flags that a user's value for the field makes obsolete (validation re-checks the
# field itself on every change, so nothing is lost; the removed flags are kept in the event log)
RESOLVED_BY_EDIT = {
    "invoice_no": {"INVOICE_NO_NOT_READ", "INVOICE_NO_AMBIGUOUS"},
    "invoice_date": {"INVOICE_DATE_NOT_READ", "INVOICE_DATE_AMBIGUOUS"},
    "seller.gstin": {"SELLER_GSTIN_UNREADABLE", "SELLER_FROM_LAYOUT"},
    "buyer.gstin": {"BUYER_GSTIN_UNREADABLE", "BUYER_GSTIN_OCR_DISAGREE", "BUYER_GSTIN_OCR_NOISE",
                    "BUYER_GSTIN_WAS_SELLER"},
    "items": {"QTY_RATE_UNCONFIRMED"},
    "total": {"WORDS_MISMATCH", "AMOUNTS_NOT_FOUND"},
    "taxable_total": {"AMOUNTS_NOT_FOUND"},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS bills (
    id TEXT PRIMARY KEY, seq INTEGER NOT NULL, status TEXT NOT NULL, rev INTEGER NOT NULL DEFAULT 1,
    data TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, bill_id TEXT NOT NULL, field TEXT NOT NULL, value TEXT,
    reason TEXT NOT NULL, actor TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    bill_rev INTEGER NOT NULL, created_at TEXT NOT NULL, decided_at TEXT);
CREATE TABLE IF NOT EXISTS checks (name TEXT PRIMARY KEY, at TEXT NOT NULL, ok INTEGER, result TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
    actor TEXT NOT NULL CHECK (actor IN ('user','ai','system')),
    bill_id TEXT, action TEXT NOT NULL, payload TEXT, profile_hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_bill ON events(bill_id);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""


class StateError(SessionError):
    pass


def _get(data: dict, field: str):
    if "." in field:
        role, sub = field.split(".", 1)
        return (data.get(role) or {}).get(sub)
    return data.get(field)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def db_path(session: str) -> Path:
    return session_dir(session) / "session.db"


class State:
    """One connection per thread/process; cheap to open. Use as a context manager or call close()."""

    def __init__(self, session: str, *, check_profile: bool = True):
        self.session = session
        if check_profile:
            _profile, meta = require_locked(session)  # FIRM_PROFILE_TAMPERED refuses here
            self.profile, self.profile_hash = _profile, short_hash(meta)
        else:  # tests / tooling only
            self.profile, self.profile_hash = None, "unlocked"
        # firm values used by validation; a test/tooling session may set it explicitly
        self.firm: dict | None = ({k: v.get("value") for k, v in self.profile["fields"].items()}
                                  if self.profile else None)
        path = db_path(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(suggestions)")}
        if "source" not in cols:  # sessions created before step 3b
            self.db.execute("ALTER TABLE suggestions ADD COLUMN source TEXT")

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "State":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------ plumbing

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    def _event(self, actor: str, action: str, bill_id: str | None = None, payload: Any = None) -> int:
        if actor not in ACTORS:
            raise StateError("BAD_ACTOR", f"unknown actor {actor!r}")
        cur = self.db.execute(
            "INSERT INTO events (ts, actor, bill_id, action, payload, profile_hash) VALUES (?,?,?,?,?,?)",
            (_now(), actor, bill_id, action, json.dumps(payload, ensure_ascii=False, default=str)
             if payload is not None else None, self.profile_hash))
        return int(cur.lastrowid)

    def version(self) -> int:
        """Changes whenever anything is written (the dashboard polls this)."""
        return int(self.db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])

    @staticmethod
    def _require_user(actor: str, what: str) -> None:
        if actor != "user":
            raise StateError("USER_ONLY", f"only the user can {what} (from the dashboard); "
                                          f"actor {actor!r} may write a suggestion instead")

    def _row(self, bill_id: str) -> sqlite3.Row:
        r = self.db.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not r:
            raise StateError("NO_SUCH_BILL", f"no bill {bill_id!r} in session {self.session}")
        return r

    def _check_rev(self, row: sqlite3.Row, rev: int | None) -> None:
        if rev is None or int(rev) != row["rev"]:
            raise StateError("STALE_BILL", f"bill {row['id']} changed (now revision {row['rev']}, you saw {rev}); "
                                           "reload it and check again", {"rev": row["rev"]})

    def _save(self, bill_id: str, data: dict, *, status: str | None = None, bump: bool = True) -> int:
        row = self._row(bill_id)
        rev = row["rev"] + (1 if bump else 0)
        self.db.execute("UPDATE bills SET data=?, status=?, rev=?, updated_at=? WHERE id=?",
                        (json.dumps(data, ensure_ascii=False), status or row["status"], rev, _now(), bill_id))
        return rev

    # ------------------------------------------------------------ bills

    def import_extraction(self, invoices: list[dict], info: dict) -> None:
        """Replace all bills with a fresh extraction (system). Refuses if anything is approved/posted."""
        with self.tx() as db:
            done = db.execute("SELECT COUNT(*) FROM bills WHERE status IN ('approved','posted')").fetchone()[0]
            if done:
                raise StateError("HAS_DECISIONS", f"{done} bills are already approved/posted in this session; "
                                                  "start a new session to re-extract")
            db.execute("DELETE FROM bills")
            db.execute("UPDATE suggestions SET status='obsolete' WHERE status='pending'")
            for i, inv in enumerate(invoices, start=1):
                status = "skipped" if inv.get("duplicate_of") else "review"
                inv.setdefault("overrides", {})
                db.execute("INSERT INTO bills (id, seq, status, rev, data, updated_at) VALUES (?,?,?,?,?,?)",
                           (inv["id"], i, status, 1, json.dumps(inv, ensure_ascii=False), _now()))
            self._set_check("extract", True, info)
            self._event("system", "extracted", None, {"invoices": len(invoices), **info})

    def bills(self) -> list[dict]:
        out = []
        for r in self.db.execute("SELECT * FROM bills ORDER BY seq"):
            d = json.loads(r["data"])
            d.update(status=r["status"], rev=r["rev"], updated_at=r["updated_at"])
            out.append(d)
        return out

    def bill(self, bill_id: str) -> dict:
        r = self._row(bill_id)
        d = json.loads(r["data"])
        d.update(status=r["status"], rev=r["rev"], updated_at=r["updated_at"])
        d["suggestions"] = self.suggestions(bill_id)
        return d

    @staticmethod
    def blockers(bill: dict) -> list[dict]:
        """Blocking flags not overridden with a note. A ✗ disables Yes unless overridden."""
        ov = bill.get("overrides") or {}
        return [f for f in bill.get("flags", []) if f.get("severity") == "block" and f["code"] not in ov]

    def _revalidate(self, bill_id: str, data: dict) -> dict:
        """Re-run validation on a bill the user just changed (inside the caller's transaction,
        same revision: validation is a pure function of the bill and the locked firm)."""
        firm = self.firm or ((self.checks().get("validate") or {}).get("result") or {}).get("firm")
        if not firm:
            return data
        from .validate import validate_bill
        status = self._row(bill_id)["status"]
        res = validate_bill(data, firm)
        new = res["bill"]
        # system suggestions (check-digit repair, firm GSTIN for a one-character slip): offered
        # again after a change, unless one is pending for the field or the user already said no
        for field, value, reason in res["suggestions"]:
            seen = self.db.execute("SELECT 1 FROM suggestions WHERE bill_id=? AND field=? AND (status='pending' "
                                   "OR (status='rejected' AND value=?))",
                                   (bill_id, field, json.dumps(value, ensure_ascii=False))).fetchone()
            if not seen:
                self._insert_suggestion(bill_id, field, value, reason, "system", "system")
        if status == "skipped":
            new["triage"], new["triage_reasons"] = "blocked", ["DUPLICATE"]
        if new != data:
            self._save(bill_id, new, bump=False)
            self._event("system", "revalidated", bill_id, {"triage": new["triage"],
                                                            "blockers": [f["code"] for f in self.blockers(new)]})
        return new

    def update_from_system(self, bill_id: str, data: dict, action: str, payload: Any = None) -> int:
        """Validation / Tally checks rewrite a bill. A bill approved before the change goes back to review."""
        with self.tx():
            row = self._row(bill_id)
            status = "review" if row["status"] == "approved" else row["status"]
            rev = self._save(bill_id, data, status=status)
            self._event("system", action, bill_id, payload)
            if row["status"] == "approved":
                self._event("system", "approval_revoked", bill_id, {"reason": f"bill changed by {action}"})
            return rev

    def portal_update(self, bill_id: str, portal: dict, badges: list[dict], seller_status: dict | None) -> bool:
        """GST-portal results (tia portal check, system). Badges / 2B match are information: stored without a
        new revision and outside the approval digest. A changed seller registration status re-runs validation
        and, like any system change, sends an approved bill back to review. Returns True if the status changed."""
        with self.tx():
            row = self._row(bill_id)
            data = json.loads(row["data"])
            old = data.get("seller_status")
            same = old and seller_status and all(old.get(k) == seller_status.get(k)
                                                 for k in ("status_class", "cancelled_on"))
            data["portal"], data["portal_badges"] = portal, badges
            self._save(bill_id, data, bump=False)
            self._event("system", "portal", bill_id, {"badges": [x["label"] for x in badges]})
        if seller_status is None or same:
            return False
        firm = self.firm or ((self.checks().get("validate") or {}).get("result") or {}).get("firm")
        old_data = json.loads(self._row(bill_id)["data"])   # as stored now
        data = dict(old_data, seller_status=seller_status)
        if firm:
            from .validate import validate_bill
            data = validate_bill(data, firm)["bill"]
        key = lambda fl: sorted((f["code"], f["severity"]) for f in fl or [])  # noqa: E731
        if key(data.get("flags")) == key(old_data.get("flags")):
            # e.g. "active": nothing to review again; seller_status / firm_check are outside the approval digest
            with self.tx():
                self._save(bill_id, data, bump=False)
                self._event("system", "seller_status", bill_id, {"seller_status": seller_status, "flags": "unchanged"})
            return True
        self.update_from_system(bill_id, data, "seller_status", {"seller_status": seller_status})
        return True

    # ------------------------------------------------------------ user decisions

    def approve(self, bill_id: str, rev: int, *, actor: str, note: str | None = None, via: str = "dashboard",
                tally: dict | None = None) -> dict:
        """`tally`: the bill's Tally side exactly as the user saw it (posting.resolve). It is frozen into the
        approval together with a digest of the bill, so `tia tally post` builds from what was approved and
        refuses a bill changed afterwards."""
        self._require_user(actor, "approve a bill")
        with self.tx():
            row = self._row(bill_id)
            self._check_rev(row, rev)
            data = json.loads(row["data"])
            if row["status"] not in ("review", "rejected"):
                raise StateError("BAD_STATUS", f"bill {bill_id} is {row['status']}; cannot approve")
            blk = self.blockers(data)
            if blk:
                raise StateError("BLOCKED", f"bill {bill_id} has {len(blk)} unresolved ✗: "
                                 + ", ".join(f["code"] for f in blk) + " (override each with a note first)")
            pend = self.db.execute("SELECT COUNT(*) FROM suggestions WHERE bill_id=? AND status='pending'",
                                   (bill_id,)).fetchone()[0]
            if pend:
                raise StateError("PENDING_SUGGESTIONS", f"bill {bill_id} has {pend} AI suggestion(s) to accept or "
                                                        "reject first")
            digest = None
            if tally is not None:
                from .posting import bill_digest
                digest = bill_digest(data, tally)
            data["review"] = {"decision": "yes", "note": note, "by": "user", "at": _now(), "rev": rev,
                              **({"tally": tally, "digest": digest} if tally is not None else {})}
            self._save(bill_id, data, status="approved", bump=False)
            fs = data.get("field_sources") or {}
            confirmed = {f: _get(data, f) for f, s in sorted(fs.items()) if s == "ai"}
            eid = self._event("user", "approved", bill_id, {
                "rev": rev, "note": note, "via": via, "total": data.get("total"), "digest": digest,
                **({"mode": tally.get("mode")} if tally else {}),
                # the click is the human confirmation of every value shown, including those the AI filled in
                # and the Tally side as displayed (automatic proposals included)
                "confirmed": {"ai_values": confirmed, **({"tally_side": tally} if tally is not None else {})}})
            data["review"]["event_id"] = eid
            self._save(bill_id, data, bump=False)
        out = {"bill": bill_id, "status": "approved", "event_id": eid}
        if via == "dashboard":       # reviewed on its own: the seller's first such bill teaches its layout
            out["layout"] = self._learn_layout(data)
        return out

    def _learn_layout(self, data: dict) -> dict:
        try:
            from . import layout
            r = layout.learn(self.session, data)
        except Exception as e:  # noqa: BLE001  learning a layout never breaks an approval
            r = {"learned": False, "why": f"error: {e}"}
        if r.get("learned"):
            with self.tx():
                self._event("system", "layout_learned", data["id"], r)
        return r

    def reject(self, bill_id: str, rev: int, *, actor: str, note: str, via: str = "dashboard") -> dict:
        self._require_user(actor, "reject a bill")
        with self.tx():
            row = self._row(bill_id)
            self._check_rev(row, rev)
            if row["status"] == "posted":
                raise StateError("BAD_STATUS", f"bill {bill_id} is already posted")
            data = json.loads(row["data"])
            data["review"] = {"decision": "no", "note": note, "by": "user", "at": _now(), "rev": rev}
            self._save(bill_id, data, status="rejected", bump=False)
            eid = self._event("user", "rejected", bill_id, {"rev": rev, "note": note, "via": via})
            return {"bill": bill_id, "status": "rejected", "event_id": eid}

    def reopen(self, bill_id: str, *, actor: str, note: str | None = None) -> dict:
        """Back to review (e.g. undo an approval, or un-skip a duplicate on purpose)."""
        self._require_user(actor, "reopen a bill")
        with self.tx():
            row = self._row(bill_id)
            if row["status"] == "posted":
                raise StateError("BAD_STATUS", f"bill {bill_id} is already posted")
            data = json.loads(row["data"])
            data["review"] = {"decision": None, "note": note, "by": None, "at": None}
            if (data.get("post") or {}).get("status") in ("failed", "unknown"):
                data.setdefault("post_history", []).append(data.pop("post"))
            rev = self._save(bill_id, data, status="review")
            self._event("user", "reopened", bill_id, {"from": row["status"], "note": note})
            return {"bill": bill_id, "status": "review", "rev": rev}

    def override(self, bill_id: str, rev: int, code: str, *, actor: str, note: str) -> dict:
        self._require_user(actor, "override a ✗")
        if not (note or "").strip():
            raise StateError("NOTE_REQUIRED", "an override needs a note saying why")
        with self.tx():
            row = self._row(bill_id)
            self._check_rev(row, rev)
            data = json.loads(row["data"])
            if not any(f["code"] == code for f in data.get("flags", [])):
                raise StateError("NO_SUCH_FLAG", f"bill {bill_id} has no flag {code}")
            data.setdefault("overrides", {})[code] = {"note": note.strip(), "at": _now()}
            status = "review" if row["status"] == "skipped" and code == "DUPLICATE" else row["status"]
            new_rev = self._save(bill_id, data, status=status)
            self._event("user", "override", bill_id, {"code": code, "note": note.strip()})
            data = self._revalidate(bill_id, data)
            return {"bill": bill_id, "rev": new_rev, "status": status, "triage": data.get("triage")}

    def edit(self, bill_id: str, rev: int, field: str, value: Any, *, actor: str, note: str | None = None,
             _source: str = "user", _event: str = "edited", _extra: dict | None = None) -> dict:
        self._require_user(actor, "change a field")
        with self.tx():
            return self._apply_edit(bill_id, rev, field, value, note, _source, _event, _extra or {})

    def _apply_edit(self, bill_id, rev, field, value, note, source, action, extra, actor: str = "user") -> dict:
        if field not in EDITABLE:
            raise StateError("NOT_EDITABLE", f"field {field!r} cannot be edited here; editable: "
                                             + ", ".join(sorted(EDITABLE)))
        row = self._row(bill_id)
        self._check_rev(row, rev)
        if row["status"] in ("approved", "posted"):
            raise StateError("BAD_STATUS", f"bill {bill_id} is {row['status']}; reopen it before changing fields")
        value = self.normalise(field, value)  # strings only for money; money.dec refuses floats
        data = json.loads(row["data"])
        if "." in field:
            role, sub = field.split(".")
            old = (data.get(role) or {}).get(sub)
            data.setdefault(role, {})[sub] = value
        else:
            old = data.get(field)
            data[field] = value
        prev = data.setdefault("field_sources", {}).get(field)
        orig = data.setdefault("original_values", {})
        if field not in orig:            # the first reading (OCR / QR / AI), shown on hover in the dashboard
            orig[field] = {"value": old, "source": prev or "extracted"}
        data["field_sources"][field] = source
        gone = RESOLVED_BY_EDIT.get(field, set())
        if field.endswith(".gstin"):
            role = field.split(".")[0]
            data["flags"] = [f for f in data.get("flags", []) if not (f["code"] == "GSTIN_OCR_REPAIRED"
                                                                       and f["msg"].startswith(role))]
        if field in AMOUNT_FIELDS and not any(v == "inferred" for k, v in data["field_sources"].items() if k != field):
            gone = gone | {"AMOUNT_INFERRED"}
        resolved = [f["code"] for f in data.get("flags", []) if f["code"] in gone and f.get("src") != "validate"]
        data["flags"] = [f for f in data.get("flags", []) if f["code"] not in gone or f.get("src") == "validate"]
        if resolved:
            extra = {**extra, "resolved_flags": resolved}
        if field == "items":
            for it in value:
                it["sources"] = {k: source for k in it if k != "sources"}
        notes = data.setdefault("ai_notes", {})
        if source == "ai":
            notes[field] = {"reason": extra.get("reason"), "source": extra.get("source"), "at": _now()}
        new_rev = self._save(bill_id, data)
        self._event(actor, action, bill_id, {"field": field, "old": old, "new": value, "note": note, **extra})
        data = self._revalidate(bill_id, data)
        return {"bill": bill_id, "rev": new_rev, "field": field, "old": old, "new": value,
                "triage": data.get("triage")}

    # ------------------------------------------------------------ AI suggestions

    def offline(self) -> bool:
        """True when the session was extracted with --offline: scans must not leave the machine,
        so no vision reading by the agent."""
        return bool(((self.checks().get("extract") or {}).get("result") or {}).get("offline"))

    @staticmethod
    def normalise(field: str, value: Any) -> Any:
        """Suggested/edited values in their stored form (strings for money, never floats)."""
        if value in (None, ""):
            return value
        if field in AMOUNT_FIELDS:
            return money.fmt(money.to_paise(value))
        if field.endswith(".gstin"):
            return re.sub(r"\s", "", str(value)).upper()
        if field == "invoice_date":
            s = str(value).strip()
            m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", s)
            return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}" if m else s
        if field in TALLY_FIELDS:
            return State._normalise_tally(field, value)
        if field == "charges":
            ch = json.loads(value) if isinstance(value, str) else value
            if not isinstance(ch, list) or not all(isinstance(c, dict) and c.get("amount") not in (None, "")
                                                   for c in ch):
                raise StateError("BAD_VALUE", "charges must be a JSON list of {desc, amount, gst_rate, hsn}")
            out = []
            for c in ch:
                bad = set(c) - CHARGE_KEYS
                if bad:
                    raise StateError("BAD_VALUE", f"unknown charge keys {sorted(bad)}; allowed {sorted(CHARGE_KEYS)}")
                out.append(dict(c, amount=money.fmt(money.to_paise(c["amount"]))))
            return out
        if field == "items":
            items = json.loads(value) if isinstance(value, str) else value
            if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
                raise StateError("BAD_VALUE", "items must be a non-empty JSON list of objects")
            out = []
            for i in items:
                bad = set(i) - ITEM_KEYS
                if bad:
                    raise StateError("BAD_VALUE", f"unknown item keys {sorted(bad)}; allowed {sorted(ITEM_KEYS)}")
                j = dict(i)
                for k in ("rate", "discount", "taxable"):
                    if j.get(k) not in (None, ""):
                        j[k] = money.fmt(money.to_paise(j[k]))
                if j.get("qty") not in (None, ""):
                    j["qty"] = f"{money.dec(str(j['qty'])):.3f}"
                if j.get("gst_rate") not in (None, ""):
                    j["gst_rate"] = str(money.dec(str(j["gst_rate"])).normalize())
                out.append(j)
            return out
        return value

    @staticmethod
    def _normalise_tally(field: str, value: Any) -> Any:
        sub = field.split(".", 1)[1]
        if sub in ("tax_ledgers", "charge_ledgers", "items") and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                raise StateError("BAD_VALUE", f"{field} must be JSON")
        if sub == "mode" and value not in ("accounting_invoice", "item_invoice"):
            raise StateError("BAD_VALUE", "tally.mode is accounting_invoice or item_invoice")
        if sub == "tax_ledgers":
            if not isinstance(value, dict) or set(value) - TAX_HEADS:
                raise StateError("BAD_VALUE", f"tally.tax_ledgers maps {sorted(TAX_HEADS)} to ledger names")
            return {k: (str(v).strip() or None) if v else None for k, v in value.items()}
        if sub == "charge_ledgers":
            if not isinstance(value, list):
                raise StateError("BAD_VALUE", "tally.charge_ledgers is a list (one ledger per charge)")
            return [(str(v).strip() or None) if v else None for v in value]
        if sub == "items":
            if not isinstance(value, list) or not all(isinstance(i, dict) and not set(i) - TALLY_ITEM_KEYS
                                                      for i in value):
                raise StateError("BAD_VALUE", f"tally.items is a list of {sorted(TALLY_ITEM_KEYS)}")
            return [{k: (str(i.get(k)).strip() or None) if i.get(k) else None for k in sorted(TALLY_ITEM_KEYS)}
                    for i in value]
        return str(value).strip() if value not in (None, "") else None

    def record_post(self, bill_id: str, post: dict) -> None:
        """System: the outcome of `tia tally post` for one bill (posted / failed / unknown). Posted bills keep their
        approval; a failed or unknown post can be reopened by the user."""
        with self.tx():
            row = self._row(bill_id)
            data = json.loads(row["data"])
            data["post"] = post
            status = "posted" if post["status"] == "posted" else row["status"]
            self._save(bill_id, data, status=status, bump=False)
            self._event("system", f"post_{post['status']}", bill_id, post)

    def record_copy_post(self, bill_id: str, post: dict) -> None:
        """System: the outcome of a post to the TRIAL COPY. The bill stays approved (it can still go to the live
        company); the copy result is kept apart from `post`."""
        with self.tx():
            row = self._row(bill_id)
            data = json.loads(row["data"])
            data["copy_post"] = post
            self._save(bill_id, data, bump=False)
            self._event("system", f"copy_post_{post['status']}", bill_id, post)

    def suggest(self, bill_id: str, field: str, value: Any, reason: str, *, actor: str = "ai",
                source: str | None = None, replace: bool = False) -> dict:
        """The AI's / system's only write: a pending suggestion. Never changes the bill, its
        status or its revision; nothing is re-validated until the user accepts it."""
        if actor == "user":
            raise StateError("BAD_ACTOR", "the user edits fields directly; suggestions come from the AI or system")
        source = source or actor
        if source not in SUGGESTION_SOURCES:
            raise StateError("BAD_SOURCE", f"source must be one of {sorted(SUGGESTION_SOURCES)}")
        if source == "agent_vision" and self.offline():
            raise StateError("OFFLINE_SESSION", "this session was extracted with --offline: scans must not leave "
                                                "the machine, so no vision reading (enter values in the dashboard)")
        if field not in EDITABLE:
            raise StateError("NOT_EDITABLE", f"field {field!r} cannot be suggested; editable: "
                                             + ", ".join(sorted(EDITABLE)))
        if not (reason or "").strip():
            raise StateError("REASON_REQUIRED", "a suggestion needs a reason the user can check")
        value = self.normalise(field, value)
        with self.tx() as db:
            row = self._row(bill_id)
            prev = db.execute("SELECT id FROM suggestions WHERE bill_id=? AND field=? AND status='pending'",
                              (bill_id, field)).fetchall()
            if prev and not replace:
                raise StateError("SUGGESTION_EXISTS", f"bill {bill_id} already has pending suggestion "
                                 f"#{prev[0]['id']} for {field}; one per field (use --replace to supersede it)")
            for p in prev:
                db.execute("UPDATE suggestions SET status='superseded', decided_at=? WHERE id=?", (_now(), p["id"]))
            sid = self._insert_suggestion(bill_id, field, value, reason, actor, source,
                                          superseded=[p["id"] for p in prev])
            return {"suggestion": sid, "bill": bill_id, "field": field, "value": value, "source": source,
                    "status": "pending"}

    def prefill(self, bill_id: str, field: str, value: Any, reason: str, *, actor: str = "ai",
                source: str | None = None) -> dict:
        """The AI's write: a reading (scan) or a Tally-side default (mapping/history) put straight into the field,
        marked source "ai" (highlighted in the dashboard) with its reason. It never approves: the user's Approve
        click confirms every value shown, and the approval event lists the AI values it confirmed.

        Refused when the user already set this field (their value is never overwritten: tell them in chat) or the
        bill is not in review (an approved bill is never changed by the AI)."""
        if actor == "user":
            raise StateError("BAD_ACTOR", "the user edits fields directly")
        source = source or actor
        if source not in SUGGESTION_SOURCES:
            raise StateError("BAD_SOURCE", f"source must be one of {sorted(SUGGESTION_SOURCES)}")
        if source == "agent_vision" and self.offline():
            raise StateError("OFFLINE_SESSION", "this session was extracted with --offline: scans must not leave "
                                                "the machine, so no vision reading (enter values in the dashboard)")
        if not (reason or "").strip():
            raise StateError("REASON_REQUIRED", "a pre-filled value needs a reason the user can check")
        with self.tx() as db:
            row = self._row(bill_id)
            if row["status"] != "review":
                raise StateError("BAD_STATUS", f"bill {bill_id} is {row['status']}; the AI changes only bills in review")
            fs = (json.loads(row["data"]).get("field_sources") or {}).get(field)
            if fs == "user" or (isinstance(fs, str) and fs.endswith("_accepted")):
                raise StateError("USER_VALUE", f"the user set {field} on bill {bill_id}; it is never overwritten. "
                                               "Tell the user in chat what you read instead")
            for p in db.execute("SELECT id FROM suggestions WHERE bill_id=? AND field=? AND status='pending'",
                                (bill_id, field)).fetchall():
                db.execute("UPDATE suggestions SET status='superseded', decided_at=? WHERE id=?", (_now(), p["id"]))
            r = self._apply_edit(bill_id, row["rev"], field, value, None, "ai", "prefilled",
                                 {"reason": reason.strip(), "source": source}, actor=actor)
            return {**r, "status": "prefilled", "source": source}

    def _insert_suggestion(self, bill_id: str, field: str, value: Any, reason: str, actor: str, source: str,
                           superseded: list[int] | None = None) -> int:
        """Inside the caller's transaction."""
        rev = self._row(bill_id)["rev"]
        cur = self.db.execute("INSERT INTO suggestions (bill_id, field, value, reason, actor, source, bill_rev, "
                              "created_at) VALUES (?,?,?,?,?,?,?,?)",
                              (bill_id, field, json.dumps(value, ensure_ascii=False), reason.strip(), actor, source,
                               rev, _now()))
        sid = int(cur.lastrowid)
        self._event(actor, "suggested", bill_id, {"suggestion": sid, "field": field, "value": value,
                                                  "source": source, "reason": reason.strip(),
                                                  **({"superseded": superseded} if superseded else {})})
        return sid

    def suggestions(self, bill_id: str | None = None, status: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM suggestions WHERE 1=1", []
        if bill_id:
            q, args = q + " AND bill_id=?", args + [bill_id]
        if status:
            q, args = q + " AND status=?", args + [status]
        return [dict(r, value=json.loads(r["value"])) for r in self.db.execute(q + " ORDER BY id", args)]

    def decide_suggestion(self, sid: int, rev: int, *, accept: bool, actor: str) -> dict:
        self._require_user(actor, "accept or reject a suggestion")
        with self.tx() as db:
            s = db.execute("SELECT * FROM suggestions WHERE id=?", (sid,)).fetchone()
            if not s or s["status"] != "pending":
                raise StateError("NO_SUCH_SUGGESTION", f"suggestion {sid} is not pending")
            db.execute("UPDATE suggestions SET status=?, decided_at=? WHERE id=?",
                       ("accepted" if accept else "rejected", _now(), sid))
            if accept:
                label = {"agent_vision": "agent_vision", "system": "system_suggestion"}.get(s["source"] or "",
                                                                                           "ai_suggestion")
                r = self._apply_edit(s["bill_id"], rev, s["field"], json.loads(s["value"]), None,
                                     f"{label}_{sid}_accepted", "suggestion_accepted",
                                     {"suggestion": sid, "reason": s["reason"]})
                return {**r, "suggestion": sid, "status": "accepted"}
            self._check_rev(self._row(s["bill_id"]), rev)
            self._event("user", "suggestion_rejected", s["bill_id"], {"suggestion": sid, "field": s["field"]})
            return {"suggestion": sid, "status": "rejected", "bill": s["bill_id"]}

    # ------------------------------------------------------------ help / checks / log

    def set_not_stock(self, bill_id: str, *, confirm: bool, actor: str) -> dict:
        """The user's one-time answer, per supplier and company: this supplier's goods are expenses/consumables,
        not stock (an accounting invoice in an inventory company). Stored in the per-company mapping; later
        bills from the supplier reuse it. Only a dashboard click (actor user) sets or withdraws it."""
        self._require_user(actor, "confirm that a supplier's goods are not stock")
        from . import gstin as G
        from . import mapping
        b = self.bill(bill_id)
        g = G.normalize((b.get("seller") or {}).get("gstin") or "")
        if not G.is_valid(g):
            raise StateError("SELLER_GSTIN_INVALID", "the bill's seller GSTIN must be valid first")
        if not self.firm:
            raise StateError("SESSION_NOT_LOCKED", "the session's firm profile is not locked")
        rec = {"value": "not_stock", "confirmed_by": "user", "at": _now(), "session": self.session,
               "bill": bill_id, "invoice_no": b.get("invoice_no"),
               "text": "these are expenses/consumables, not stock"} if confirm else None
        mapping.set_stock_treatment(self.firm["company_guid"], self.firm["company_name"], g,
                                    (b.get("seller") or {}).get("name"), rec)
        with self.tx():
            eid = self._event(actor, "supplier_not_stock_confirmed" if confirm else "supplier_not_stock_withdrawn",
                              bill_id, {"seller_gstin": g, "company_guid": self.firm["company_guid"]})
        return {"supplier": g, "stock_treatment": rec, "event_id": eid}

    def help_requested(self, bill_id: str | None, context: dict) -> dict:
        with self.tx():
            eid = self._event("user", "help_requested", bill_id, context)
        what = context.get("code") or context.get("field") or context.get("topic") or "this"
        line = (f"Help with {what} on bill {bill_id} (event #{eid}, session {self.session})"
                if bill_id else f"Help with {what} (event #{eid}, session {self.session})")
        return {"event_id": eid, "message": line}

    def _set_check(self, name: str, ok: bool, result: Any) -> None:
        self.db.execute("INSERT INTO checks (name, at, ok, result) VALUES (?,?,?,?) ON CONFLICT(name) DO UPDATE "
                        "SET at=excluded.at, ok=excluded.ok, result=excluded.result",
                        (name, _now(), int(ok), json.dumps(result, ensure_ascii=False, default=str)))

    def record_check(self, name: str, ok: bool, result: Any, *, summary: Any = None) -> None:
        with self.tx():
            self._set_check(name, ok, result)
            self._event("system", f"check:{name}", None, {"ok": ok, **({"summary": summary} if summary else {})})

    def checks(self) -> dict[str, dict]:
        return {r["name"]: {"at": r["at"], "ok": bool(r["ok"]), "result": json.loads(r["result"] or "null")}
                for r in self.db.execute("SELECT * FROM checks")}

    def events(self, since: int = 0, limit: int = 500, bill_id: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM events WHERE id>?", [since]
        if bill_id:
            q, args = q + " AND bill_id=?", args + [bill_id]
        rows = self.db.execute(q + " ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
        return [dict(r, payload=json.loads(r["payload"]) if r["payload"] else None) for r in reversed(rows)]

    # ------------------------------------------------------------ views

    def overview(self) -> dict:
        bills = self.bills()
        by_status: dict[str, int] = {s: 0 for s in STATUSES}
        for b in bills:
            by_status[b["status"]] = by_status.get(b["status"], 0) + 1
        live = [b for b in bills if b["status"] not in ("skipped", "rejected")]

        def tot(key, rows):
            return money.fmt(sum(money.to_paise(b[key]) for b in rows if b.get(key) not in (None, "")))
        blockers = [{"bill": b["id"], "pages": b.get("pages"), "code": f["code"], "msg": f["msg"]}
                    for b in live if b["status"] == "review" for f in self.blockers(b)]
        by_triage = {"auto_ok": 0, "needs_review": 0, "blocked": 0, "not_validated": 0}
        for b in bills:
            if b["status"] == "review":
                t = b.get("triage") or "not_validated"
                by_triage[t] = by_triage.get(t, 0) + 1
        return {
            "session": self.session, "profile_hash": self.profile_hash, "version": self.version(),
            "bills": len(bills), "by_status": by_status, "by_triage": by_triage,
            "pages": sorted({p for b in bills for p in b.get("pages", [])}),
            "totals": {k: tot(k, live) for k in ("taxable_total", "cgst", "sgst", "igst", "cess", "total")},
            "approved_total": tot("total", [b for b in bills if b["status"] == "approved"]),
            "blockers": blockers,
            "pending_suggestions": len(self.suggestions(status="pending")),
            "checks": {k: {"at": v["at"], "ok": v["ok"]} for k, v in self.checks().items()},
        }

    def summary(self, last: int = 20) -> dict:
        """What the agent reads first when the user asks for help."""
        ov = self.overview()
        need = [{"bill": b["id"], "pages": b.get("pages"), "invoice_no": b.get("invoice_no"),
                 "triage": b.get("triage"),
                 "seller": (b.get("seller") or {}).get("name"), "total": b.get("total"),
                 "blockers": [f["code"] for f in self.blockers(b)],
                 "warnings": [f["code"] for f in b.get("flags", []) if f.get("severity") == "warn"]}
                for b in self.bills() if b["status"] == "review"]
        helps = [e for e in self.events(limit=200) if e["action"] == "help_requested"]
        return {**ov, "needs_review": need[:50], "needs_review_count": len(need),
                "open_help_requests": helps[-5:], "recent_events": self.events(limit=last)}

    def export_invoices_json(self) -> Path:
        """invoices.json snapshot in the spec schema (for tools that read files)."""
        out = session_dir(self.session) / "invoices.json"
        data = {"schema": 1, "session": self.session, "exported_at": _now(), "profile_hash": self.profile_hash,
                "invoices": [{k: v for k, v in b.items() if k != "updated_at"} for b in self.bills()]}
        out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return out
