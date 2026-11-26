# Scanned GST Invoice Extractor (local, CPU-only)

```
PDF ──► page image ──► e-invoice QR ──┐
                   └─► OCR (RAM) ─────┴─► layout router ─► template parser ─► validation ─► Excel
                                              │                                   │
                                              └─ unknown/handwritten ─► Review queue (VLM or human)
```

## Run
```bash
pip install -r requirements.txt
python pipeline.py purchase.pdf invoices.xlsx
```
About 6–8 s per page on a 2-core CPU. Models load into RAM (RapidOCR ≈ 15 MB of ONNX weights).

## Files
| File | Purpose |
|---|---|
| `pipeline.py` | Page extraction, QR decode, OCR, routing, validation, Excel export |
| `tally_parser.py` | Parser for Tally-style GST e-invoices: field regexes plus arithmetic solving |
| `gstin.py` | GSTIN format check, mod-36 check digit, OCR repair of digit/letter mix-ups (O↔0, E↔8, I↔1…) |

## How accuracy is enforced (the important part)
OCR text is never trusted on its own. A row is marked **High** only when independent signals agree:
1. qty × rate = taxable value
2. taxable × GST rate = CGST/SGST
3. taxable + tax ± round-off = printed total
4. **amount in words** (parsed back to a number) = total, and tax in words = total tax
5. GSTIN passes its check digit, and the state codes decide CGST+SGST vs IGST

Anything else goes to the **Review queue**.
Never "fix" a GSTIN by recomputing its check digit. That makes any misread look valid.

## Results on the 58-page test PDF (phone scans, ~650 px wide)
* QR decoded: **0 / 58**. The e-invoice QR is about 1 px per module at this resolution. **Rescan at 300 DPI** and the QR alone gives exact GSTINs, invoice number, date, total and IRN.
* OCR + rules, compared with a human-checked answer key on 52 Kestrel invoices:
  invoice no 44/52, taxable 41/52, total 41/52, quantity 39/52.
* With the strict gate (all checks + both GSTINs read), only 2/58 pages are auto-approved; the rest go to review.
  Nothing wrong slips through as High, but at this scan quality the review step does most of the work.
* 4 non-template bills (3 handwritten, incl. one in Hindi) → review queue as designed.

## Next upgrades (in order of payoff)
1. **Better input**: 300 DPI scans, so the QR becomes readable. Largest single gain.
2. **Stronger OCR model**: replace `RapidOCR` in `ocr()` with PaddleOCR-VL / GLM-OCR (~1B params, fits in RAM).
3. **VLM for the review queue**: Qwen2.5-VL-3B (4-bit, ~3 GB RAM) returns JSON for handwritten bills.
   The same validation layer then checks its answer.
4. Add parsers per seller template, and route by seller GSTIN.
5. Line-item table extraction for multi-item invoices (PP-StructureV3 table mode).
