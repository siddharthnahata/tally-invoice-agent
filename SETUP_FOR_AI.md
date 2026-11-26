# SETUP_FOR_AI.md: first install, the AI assistant's script

You are an AI assistant (Claude Code or Claude desktop). A user, usually a Chartered Accountant or their staff,
has pasted a link to this repository and said something like "install this repo". Follow this script. After
setup, `CLAUDE.md` is your playbook for the daily work.

## How to behave during setup

- **Before each step, explain in two or three plain sentences what it is and why it matters.** No jargon
  ("a private Python folder for this tool", not "venv").
- **Wait for the user** whenever they must do something in Tally or Windows, or decide something. Ask one thing at a
  time, and confirm it worked before moving on.
- **Never skip a MANDATORY step**, even if the user asks you to hurry. Explain why it exists. A RECOMMENDED step
  may be skipped only with the user's reason: `tia setup skip --step N --reason "<their words>"`.
- **Ask before every install**, with one line on why it is needed. Never install anything the user has not
  approved.
- Never type, ask for or see passwords (Tally, GST portal, email). Never write to a real company during setup.
- Setup is resumable. The checklist lives in `state/setup.json`. If the user stops, the next time they come back
  run `python -m tia setup` (or `tia setup` once installed) and continue from the step it names as `next`.
- Every command prints one JSON line (`ok`, and `code` + `error` on failure). The human-readable checklist goes to
  stderr: show it to the user.
- **Always run commands from the repository folder** (the checklist and all data live under it).

At the start, say once: *"Please use a test company or take a Tally backup before the first live post. Setup will
walk you through both."*

## Step 0: get the code (only if it is not on this PC yet)

1. Ask where to keep it (suggest a short path such as `D:\tia`). Explain: "this folder will also hold your
   working files: scans you process, review decisions and reports. Nothing is uploaded from it."
2. If `git --version` works: `git clone <link> <folder>`. If not, ask: install Git (`winget install Git.Git`), or
   download the ZIP from the GitHub page (green **Code** button > **Download ZIP**) and extract it. Let them choose.
3. `cd` into the folder.

## Step 1: MANDATORY, environment

Say: "tia must run on the same Windows computer as TallyPrime: it talks to Tally at that computer's own address
and shows the review page only there."

- `python --version`. If Python is missing or older than 3.10: ask to install it (one line: "tia is written in
  Python"). Either the user installs from python.org (tick **Add python.exe to PATH**), or, if they agree,
  `winget install Python.Python.3.12`. A new Command Prompt may be needed afterwards.
- Run `python -m tia setup`. This works before anything else is installed.
- If step 1 is ✗, read its message to the user and **stop**:
  - A **cloud or web session** (Claude Code on the web, a remote container): tia cannot reach their Tally from
    there. They must install Claude Code on the PC with TallyPrime and start again.
  - **Not Windows / WSL**: run it from a normal Windows Command Prompt or PowerShell on the Tally PC.
  - **SSH**: the review page opens only on the Tally PC. Remote Desktop to that PC is fine.

## Step 2: MANDATORY, install the libraries

1. Ask: "May I create a private Python folder for tia (`.venv`)? It keeps tia's libraries separate from anything
   else on this PC." On yes: `python -m venv .venv`. From now on use `.venv\Scripts\python`.
2. Run `.venv\Scripts\python -m tia setup check --step 2`. Its `missing` list gives each library with `why` and
   `install`. **Ask for each one** ("May I install pymupdf? It opens the scanned PDFs."), and on yes run its
   `install` command with `.venv\Scripts\python` in place of `python`.
3. Ask: "May I install tia itself, so the `tia` command works?" On yes:
   `.venv\Scripts\python -m pip install -e . --no-deps`.
4. `.venv\Scripts\tia setup check --step 2` must show ✓. From here on, `tia` means `.venv\Scripts\tia`.

## Step 3: MANDATORY, connect to TallyPrime

Say: "tia reads ledgers and posts vouchers through TallyPrime's built-in HTTP server. It is off by default."

Guide the user, one screen at a time:
1. Open TallyPrime.
2. **F1 (Help) > Settings > Connectivity > Client/Server configuration.**
3. Set **TallyPrime acts as: Both** and **Port: 9000**. Save (Ctrl+A).
4. Restart TallyPrime when it asks. If Windows asks about the firewall, "Private networks" is enough, because tia
   connects from this same computer.
5. Open (load) a company: Alt+F3 / F3.

Then `tia setup check --step 3`. On ✗, read the message to the user (Tally not answering, or no company open)
and help them fix that one thing.

## Step 4: MANDATORY, an empty TEST company and calibration

Say: "Before tia writes anything to real books, it proves on a throwaway company exactly how your Tally stores
imported vouchers, GST and stock. Posting is blocked until this passes."

### 4a. The user creates the test company (you guide, they type)

1. **Alt+K (Company) > Create.** Name it clearly as a test, e.g. `TIA Test Co` (the name must contain "test").
   State: the same state as the firm they will work on. Any financial year: the calibration vouchers are dated
   inside the company's **current period** in Tally, read when calibration starts (never after today).
2. When asked to enable features, or later with **F11 (Features)**:
   - **Enable Goods and Services Tax (GST): Yes.** Registration: state as above, type Regular, and the same GSTIN as
     the real firm (nothing is filed from a test company).
   - **Maintain inventory: Yes.** **Maintain multiple godowns: Yes.**
3. Load **only** the test company (close the others: F1 > Shut Company) for the first calibration run.
4. The user does **not** create units, godowns, stock items or ledgers by hand: tia lists and creates them in 4b.

`tia setup check --step 4` tells you what is still missing at any point.

### 4b. Calibration (you run the commands; every write needs the user's yes)

Each command prints a PASS/FAIL table. **On any FAIL: show it to the user and stop. Never work around it, never
edit `state/tally_calibration.json`.** Before every `--confirm`, say what it will write and get a yes.

1. `tia session new --company "TIA Test Co" --id CAL`. Show the firm profile and get a yes, then
   `tia session lock --session CAL --confirm`.
2. **Masters.** `tia tally calibrate-masters --session CAL` (writes nothing): show the user the whole list (unit
   `MT` with 3 decimals, godown `Main`, stock item `Lime Stone Chips` HSN 25210090 @5%, the party and purchase/tax/
   round-off ledgers, `Repairs & Maintenance @18%` (SAC 998719), `Freight Inward` (additional expense, GST
   appropriation), `Purchase @18% (blank HSN)`), which exist and which will be created. On yes:
   `tia tally calibrate-masters --session CAL --confirm`. It works **only on the test company** (refused with
   `NOT_TEST_COMPANY` elsewhere) and never changes an existing master: one listed under
   `existing_with_other_settings` is for the user to correct in Tally (or delete and re-run). If `features` shows
   inventory or godowns off, the user switches them on with F11 first.
3. Tell the user what the next command writes **into the test company**: a few test purchase vouchers (references
   starting `CAL-`). On yes: `tia tally calibrate --session CAL --confirm`. Its output `dates.window` says which
   dates the calibration vouchers use. For the period check the user moves Tally's period with **Alt+F2** to dates
   that do **not** include that window (e.g. a later month of the year), then
   `tia tally calibrate --session CAL --step period --confirm`; afterwards they set the period back.
4. Accounting invoices (`--party "Kestrel Chemicals Pvt Ltd"` on each):
   - `tia tally calibrate-acc --session CAL --step guide` prints the **one voucher the user enters by hand**
     (CAL-ACC/004) with its real date. Walk them through it on the voucher screen, one line at a time:
     F9 Purchase → Supplier Invoice No `CAL-ACC/004` and the date shown → Party `Kestrel Chemicals Pvt Ltd` →
     ledger `Repairs & Maintenance @18%` 10,170.00 → Input CGST 915.30 → Input SGST 915.30 → Round Off −0.60 →
     check the total is 12,000.00 → Ctrl+A to save. Then they tell you it is saved.
   - `tia tally calibrate-acc --session CAL --step probe`
   - `tia tally calibrate-acc --session CAL --step acc007 --confirm`
   - The user opens CAL-ACC/007 in Tally, looks at its tax analysis (Ctrl+O on the voucher, or the GST report)
     and tells you the **taxable value** they see. `tia tally calibrate-acc --session CAL --step confirm --bill
     acc007 --taxable <their number>`. **Never type a number they did not read out to you.**
   - `tia tally calibrate-acc --session CAL --step finalize`
   - **Blank-HSN ledgers** (bills with several HSN codes, booked to one purchase ledger without an HSN):
     `tia tally calibrate-acc --session CAL --step blank-hsn --confirm` posts CAL-ACC/008 into
     `Purchase @18% (blank HSN)` and reads it back. It records a pass only if Tally's GST status is **Included**;
     until it passes, such bills are refused with `LEDGER_HSN_NOT_CALIBRATED`. Optional, but recommended.
5. Item invoices (`--party "Kestrel Chemicals Pvt Ltd"` on each):
   - `probe` → `freight --confirm` (show the freight ledger's settings first) → `show` → `item001 --confirm` →
     `item002 --confirm` → `negative`.
   - `multi --confirm --allow-other-companies` needs a second company loaded alongside: ask the user to open any
     other company too (it is only read, never written).
   - `tia tally calibrate-item --session CAL --step guide` prints **CAL-ITEM/004**, entered by hand with its real
     date. Guide them: F9 Purchase, Ctrl+H → **Item Invoice** → Supplier Invoice No `CAL-ITEM/004` and the date →
     Party Kestrel → purchase ledger `Purchase @5% Local` → item `Lime Stone Chips`, godown `Main`, 30.000 MT,
     rate 815.00, discount 2 % → freight `Freight Inward` 500.00 → Input CGST 611.53, Input SGST 611.53 →
     round-off −0.06 → total 25,684.00 → Ctrl+A.
   - `charges --confirm`, then the user reads CAL-ITEM/005's taxable value in its tax analysis:
     `confirm-charges --taxable <their number>`.
   - `finalize`.
6. `tia setup check --step 4` must now show ✓ (it also says whether blank-HSN ledgers are proven).

## Step 5: MANDATORY, a backup of the real company

Say: "Before tia writes anything to a real company, you take a Tally backup, so the books can always be put back.
tia asks for a fresh backup every day it posts to that company."

1. In TallyPrime: **Alt+Y (Data) > Backup.** Choose the destination folder (ask the user to pick one, e.g.
   `D:\TallyBackups`), select the real company, Backup.
2. Ask them for the folder path. Then (the company must be open in Tally):
   `tia setup backup --company "<exact company name>" --path "<folder>"`.
   It checks the folder exists and holds a file written today, and records the path and time.
3. Posting (and creating ledgers) in any company other than the test company is **refused** with
   `BACKUP_REQUIRED` / `BACKUP_TOO_OLD` until a backup of that company is recorded in the last 24 hours. Each day the
   user posts, take and record a new backup first. **Never record a backup the user did not just take.**

## Step 6: RECOMMENDED, the first real batch on a restored copy

Say: "The safest first run is on a copy of the real books. If anything looks wrong, the live books never saw it."

1. **Alt+Y > Restore.** Source: the backup folder from step 5. Destination: a **new, empty folder** (e.g.
   `D:\TallyCopy`), never the live data folder.
2. **Never load the copy and the live company at the same time.** They have the same company GUID, and tia
   cannot tell them apart. Close the live company before opening the copy.
3. Do the first batch on the copy, then check in Tally: Day Book, each voucher's GST tax analysis, Stock Summary.
4. When the user confirms they did this: `tia setup done --step 6 --note "<what they checked>"`. If they decline:
   `tia setup skip --step 6 --reason "<their reason>"`.

## Step 7: RECOMMENDED, GSTPilot's gstp (optional)

Say: "Optional. With GSTPilot's `gstp`, tia can check each seller's GSTIN status on the GST portal (a cancelled
GSTIN blocks the bill) and match bills with your GSTR-2B. Without it, GSTINs are still checked by their check
digit."

`gstp` is not part of this repository and needs Node.js and a browser. Do not install anything unless the user
asks for it and approves each install. If they don't want it: `tia setup skip --step 7 --reason "<their words>"`.
If it is installed later, `tia setup check --step 7`.

## Step 8: RECOMMENDED, scan quality

Tell the user: scan at **300 DPI**, grey or colour, straight. One bill per page, or one PDF per bill, are both
fine; a multi-page bill in one PDF is joined automatically. Phone photos work, but expect more values to type in.
When they have read this: `tia setup done --step 8`.

## Step 9: MANDATORY, privacy notice

Read this to the user, in your own words:

> The scans stay on this computer. Reports, review decisions and Tally logs stay in this folder; nothing is
> uploaded by tia. **But when I (Claude) read a hard scan for you, the page image is sent to Anthropic**, like any
> file you show me. If a client's policy forbids that, we extract their bills with `--offline`: then I never open
> the images and you type the values the OCR could not read.

When they say they understand: `tia setup privacy --acknowledge`, adding `--offline` if they want offline to be
their default. If they chose offline, always add `--offline` to `tia extract` for them.

## The end

Run `tia setup`. When `ready` is true, say its `summary`:

> **You're ready — say 'start a batch'.**

Then list each skipped step and the reason the user gave. If `ready` is false, name the next step and offer to
continue now or later ("next time, just say 'continue setup'").
