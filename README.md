# tally-invoice-agent (tia)

> ## ⚠️ **Beta — use only on a backup copy of your company until you've verified results.**

**For AI assistants: start here → [SETUP_FOR_AI.md](SETUP_FOR_AI.md)**

Turns scanned GST purchase bills into TallyPrime Purchase vouchers, with a person checking every bill
before anything is posted.

## What it does

1. **Reads the scans.** You give it a PDF (or a folder of PDFs/images) of purchase bills. It splits them into
   bills, reads the e-invoice QR code where there is one, and reads the rest with OCR. Claude (the AI) reads the
   hard ones (faded, handwritten) and fills in what it saw, with a note for each value.
2. **Checks every bill.** GSTINs (check digit, and optionally the GST portal), the bill's own arithmetic,
   amount in words, your firm's GSTIN and state, duplicates in the batch and in Tally, the financial year.
   Problems are shown in plain words; a red one stops the bill.
3. **You review, one bill per screen.** A local web page shows the scan next to the values. Highlighted values
   came from the AI or were proposed automatically: check them against the scan, change anything with a click,
   then **Approve** (A) or **Reject** (R). Only your click approves a bill; the AI cannot.
   After you approve a supplier's first bill, tia remembers where that supplier prints the invoice number, date
   and totals, and reads its later bills there too ("Read using saved layout from …").
4. **Chooses the Tally side.** Supplier ledger, purchase ledger, tax ledgers, stock items and godowns are
   proposed from your company's own past entries, and you confirm them. If you book a supplier's goods as
   expenses rather than stock, you confirm that once for that supplier.
5. **Posts to Tally only when you say "post"**, and asks once more ("Post N vouchers to <Company>? (yes/no)").
   After posting it reads every voucher back from Tally and checks amounts, tax split, GST status and stock.
6. **Reports.** An Excel workbook of what was read, changed, overridden and posted, plus an audit log.

## Quick start (Windows)

You need:

- **Python 3.10 or newer** from python.org (tick "Add python.exe to PATH" in the installer).
- **TallyPrime** with its HTTP server on: F1 (Help) › Settings › Connectivity › Client/Server configuration:
  *TallyPrime acts as* **Both**, *Port* **9000**. Restart TallyPrime and open your company.
- **Claude Code** (Anthropic's AI assistant for the terminal): see the official install guide on
  docs.anthropic.com. You need a Claude account.

**The easy way:** open Claude Code on the PC where TallyPrime runs, paste the link to this repository and say
*"install this repo"*. Claude follows `SETUP_FOR_AI.md`: it explains every step, asks before installing anything,
and walks you through Tally's HTTP server, the test company and calibration, your backup and the privacy notice.
You can stop at any point and continue later; `tia setup` shows the checklist.

When setup says you're ready, just say *"start a batch"*. Claude follows the playbook in `CLAUDE.md`: it asks you
to confirm your firm's details, runs the checks, gives you the link to the review page and tells you what it
could not read. Nothing is posted until you say **post**.

**Daily backup rule:** tia refuses to post to (or create ledgers in) a real company unless a Tally backup of it
(Alt+Y > Backup) was recorded in the last 24 hours. The test company is exempt.

## Safety order

**1. Create an empty TEST company in TallyPrime and run the calibration there first** (Claude walks you through
it: it posts a few test vouchers and checks how your Tally stores them). Posting is refused until calibration
has passed on your Tally.

**2. Back up your real company and restore the backup into a SEPARATE data folder. Never load the copy and the
live company at the same time: they have the same company GUID.**

**3. Run your first real batch on that copy, then check it in Tally: Day Book, the GST Tax Analysis of each
voucher, and the Stock Summary.**

**4. Only after that, use it on your live books.**

## Data privacy

- **All data stays on your machine.** Scans, extracted bills, review decisions (`state/`), reports (`out/`) and
  the Tally request log (`logs/`) are local folders and are excluded from git. Saved supplier layouts
  (`state/layouts.json`) and supplier ledger choices (`state/mappings/`) stay there too.
- **The review page is local only:** it listens on 127.0.0.1 with a random token in the link; nobody else on
  your network can open it.
- **Scan images are read by Claude, which means they are sent to Anthropic.** If a client's policy does not
  allow that, extract with `--offline`: then no page image is sent and you type the values the OCR could not
  read yourself.
- Bank account numbers, IFSC codes and passwords are masked in the Tally log.

## Licence

Free to use and to test. **Redistribution, modified versions or commercial reuse need the author's written
permission** (open an issue to ask). See `LICENSE`. No warranty: every posted voucher must be checked by a
qualified person.

## Known limits (beta)

- **GSTIN status and GSTR-2B checks need GSTPilot's `gstp` tool**, which is optional and **not included**.
  Without it, GSTINs are checked by their check digit only.
- **Freight is not added to stock value.** Freight on an item invoice is posted to its own ledger (inside the
  GST base); it is not apportioned to the stock items.
- **Receipt Notes are not supported** (a bill against a receipt note is detected and you are warned; it is not
  linked).
- **Ledgers with GST switched off are refused** for accounting invoices (the GST would fall outside your
  returns): choose a ledger with GST details, or update the ledger in Tally first.
- Also refused for now: freight/charges in accounting-invoice mode, cost-centre allocation, and ledgers that
  take their GST rate "as per company/group". Purchase ledgers with a blank HSN are refused until the optional
  blank-HSN calibration step has passed on your Tally.
- Creating the calibration masters (unit, godown, stock item) on the test company has been tested against a
  simulated Tally only; if your Tally rejects one, create it by hand as the list shows and run the step again.

## Reporting a problem

Open an issue using the template. **Never attach scans, and never paste GSTINs, party names or amounts from real
bills**: describe what you did, the error code shown, and what went wrong.

## For contributors

Run the tests with `.venv\Scripts\python -m pip install -e .[dev]` and `.venv\Scripts\python -m pytest`.
Turn on the safety hook once per clone: `git config core.hooksPath .githooks` (it refuses files from `state/`,
`out/`, `logs/` and any PDF or image).
