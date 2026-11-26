"""E-invoice signed QR -> JWT payload.

The IRP's signed QR holds a JWT whose payload carries SellerGstin, BuyerGstin, DocNo, DocTyp,
DocDt, TotInvVal, ItemCnt, MainHsnCode, Irn, IrnDt. Read exactly; amounts parsed as Decimal
(never float). The signature is not verified here (that needs the IRP's public key); the
values are cross-checked against the printed bill in validation instead.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

import cv2
import numpy as np
import zxingcpp

from . import money

# A signed e-invoice QR is roughly version 25-30 (117-137 modules). Used only to estimate
# pixels per module when zxing finds the symbol but cannot decode it.
EINVOICE_QR_MODULES = 117
MIN_PX_PER_MODULE = 2.0


@dataclass
class QrResult:
    status: str                       # decoded | unreadable | not_found | not_einvoice
    payload: dict | None = None
    px_per_module: float | None = None
    message: str = ""
    other_codes: list[str] = field(default_factory=list)


def decode_jwt_payload(text: str) -> dict | None:
    parts = text.strip().split(".")
    if len(parts) != 3:
        return None
    seg = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        outer = json.loads(base64.urlsafe_b64decode(seg), parse_float=Decimal)
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(outer, dict):
        return None
    data = outer.get("data", outer)
    if isinstance(data, str):
        try:
            data = json.loads(data, parse_float=Decimal)
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) and ("Irn" in data or "SellerGstin" in data) else None


def _side(position) -> float:
    s = str(position).split()
    pts = [tuple(int(v) for v in p.split("x")) for p in s]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return max(max(xs) - min(xs), max(ys) - min(ys))


def _attempts(img: np.ndarray):
    gray = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    yield "native", gray, 1.0
    up = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    yield "upscale2x", up, 2.0
    yield "threshold", cv2.adaptiveThreshold(up, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                             cv2.THRESH_BINARY, 31, 10), 2.0


def read_einvoice_qr(img: np.ndarray) -> QrResult:
    seen_unreadable: list[float] = []
    others: list[str] = []
    for _name, cand, scale in _attempts(img):
        for b in zxingcpp.read_barcodes(cand, formats=zxingcpp.BarcodeFormat.QRCode, return_errors=True):
            if b.valid:
                payload = decode_jwt_payload(b.text)
                if payload:
                    return QrResult("decoded", payload)
                if b.text and b.text not in others:
                    others.append(b.text[:200])
            else:
                seen_unreadable.append(_side(b.position) / scale)
    if seen_unreadable:
        ppm = round(max(seen_unreadable) / EINVOICE_QR_MODULES, 2)
        msg = "A QR code was found but could not be read."
        if ppm < MIN_PX_PER_MODULE:
            msg += (f" It is about {ppm} pixels per module; at least {MIN_PX_PER_MODULE:g} are needed. "
                    "Rescan this bill at 300 DPI to read the e-invoice QR exactly.")
        return QrResult("unreadable", px_per_module=ppm, message=msg, other_codes=others)
    if others:
        return QrResult("not_einvoice", message="QR found, but it is not a signed e-invoice QR (e.g. a UPI code).",
                        other_codes=others)
    return QrResult("not_found")


def _iso_date(s: str | None) -> str | None:
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def einvoice_fields(payload: dict) -> dict:
    """QR payload -> invoices.json fields (amounts as strings)."""
    total = payload.get("TotInvVal")
    return {
        "seller_gstin": (payload.get("SellerGstin") or "").upper() or None,
        "buyer_gstin": (payload.get("BuyerGstin") or "").upper() or None,
        "invoice_no": payload.get("DocNo"),
        "invoice_date": _iso_date(payload.get("DocDt")),
        "doc_type": payload.get("DocTyp"),
        "total": money.fmt(money.to_paise(str(total))) if total is not None else None,
        "item_count": int(payload["ItemCnt"]) if payload.get("ItemCnt") is not None else None,
        "main_hsn": str(payload.get("MainHsnCode") or "") or None,
        "irn": payload.get("Irn"),
        "irn_date": payload.get("IrnDt"),
    }
