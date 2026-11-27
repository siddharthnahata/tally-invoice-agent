# Changelog

## v0.4.1-beta (2026-11-27)

- easier start without safety loss
  - tia copy-company: copies the shut company's data folder into a separate trial folder and says exactly how to load it; marks it TRIAL COPY after your yes, never in the live folder
  - tia start: "post the bills in <folder>" picks the company from the bills' buyer GSTIN and asks one line; asks only if none or several match
  - dashboard: bills that need a look first; "Approve all N clean bills" (one click, recorded per bill as your approval)
  - TRIAL COPY: the ledgers a batch needs are one list, created with the same yes as the post
  - every error and warning: a plain sentence plus exact fix steps; codes only under Details
  - the TallyPrime release is read from Tally where possible and shown with the tally.exe file version

## v0.4.0-beta (2026-11-27)

- Copy-first: built-in posting profile, trial posts on a restored TRIAL COPY, 7-step setup; calibration optional

## v0.3.0-beta (2026-11-26)

- Calibration for new installs: voucher dates inside the test company's current period (no fixed October 2026, no 1-Apr-2026 books rule); tia tally calibrate-masters lists and creates the calibration unit, godown, stock item and ledgers on the TEST company only, after a yes; optional blank-HSN step (CAL-ACC/008, pass only if GST status Included; LEDGER_HSN_NOT_CALIBRATED until then); --step guide prints the two hand-typed reference vouchers with their real dates. Supplier layout memory: after a supplier's first bill approved on its own, later bills are read at the saved positions; the AI re-reads only flagged fields; dashboard shows 'Read using saved layout from <date>'; tia layout list/forget. Stock / not-stock per supplier: goods booked as an accounting invoice in an inventory company need a one-time dashboard confirmation per supplier, stored in the company mapping. Backup gate kept on tia tally masters --confirm.

## v0.2.0-beta (2026-11-26)

- First-run onboarding (SETUP_FOR_AI.md, tia setup checklist), daily backup gate for real companies, old prototype removed.

## v0.1.0-beta (2026-11-26)

- First public beta: scan reading, validation, one-bill review dashboard, calibrated posting to TallyPrime (accounting and item invoices) with read-back, Excel report.
