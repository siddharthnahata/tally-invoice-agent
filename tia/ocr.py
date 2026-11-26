"""Pluggable OCR. Default RapidOCR (CPU, ~15 MB ONNX models, runs fully offline).

--ocr rapid       RapidOCR (default)
--ocr paddle-vl   PaddleOCR-VL / similar VLM OCR, if installed
--ocr none        no OCR: QR only, everything else left for the agent vision pass / human
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import cv2
import numpy as np

MIN_WIDTH = 1500  # scans narrower than this are upscaled 2x before OCR


@dataclass(frozen=True)
class Word:
    text: str
    conf: float
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def h(self) -> float:
        return self.y1 - self.y0

    def to_json(self) -> list:
        return [self.text, round(self.conf, 3), round(self.x0, 1), round(self.y0, 1), round(self.x1, 1),
                round(self.y1, 1)]

    @classmethod
    def from_json(cls, v: list) -> "Word":
        return cls(v[0], v[1], v[2], v[3], v[4], v[5])


class OcrUnavailable(RuntimeError):
    pass


def prepare(img: np.ndarray) -> tuple[np.ndarray, float]:
    if img.shape[1] < MIN_WIDTH:
        return cv2.resize(img, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC), 2.0
    return img, 1.0


def _from_quads(items, scale: float) -> list[Word]:
    out = []
    for quad, text, conf in items:
        xs = [p[0] for p in quad]
        ys = [p[1] for p in quad]
        out.append(Word(str(text), float(conf), min(xs) / scale, min(ys) / scale, max(xs) / scale,
                        max(ys) / scale))
    return out


class RapidEngine:
    name = "rapid"

    def __init__(self):
        try:
            from rapidocr_onnxruntime import RapidOCR  # 1.x: result, elapse = engine(img)
            self._engine, self._v = RapidOCR(), 1
        except ImportError:
            try:
                from rapidocr import RapidOCR  # 3.x: result.boxes / txts / scores
                self._engine, self._v = RapidOCR(), 3
            except ImportError as e:
                raise OcrUnavailable("RapidOCR is not installed: pip install rapidocr_onnxruntime") from e

    def __call__(self, img: np.ndarray) -> list[Word]:
        prepared, scale = prepare(img)
        if self._v == 1:
            res, _ = self._engine(prepared)
            return _from_quads(res or [], scale)
        r = self._engine(prepared)
        if r.boxes is None:
            return []
        return _from_quads(zip(r.boxes.tolist(), r.txts, r.scores), scale)


class PaddleVLEngine:
    name = "paddle-vl"

    def __init__(self):
        try:
            from paddleocr import PaddleOCR  # noqa: F401
        except ImportError as e:
            raise OcrUnavailable("PaddleOCR is not installed. Install paddleocr (and paddlepaddle) "
                                 "to use --ocr paddle-vl, or use the default --ocr rapid.") from e
        from paddleocr import PaddleOCR
        self._engine = PaddleOCR(use_angle_cls=True, lang="en")

    def __call__(self, img: np.ndarray) -> list[Word]:  # pragma: no cover - optional dependency
        prepared, scale = prepare(img)
        res = self._engine.ocr(prepared)
        items = [(line[0], line[1][0], line[1][1]) for page in (res or []) for line in (page or [])]
        return _from_quads(items, scale)


class NoOcr:
    name = "none"

    def __call__(self, img: np.ndarray) -> list[Word]:
        return []


ENGINES: dict[str, Callable[[], object]] = {"rapid": RapidEngine, "paddle-vl": PaddleVLEngine, "none": NoOcr}


def get_engine(name: str):
    if name not in ENGINES:
        raise OcrUnavailable(f"unknown OCR engine {name!r}; choose one of {', '.join(ENGINES)}")
    return ENGINES[name]()


def lines(words: list[Word], tol: float = 0.6) -> list[list[Word]]:
    """Group words into visual lines (by vertical centre), each sorted left to right."""
    rows: list[list[Word]] = []
    for w in sorted(words, key=lambda w: (w.cy, w.x0)):
        if rows:
            last = rows[-1]
            ref_cy = sum(x.cy for x in last) / len(last)
            ref_h = max(1.0, sum(x.h for x in last) / len(last))
            if abs(w.cy - ref_cy) <= tol * ref_h:
                last.append(w)
                continue
        rows.append([w])
    return [sorted(r, key=lambda w: w.x0) for r in rows]


def line_text(row: list[Word]) -> str:
    return " ".join(w.text for w in row)
