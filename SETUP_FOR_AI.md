# SETUP_FOR_AI.md: first install, the AI assistant's script

You are an AI assistant (Claude Code or Claude desktop). A user, usually a Chartered Accountant or their staff,
has pasted a link to this repository and said something like "install this repo". Follow this script. After
setup, `CLAUDE.md` is your playbook for the daily work.

**Target: under 10 minutes.** Seven steps: environment → libraries → Tally connection → backup and restore a copy
→ mark the copy → privacy → "Ready — say 'start a batch'". No test company, no vouchers typed by hand.

## How to behave during setup

- **Before each step, explain in two or three plain sentences what it is and why it matters.** No jargon
  ("a private Python folder for this tool", not "venv").
- **Wait for the user** whenever they must do something in Tally or Windows, or decide something. Ask one thing at a
  time, and confirm it worked before moving on.
- **Every step is MANDATORY.** Never skip one, even if the user asks you to hurry; explain why it exists.
- **Ask before every install**, with one line on why it is needed. Never install anything the user has not
  approved.
- Never type, ask for or see passwords (Tally, GST portal, email). The only write to Tally during setup is the
  marker ledger in the restored COPY (step 6), after the user's yes.
- Setup is resumable. The checklist lives in `state/setup.json`. If the user stops, the next time they come back
  run `python -m tia setup` (or `tia setup` once installed) and continue from the step it names as `next`.
- Every command prints one JSON line (`ok`, and `code` + `error` on failure). The human-readable checklist goes to
  stderr: show it to the user.
- **Always run commands from the repository folder** (the checklist and all data live under it).

At the start, say once: *"Your first posts go to a restored copy of your books, never to the live company. The live
company is only written after the copy has been checked and with a backup from the same day."*

## Step 0: get the code (only if it is not on this PC yet)

1. Ask where to keep it (suggest a short path such as `D:\tia`). Explain: "this folder will also hold your
   working files: scans you process, review decisions and reports. Nothing is uploaded from it."
2. If `git --version` works: `git clone <link> <folder>`. If not, ask: install Git (`winget install Git.Git`), or
   download the ZIP from the GitHub page (green **Code** button > **Download ZIP**) and extract it. Let them choose.
3. `cd` into the folder.

## Step 1: environment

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

## Step 2: install the libraries (ask first)

1. Ask: "May I create a private Python folder for tia (`.venv`)? It keeps tia's libraries separate from anything
   else on this PC." On yes: `python -m venv .venv`. From now on use `.venv\Scripts\python`.
2. Run `.venv\Scripts\python -m tia setup check --step 2`. Its `missing` list gives each library with `why` and
   `install`. Ask once for the whole list ("May I install these 7 libraries? pymupdf opens the scanned PDFs, …"),
   and on yes run each `install` command with `.venv\Scripts\python` in place of `python`.
3. Ask: "May I install tia itself, so the `tia` command works?" On yes:
   `.venv\Scripts\python -m pip install -e . --no-deps`.
4. `.venv\Scripts\tia setup check --step 2` must show ✓. From here on, `tia` means `.venv\Scripts\tia`.

## Step 3: connect to TallyPrime

Say: "tia reads ledgers and posts vouchers through TallyPrime's built-in HTTP server. It is off by default."

Guide the user, one screen at a time:
1. Open TallyPrime.
2. **F1 (Help) > Settings > Connectivity > Client/Server configuration.**
3. Set **TallyPrime acts as: Both** and **Port: 9000**. Save (Ctrl+A).
4. Restart TallyPrime when it asks. If Windows asks about the firewall, "Private networks" is enough, because tia
   connects from this same computer.
5. Open (load) the real company: Alt+F3 / F3.

Then `tia setup check --step 3`. On ✗, read the message to the user (Tally not answering, or no company open)
and help them fix that one thing. It also records this computer's TallyPrime version. If its detail carries a
**Note** (another version than the one tia's posting profile was proven on), read that one line to the user: it
is not a problem, the trial posts on the copy check it.

## Step 4: backup of the real company

Say: "First a backup of your real company, so the books can always be put back. It is also what we make the trial
copy from."

1. In TallyPrime: **Alt+Y (Data) > Backup.** Destination: a folder the user picks (e.g. `D:\TallyBackups`).
   Select the real company, Backup.
2. Ask them for the folder path. Then (the company must be open in Tally):
   `tia setup backup --company "<exact company name>" --path "<folder>"`.
   It checks the folder exists and holds a file written today. **Never record a backup the user did not just
   take.**
3. Tell them: on any day tia posts to the **live** company, it first needs a backup from the last 24 hours
   (`BACKUP_REQUIRED` / `BACKUP_TOO_OLD` otherwise): Alt+Y > Backup, then the same command.

## Step 5: the trial copy (easiest: tia copies the company folder)

Say: "Now tia makes a copy of your company in a folder of its own. That copy is where tia makes its first posts;
your live books are not touched."

**Easy way, `tia copy-company`** (tia copies the company's own data folder; nothing to restore by hand):
1. Ask the user to **shut the company** in TallyPrime and keep TallyPrime running: **Alt+K (Company) > Shut** > pick
   the company. (Other companies may stay open.)
2. `tia copy-company --company "<exact company name>"`. It checks with Tally that the company is not loaded, finds
   its folder by GUID in Tally's data folder (from tally.ini), refuses if its files are in use, and copies it into
   `trial_copies\<company>-<time>` inside the tia folder (or `--to "<folder>"`). The live folder is only read.
   Refused with `COMPANY_IS_LOADED` while the company is open.
3. Read its `how_to_load` steps to the user, one at a time: shut every company, Alt+K > Select (or F3) >
   **Specify Path** (called **Select from Drive** or **Change Path** in some releases) > the trial folder > the
   company, and check the path shown is the trial folder, not the live data folder.

**Manual way** (if they prefer Tally's own restore): shut the live company, ask for the live data folder (shown on
Alt+K > Select), **Alt+Y > Restore** the step-4 backup into a **new, empty folder**, then
`tia setup restore --company "<exact company name>" --path "<restore folder>" --live-data "<live data folder>"`
(it refuses the backup folder or a folder inside the live data folder, and one with nothing restored today).

**Copy and live are never loaded at the same time**: they have the same company GUID, name and GSTIN.

## Step 6: mark the copy as TRIAL COPY

Say: "Because the copy looks exactly like your live company, tia puts one marker ledger into the copy only. From
then on tia knows which one is open."

1. The copy is open **alone** (step 5).
2. Easy way: `tia copy-company --company "<exact company name>" --mark` (writes nothing). It checks the loaded
   company has this GUID and, where Windows shows which folder Tally holds open, that it is the copy's folder, never
   the live one (`COPY_IS_LIVE_FOLDER`). Read its `ask` to the user (when Windows cannot tell, it asks them to
   confirm the path shown on Alt+K > Select). On yes: the same command with `--confirm`.
   Manual way: `tia setup copy --company "<exact company name>" --path "<restore folder>"`, then `--confirm` after
   the user's yes. It refuses if other companies are loaded (`OTHER_COMPANIES_LOADED`) or the folder differs
   (`COPY_FOLDER_MISMATCH`).
3. Either way it creates one ledger, **TIA TRIAL COPY - DO NOT USE**, under Suspense A/c, in the copy only, reads it
   back and records the copy.

## Step 7: privacy notice

Read this to the user, in your own words:

> The scans stay on this computer. Reports, review decisions and Tally logs stay in this folder; nothing is
> uploaded by tia. **But when I (Claude) read a hard scan for you, the page image is sent to Anthropic**, like any
> file you show me. If a client's policy forbids that, we extract their bills with `--offline`: then I never open
> the images and you type the values the OCR could not read.

When they say they understand: `tia setup privacy --acknowledge`, adding `--offline` if they want offline to be
their default. If they chose offline, always add `--offline` to `tia extract` for them.

Also mention, in one line each (no setup step): scans at **300 DPI** give the fewest values to type in; GSTIN
status and GSTR-2B checks need GSTPilot's optional `gstp` (ask before installing anything for it).

## The end

Run `tia setup`. When `ready` is true, say its `summary`:

> **Ready — say 'start a batch'.**

Add: "For example: *post the bills in D:\Scans\November*." That one sentence is the whole start (`CLAUDE.md`,
Batch steps): tia reads the scans, picks the company from the bills' buyer GSTIN and shows one line to confirm.

If `ready` is false, name the next step and offer to continue now or later ("next time, just say 'continue
setup'").

## How the first posts work (trial posts, for you)

tia ships a built-in posting profile: the voucher conventions proven on a live TallyPrime (signs, item invoices,
freight inside the GST base, GST status Included, blank-HSN ledgers). Each install proves them again, on the copy:

- With the **copy** loaded, the first bill of each kind (accounting invoice, accounting invoice into a ledger
  without HSN, item invoice, item invoice with freight/charges) is posted **alone**. tia reads it back in depth:
  amounts, Dr/Cr, inventory lines and stock movement, GST status Included. The other bills wait (`held`).
- Then ask the user to open the **Day Book** in the copy and check that voucher (the post result's
  `trial.ask_user` says what to look for). They read the total out to you:
  `tia tally trial confirm --session <S> --bill <id> --total <what they read>`. **Never type a total they did not
  read out.** If they say it is wrong: `tia tally trial fail --session <S> --bill <id> --reason "<their words>"`.
- Passed: that kind is proven for this company on this computer; ask before posting the rest
  ("Post N vouchers to <Company> (TRIAL COPY)? (yes/no)"). Failed: nothing else posts for that company. Explain in
  plain words and let the user decide; `tia tally trial reset --mode <m> --confirm` only after their yes.
- The **live** company (no marker) is posted only with a backup from the last 24 hours AND a passed trial on the
  copy for every kind of bill in the batch (`TRIAL_ON_COPY_REQUIRED` otherwise). Bills posted to the copy stay
  approved, so the same batch can then go live.
- `tia tally trial status --session <S>` shows which kinds are proven.
- On the copy, ledgers the batch needs are shown as one list and created with the same yes as the post
  (`tia tally post --with-masters --confirm`); on the live company they stay a separate step with the backup gate.

## Advanced check (optional): calibration on a test company

Only when the user asks for it (e.g. an unusual Tally setup, or to see every convention proven step by step). It
writes test vouchers, so only into an empty **test** company (name containing "test", loaded alone).

1. The user creates the test company (Alt+K > Create; any financial year; F11: GST on, inventory on, multiple
   godowns on) and loads only it. `tia session new --company "TIA Test Co" --id CAL`, show the profile, `tia session
   lock --session CAL --confirm`.
2. `tia tally calibrate-masters --session CAL` lists the unit, godown, stock item and ledgers it needs; on the
   user's yes, `--confirm` creates the missing ones (test company only; it never changes an existing master).
3. `tia tally calibrate --session CAL --confirm`; `dates.window` gives the vouchers' dates. For `--step period` the
   user moves Tally's period with **Alt+F2** away from that window, then sets it back.
4. `tia tally calibrate-acc --session CAL --party "Kestrel Chemicals Pvt Ltd" --step guide` prints the reference
   voucher CAL-ACC/004 the user types by hand; then `probe`, `acc007 --confirm`, `confirm --bill acc007 --taxable
   <their reading>`, `finalize`, and optionally `blank-hsn --confirm`.
5. `tia tally calibrate-item --session CAL --party "Kestrel Chemicals Pvt Ltd"`: `probe` → `freight --confirm` →
   `show` → `item001 --confirm` → `item002 --confirm` → `negative` → `multi --confirm --allow-other-companies` →
   `guide` (CAL-ITEM/004 typed by hand) → `charges --confirm` → `confirm-charges --taxable <their reading>` →
   `finalize`.

On any FAIL, show the table to the user and stop; never edit `state/tally_calibration.json`. A failed blank-HSN step
makes tia refuse blank-HSN ledgers on this computer (`LEDGER_HSN_NOT_CALIBRATED`); the other results are for the
user's information. The trial posts on the copy are still what allows posting.
