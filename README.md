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
*"install this repo"*. Claude follows `SETUP_FOR_AI.md`, about 10 minutes, seven steps:

1. check this PC (Windows, Python);
2. install the libraries (Claude asks first);
3. connect to TallyPrime;
4. back up your real company (Alt+Y > Backup);
5. make your **trial copy**: shut the company in Tally and tia copies its folder into a separate trial folder
   (`tia copy-company`; or restore your backup into a new folder yourself);
6. open only the copy from that folder and let tia mark it **TRIAL COPY** (one marker ledger, in the copy only,
   after your yes);
7. the privacy notice. Then: *"Ready — say 'start a batch'."*

No test company and no vouchers to type by hand. You can stop at any point and continue later; `tia setup` shows
the checklist.

When setup says you're ready, say one sentence, e.g. *"post the bills in D:\Scans\November"*. Claude reads the
scans, picks the company from the bills' buyer GSTIN and shows you one line to confirm, reads the hard scans,
proposes ledgers from your past entries and opens the review page in your browser. Bills that need a look come
first; the clean ones (no warnings, every key value read twice, from a supplier you already checked) are approved
with **"Approve all N clean bills"**, still recorded bill by bill as your approval. Every warning and error says in
plain words what is wrong and the exact steps to fix it. Nothing is posted until you say **post**.

## Safety order: copy first

**1. Your first batch goes to the trial copy.** tia's posting rules were proven on a live TallyPrime and ship with
it. On your PC, the first bill of each kind (accounting invoice, accounting invoice into a ledger without HSN,
item invoice, item invoice with freight) is posted **alone** to the copy and read back: amounts, Dr/Cr, stock
movement, GST status "Included". Claude then asks you to open it in the **Day Book** and read the total back.
Only when you say it is right does the rest of that kind post. If anything is wrong, nothing else posts.

**2. Never load the copy and the live company at the same time.** They have the same company GUID; tia refuses
to post while both are open.

**3. Then your live books.** tia posts to the live company only when (a) a Tally backup of it (Alt+Y > Backup) was
recorded in the last 24 hours and (b) every kind of bill in the batch has passed its trial on the copy. A bill
posted to the copy stays approved, so the same batch can go live afterwards.

If your TallyPrime is a different version from the one the rules were proven on, tia shows a one-line note (not a
block): the trial posts on the copy are the check.

An optional "advanced check" (calibration on a separate test company) is still there for unusual setups; see
`SETUP_FOR_AI.md`.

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
  take their GST rate "as per company/group".
- The trial-copy marker, the restore-folder checks, `tia copy-company` (copying a shut company's folder and telling
  which folder Tally has open), reading the TallyPrime release, and the "Specify Path" label for loading a company
  from another folder are new in v0.4/v0.4.1 and were tested against a simulated Tally only; tell us if your Tally
  behaves differently.
- The `tia start` company match needs the bills' buyer GSTIN to be readable; otherwise Claude asks you which company.

## Reporting a problem

Open an issue using the template. **Never attach scans, and never paste GSTINs, party names or amounts from real
bills**: describe what you did, the message and the code shown under Details, and what went wrong.

## For contributors

Run the tests with `.venv\Scripts\python -m pip install -e .[dev]` and `.venv\Scripts\python -m pytest`.
Turn on the safety hook once per clone: `git config core.hooksPath .githooks` (it refuses files from `state/`,
`out/`, `logs/` and any PDF or image).
