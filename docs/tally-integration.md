# Tally integration

How the app talks to Tally Prime, and the traps that cost real debugging
time. Everything here was confirmed against a **live Tally instance with a
real company loaded**.

## Transport

Plain HTTP POST of a TDL XML envelope to `http://127.0.0.1:9000` (Tally's
built-in gateway). No auth, no TLS — it is a localhost-only service that the
user enables in Tally itself. `fetchTallyXml` in `main.js` wraps every call:
it never throws, always resolves to `{ok, text|error}`, so an unreachable or
not-running Tally degrades gracefully.

Four requests exist, and that is all:

| Purpose | Collection name | Fetches |
|---|---|---|
| List open companies | `GSTPilot Company List` | `NAME, ISGSTON` |
| Ledger master | `GSTPilot Ledger List` | `NAME, LEDGSTREGDETAILS.LIST, GSTDUTYHEAD` |
| Voucher-type master | `GSTPilot VoucherType List` | `NAME, PARENT` |
| Vouchers | `GSTPilot Voucher List` | `DATE, VOUCHERNUMBER, PARTYLEDGERNAME, PARTYGSTIN, REFERENCE, VOUCHERTYPENAME, ALLLEDGERENTRIES.LIST` |

## ⚠ Collection names are cached by Tally for the whole session

**This is the nastiest trap here.** Tally's TDL engine caches a collection's
**field definition by its `<COLLECTION NAME>` / `<ID>`** for the life of the
running `Tally.exe` process. A request using a name that was *ever* used
before in that session — by an older build of this app, by another tool, or
by a Tally built-in — is silently served the **first** definition's field
list, ignoring whatever `FETCH` the current request actually sends.

Symptom when this bit: `GSTDUTYHEAD` came back missing for every ledger even
though the request asked for it, so every voucher's tax split was empty and
tax-head reconciliation was blind. Proven by an A/B test — identical request,
only the collection name changed:

```
COLLECTION NAME="List of Ledgers"          -> GSTDUTYHEAD ABSENT   (stale cache)
COLLECTION NAME="List of Ledgers ZZZ9FRESH"-> GSTDUTYHEAD = "IGST" (correct)
```

Hence the deliberately distinctive `GSTPilot *` names. **Never rename these
to something generic**, and if you add a fourth collection, namespace it the
same way.

## ⚠ A voucher type's PARENT is its real type

`VOUCHERTYPENAME` is whatever the company called it; **`PARENT` is the
built-in type it derives from**, and that is what determines its accounting
behaviour. Fetch the `VoucherType` collection (~16 KB) and map through it —
never pattern-match the name. Real mappings from one company:

```
GST INVOICE          -> Sales          (that company's MAIN sales type)
CASH SALES NORTH    -> Sales
SALES (FARZI)        -> Sales
Credit Note Company  -> Credit Note
GST DEBIT NOTE       -> Debit Note
REPLACEMENT CHALLAN  -> Material Out   (not a GST document at all)
```

Matching on the name alone silently dropped `GST INVOICE` — 1,545 of that
company's 4,637 April vouchers — from the sales pool, which made GSTR-1
auditing meaningless. Switching to `PARENT` took the sales pool from 131 to
1,649 with no change to the purchase pool.

`PARENT` does **not** tell you which *side* a Credit/Debit Note belongs to —
both sides use the same base types. That still needs the ledger test below.

## Date filters work only INSIDE Tally's current period

Verified live on a `TYPE=Voucher` collection:

| Request | Bytes | Vouchers |
|---|---|---|
| No date filter | 40,522,480 | 16,209 |
| `SVFROMDATE=20250401`, `SVTODATE=20250430` | 12,797,346 | 4,637 (April only) |

**...but Tally can IGNORE THEM ENTIRELY and serve its own current period.**
Confirmed live, twice. A company whose data spans `20250401`-`20260728` was
asked for `20250801`-`20250831` on a `$$IsPurchase` collection and returned
1,148 vouchers dated `20260401`-`20260725` — a different financial year, with
no error and no warning. A journal probe behaved the same way.

The company's own `STARTINGFROM`/`ENDINGAT` covered the requested range, so
the data was present; Tally simply served its **current period** instead.
`SVFROMDATE`/`SVTODATE` appear to filter WITHIN that period rather than
select one.

Nothing downstream catches this on its own: invoice matching is deliberately
date-agnostic, so a wrong-year pool just fails to pair and every document
lands in a "not found" list — an audit that looks finished and is completely
wrong. `get-tally-purchase-vouchers` therefore compares each chunk's returned
dates against the requested window and fails loudly, telling the user to set
Tally's period with Alt+F2.

**Always check the dates you got back.** A successful response is not
evidence that you were served the period you asked for.

`SVFROMDATE` / `SVTODATE` go in `STATICVARIABLES` as `YYYYMMDD`. An earlier
version of this file claimed Tally ignores them; that was wrong, and pulling
the whole history is what made the request reach **280 MB** and time out.

Two things still matter:

- **Ask for a window WIDER than the period being audited** — one month either
  side. A supplier can file an April invoice in May's GSTR-1, so a document's
  own date sits outside the return period it appears in, and a window clipped
  to the audit range drops the very vouchers that should match. See
  `tallyFetchWindowForPeriods`.
- **Period filtering is still required before summing.** The server filter is
  an efficiency measure, not a correctness one; invoice-level *matching* is
  deliberately date-agnostic, and `isVoucherOutsideGstr2bPeriod` is what
  decides whether an unmatched voucher counts as genuinely missing.

## Keep each request small: filter, and fetch one month at a time

Two measures together, both verified on a real company:

**Server-side voucher-type filter.** A `<FILTER>` naming a
`<SYSTEM TYPE="Formulae">` expression drops irrelevant vouchers before they
are ever transmitted — Receipt, Payment, Journal, Contra and Stock Journal are
pure waste for a GST audit. On one April: 4,637 vouchers / 25.7 MB became
1,053 / 7.7 MB (purchase) and 2,401 / 17.2 MB (sales).

```
$$IsPurchase:$VoucherTypeName OR $$IsDebitNote:$VoucherTypeName OR $$IsCreditNote:$VoucherTypeName
$$IsSales:$VoucherTypeName    OR $$IsDebitNote:$VoucherTypeName OR $$IsCreditNote:$VoucherTypeName
```

These built-ins resolve a voucher type to its parent, exactly as the `PARENT`
map does — confirmed that `$$IsSales` picks up the custom `GST INVOICE` type.
Notes are pulled on **both** sides deliberately: a note's side can only be
decided from its GST ledgers, long after the fetch.

Each kind needs its **own collection name**, because the filter is part of the
cached definition and Tally caches that by name for the session — sharing one
name serves whichever filter was requested first.

**One request per calendar month.** Even filtered, a whole audit range in one
request is large: a 14-month window is ~180 MB for the sales side. Chunking by
month caps any single request at ~17 MB, keeps memory flat (each month's XML
is released once parsed), and finished a full-year both-sides fetch in ~23 s.
See `splitDateRangeIntoMonths`.

A failed chunk should abort the whole fetch rather than continue — a Tally
that has stopped responding generally stays that way, so the remaining
requests only add delay before the same failure.

## Field meanings (these are direction-dependent)

### `REFERENCE` vs `VOUCHERNUMBER`

There is **no universal rule** — which field holds the externally-meaningful
document number depends on the voucher:

| Voucher | Field holding the counterparty-visible number |
|---|---|
| Purchase | `REFERENCE` (supplier's invoice no.) — `VOUCHERNUMBER` is Tally's internal serial |
| Sales | `VOUCHERNUMBER` (our own outward invoice no.) — `REFERENCE` is usually blank |
| Credit / Debit Note | **`VOUCHERNUMBER`** — `REFERENCE` holds the supplier's own unrelated internal ref |

Real example of the note case:

```
VOUCHERNUMBER: 9882718453   <- matches GSTR-2B ntnum
REFERENCE:     337910696    <- supplier's internal doc ref, unrelated
```

This is configured per section via `voucherNumberField` in
`GSTR2B_NOTE_SECTIONS_FIELDS` / the matcher config.

### `PARTYGSTIN`

- On a **VOUCHER**: populated and correct — preferred, since it is
  per-transaction and needs no name-based join.
- On a **LEDGER master**: always blank in the Tally version tested. The real
  value is nested in `LEDGSTREGDETAILS.LIST > GSTIN`. Used only as a fallback
  for vouchers whose own `PARTYGSTIN` is empty.

Some ledgers genuinely have no GSTIN (e.g. an unregistered transporter) —
a real data gap, not a parsing bug.

### `GSTDUTYHEAD`

Classifies a tax ledger as IGST / CGST / SGST-UTGST / Cess **regardless of
how the company named the ledger** — "Input Cgst 14%", "INPUT CGST 2.5%" and
"CGST 9%" all report `CGST`. Structured metadata, so far more reliable than
name matching. This is how per-voucher tax splits are built: every ledger
entry other than the party entry whose ledger appears in the duty-head map
contributes its absolute amount.

If a voucher has no classifiable tax split at all, the matcher records
"Tax split not available in books" rather than diffing against a fabricated
zero.

## Which pool a voucher belongs to

Ordinary vouchers are filtered on type name (`VOUCHER_KIND_FILTERS`:
`/purchase|rcm/` vs `/sales/`).

**Notes are not** — their side is read from the **GST tax ledgers they
actually post to**, because voucher-type names are company-specific:

| Posts to | Side |
|---|---|
| INPUT tax ledgers | purchase (GSTR-2B) |
| OUTPUT tax ledgers | sales (GSTR-1) |

Confirmed as a perfectly clean split on real data:

```
 51  "Credit Note"          OUTPUT only  -> sales    (their GSTR-1)
717  "Debit Note"           INPUT  only  -> purchase (their GSTR-2B)
  7  "Credit Note Company"  INPUT  only  -> purchase (their GSTR-2B)
```

That third bucket is exactly why the ledger is read instead of the name: it
is a **custom voucher type whose name contains "Credit Note" while being
unambiguously purchase-side**. Pooling by name put all 51 sales returns into
the GSTR-2B pool, where they could never match (a customer is not a supplier)
and produced ₹883,056 of phantom "not found" rows.

Falls back to the plain convention (Debit Note = purchase return, Credit Note
= sales return) when a note posts no classifiable GST ledger.
See `tallyNoteVoucherSide` in `shared-helpers.js`.

## ⚠ Optional and cancelled vouchers must be excluded

Tally returns `ISOPTIONAL` / `ISCANCELLED` **only when explicitly FETCHed** —
omit them from the FETCH list and they are simply absent from the response,
so a naive check finds nothing wrong. Meanwhile a raw `Voucher` collection
hands both kinds back looking like any other voucher:

- **Optional** — a provisional entry that deliberately affects no ledger,
  report or balance. Tally's own UI labels it `Status: Optional`.
- **Cancelled** — a voided slot kept only for numbering continuity.

One real April had **42 optional and 29 cancelled** vouchers. A single
optional purchase (one supplier, ₹57,229.90) was doing double damage: inflating
books CGST by its ₹4,364.99 of tax *and* showing up as a phantom "Not Found
in GSTR-2B" row, because the supplier had never filed a document that only
provisionally existed.

With these excluded, the books tied to the client's own `INPUT CGST` ledger
exactly — Purchases ₹1,513,551.80, credit notes ₹84.17, debit notes
₹32,310.56, all to the paise. `ISDELETED` is excluded on the same grounds.

## Reading a ledger to check our arithmetic

Tally's *Ledger Vouchers* export (`dspvchdetail`, UTF-16 JSON) is the fastest
way to validate the books side: it lists every voucher hitting one ledger with
`dspvchdramt` / `dspvchcramt`. Summing an `INPUT CGST` export by
`dspvchtype` gives Purc / D/Note / C/Note totals that our figures must match.

It also shows the accountant's month-end ITC journal — on the period checked,
that journal equalled the portal's net ITC to the paise, i.e. the books were
already correctly reconciled and any difference we reported was ours.

## Amount signs

`parseTallyVouchers` takes `Math.abs()` of every amount, so **sign is
discarded**. Direction is therefore expressed by which bucket a voucher lands
in, not by its stored value — an aggregate applies the sign itself (purchase
returns subtract; see `sumTallyItcBreakdown`).

## Other observed conventions

- Dates are `YYYYMMDD` in `<DATE>`.
- The party ledger's own entry carries the total invoice value; first
  occurrence wins if the party appears more than once (split bill
  allocations).
- Company names can contain double spaces and parentheses — e.g.
  `1 a real electricals distributor -  2025 - 26 (from 1-Apr-25)`. Always XML-escape
  and never assume a clean identifier.
- A company's main sales voucher type may be a custom name that
  `/sales/i` does not match (one real company uses **"GST INVOICE"** for
  1,545 of its sales). Relevant when GSTR-1 auditing is wired up.

## Report-export dead end

Attempted driving Tally's own "Build GSTR-1 to Upload" JSON export remotely
via `TALLYREQUEST=Export Data` + `REPORTNAME`. The mechanism is understood by
Tally but all 11 candidate report names returned "Could not find Report".
Abandoned in favour of the voucher-based approach, which works. Don't
re-attempt without a genuine lead on the internal report name.

---

# Confirmed by `tia tally calibrate` (TallyPrime, 2026-11-24)

Everything below was observed on a live TallyPrime against a **test company**
(Demo Minerals, GSTIN 08WKTPB2389Q1ZN, books from 1-Apr-2026), with no other company
loaded during writes. Raw request/response pairs: `tests/fixtures/tally_live/calibration/`.
Calibration result: 52/52 checks passed. Tally's exact release number was not read (see
"Not verified" below).

## Where the company's own GST details live

**Not on the Company object.** `Company` FETCH returns NAME, GUID, BASICCOMPANYFORMALNAME,
STARTINGFROM, BOOKSFROM, ENDINGAT, LASTVOUCHERDATE, STATENAME, COUNTRYNAME, ISGSTON, PINCODE,
EMAIL, ADDRESS.LIST; `GSTREGISTRATIONNUMBER` and `INCOMETAXNUMBER` come back empty.

The GSTIN is on a **`TAXUNIT`** (TallyPrime's "GST Registration"), `SVCURRENTCOMPANY` set:

```
<TAXUNIT NAME="Rajasthan Registration" TAXTYPE="GST" TAXREGISTRATION="08WKTPB2389Q1ZN">
  <GSTREGNUMBER>08WKTPB2389Q1ZN</GSTREGNUMBER>  <USEDFOR>GST</USEDFOR>
  <GSTREGISTRATIONDETAILS.LIST>
    <FROMDATE>20260401</FROMDATE> <STATE>Rajasthan</STATE> <PLACEOFSUPPLY>Rajasthan</PLACEOFSUPPLY>
    <REGISTRATIONTYPE>Regular</REGISTRATIONTYPE> <GSTR1PERIODICITY>Monthly</GSTR1PERIODICITY>
```

Every company also has a `Default Tax Unit` with no registration: skip TAXUNITs without
GSTREGNUMBER. Several GST registrations per company = several such TAXUNITs (not verified with
more than one; see below).

## Reading the current period and other values: COMPUTE works

`<COMPUTE>TIAVAL : ##SVFromDate</COMPUTE>` (and `##SVToDate`, `$$SystemPeriodFrom/To`,
`##SVCurrentCompany`) in an XML collection returns the value as `<TIAVAL TYPE="Date">`.
`$$IsDr:$ClosingBalance` works the same way and gives Tally's own Dr/Cr judgement, independent
of any sign convention. FILTER formulas like `$Name = "Demo Minerals"` and
`$Parent = "Purchase"` work.

## Import: envelope and response

Masters and vouchers both go through the classic envelope (this `REPORTNAME` is the *import*
report name and is fine; the dead end above was about *exporting* reports):

```
<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA>
 <REQUESTDESC><REPORTNAME>All Masters | Vouchers</REPORTNAME>
  <STATICVARIABLES><SVCURRENTCOMPANY>Demo Minerals</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC>
 <REQUESTDATA><TALLYMESSAGE xmlns:UDF="TallyUDF"> … </TALLYMESSAGE></REQUESTDATA>
</IMPORTDATA></BODY></ENVELOPE>
```

Success:

```
<RESPONSE><CREATED>1</CREATED><ALTERED>0</ALTERED><DELETED>0</DELETED><LASTVCHID>1</LASTVCHID>
 <LASTMID>0</LASTMID><COMBINED>0</COMBINED><IGNORED>0</IGNORED><ERRORS>0</ERRORS>
 <CANCELLED>0</CANCELLED><EXCEPTIONS>0</EXCEPTIONS></RESPONSE>
```

Rejected voucher (ledger missing):

```
<RESPONSE><LINEERROR>Ledger &apos;TIA Calibration Missing Ledger&apos; does not exist!</LINEERROR>
 <CREATED>0</CREATED> … <ERRORS>0</ERRORS> … <EXCEPTIONS>1</EXCEPTIONS></RESPONSE>
```

### ⚠ `ERRORS=0` does not mean success

The rejected voucher above reported **`ERRORS=0`**; Tally counted it under `EXCEPTIONS=1`.
A posting is successful only when `CREATED` (or `ALTERED`) > 0 **and** there is no
`<LINEERROR>`, and `ERRORS` and `EXCEPTIONS` are both 0. LINEERROR text is XML-escaped
(`&apos;`): unescape it before showing it. Masters return the same response shape.

## Ledger masters (TallyPrime 3.0+ layout) round-trip exactly

- Party: `LEDGSTREGDETAILS.LIST` (APPLICABLEFROM, GSTREGISTRATIONTYPE, PLACEOFSUPPLY, GSTIN) +
  `LEDMAILINGDETAILS.LIST` (APPLICABLEFROM, MAILINGNAME, STATE, COUNTRY), `ISBILLWISEON=Yes`.
  Re-exported GSTIN, registration type and state matched. Master `PARTYGSTIN` exported blank,
  confirming the note above.
- Tax ledgers: `PARENT=Duties & Taxes`, `TAXTYPE=GST`, `GSTDUTYHEAD` = **`CGST`**,
  **`SGST/UTGST`**, **`IGST`** (exact strings; all three round-tripped).
- Purchase / round-off ledgers: plain PARENT (`Purchase Accounts`, `Indirect Expenses`).

## Purchase voucher sign convention: CONFIRMED

Accounting-invoice mode: `<VOUCHER VCHTYPE="Purchase" ACTION="Create" OBJVIEW="Invoice Voucher View">`,
`ISINVOICE=Yes`, `PERSISTEDVIEW=Invoice Voucher View`, lines in `LEDGERENTRIES.LIST`.

| Line | Side | ISDEEMEDPOSITIVE | AMOUNT | Tally's `$$IsDr` on the ledger |
|---|---|---|---|---|
| Party (bill total) | credit | No | +27896.00 | Cr ₹27,896.00 |
| Purchase (taxable) | debit | Yes | −26568.00 | Dr ₹26,568.00 |
| Input CGST / SGST / IGST | debit | Yes | −664.20 | Dr |
| Round-off −0.40 | credit | No | +0.40 | Cr ₹0.40 |
| Round-off +0.50 | debit | Yes | −0.50 | (cumulative) Dr ₹0.10 |

Σ AMOUNT = 0.00 on every voucher, as sent and as re-exported. Verified on 3 vouchers:
intra-state with negative round-off, intra-state with positive round-off, inter-state IGST.
Ledger `CLOSINGBALANCE` follows the same sign: debit balance negative, credit positive.

## Voucher export details

- **Both `LEDGERENTRIES.LIST` and `ALLLEDGERENTRIES.LIST` come back, holding the same lines**
  (accounting invoices). Read one (prefer ALLLEDGERENTRIES), never add both, or every amount
  doubles. **Item invoices differ:** `ALLLEDGERENTRIES` also holds the purchase-ledger line (with
  an `INVENTORYALLOCATIONS.LIST` inside), `LEDGERENTRIES` does not. Read ALLLEDGERENTRIES only:
  it sums to zero on its own; never add `ALLINVENTORYENTRIES` amounts to it.
- `REFERENCE` = supplier invoice no as sent; `VOUCHERNUMBER` was auto-assigned 1, 2, 3
  ("Auto Retain"). Voucher `PARTYGSTIN` is populated.
- `CMPGSTIN`, `CMPGSTSTATE`, `CMPGSTREGISTRATIONTYPE` round-trip. `GSTREGISTRATION` was sent
  as `<GSTREGISTRATION TAXTYPE="GST" TAXREGISTRATION="…">Rajasthan Registration</…>` and
  exports as the plain string `Rajasthan Registration`.
- `BILLALLOCATIONS.LIST` in a voucher export shows only `AMOUNT` (NAME and BILLTYPE are not
  returned with a plain FETCH of the entry list). The bill reference *is* stored: the
  `TYPE=Bill` collection returns `NAME` (supplier invoice no), `PARENT` (party), `BILLDATE` and
  `CLOSINGBALANCE` (positive = payable). Verify bill-wise references through `Bill`, not the voucher.
- `NARRATION` carries the firm-profile hash as sent.

## Period trap: what happened here

With the current period moved (Alt+F2) to 1-Apr-2026..30-Apr-2026, a voucher export with
`SVFROMDATE=20261001`, `SVTODATE=20261031` **returned the three October vouchers correctly**.
So, on this install and inside one financial year, the date filter is honoured even outside
the current period. That does not match the earlier observation in this file, where the requested
window was in a different financial year from the current period. Working hypothesis (not
verified): the trap appears when the requested dates fall in a different FY from Tally's
current period.

The code therefore keeps two independent guards:
1. **pre-check**: Tally's current period (`##SVFromDate..##SVToDate`) must cover the bills'
   dates, else `TALLY_PERIOD`. This is what stopped test 5;
2. **per-chunk check**: every returned voucher date must fall inside the requested month, else
   `TALLY_PERIOD`. This catches the cross-FY behaviour described earlier.

Guard 1 is stricter than this install needs (it would block even though Tally answered
correctly), but it never lets a wrong-period answer through.

## Not verified yet

- **A ledger with GST Applicable but no rate/HSN of its own** ("As per company/group"), common in
  real books: does the voucher screen open voucher-level GST details there, and does an import
  come back Included? Until tested: refused (`LEDGER_GST_DETAILS_MISSING`).
- Charges (freight) in accounting-invoice mode: never calibrated; refused.

- **Charges (freight/cartage/packing) in Tally's GST base, in either mode:** failed for item
  invoices (CAL-ITEM/002 tax analysis 23,961.00), never tested for accounting invoices. Posting
  refuses bills with charges (`CHARGES_NOT_CALIBRATED`).

- Tally release number via XML (not attempted; speculative TDL functions risk errors).
- A company with more than one GST registration (only one GST TAXUNIT existed).
- Import routing by `SVCURRENTCOMPANY` while *several* companies are loaded (calibration
  required the test company to be the only one loaded).
- Cess lines.
- The cross-FY period trap (the test company has no books before 1-Apr-2026).

# Confirmed by `tia tally calibrate-item` (TallyPrime, 2026-11-26)

Test company only (same name + GUID as the accounting-invoice calibration; any other company is
refused with `NOT_TEST_COMPANY`). Session `calib-item`, firm profile re-probed and locked with the
inventory settings. **114 checks, 0 failed**; `state/tally_calibration.json` records
`modes.item_invoice.passed = true` (and `modes.accounting_invoice` from 2026-11-24).

> **⚠ Charges (freight, cartage, packing) did NOT pass, in either mode.** The user checked
> CAL-ITEM/002's tax analysis in Tally: **taxable value 23,961.00**, not 24,461.00. The freight did
> not enter Tally's GST base, although the tax lines (611.53 ×2 = 2.5% × 24,461.00) were stored as
> sent, so Tally's GST reports show tax that does not match the taxable value. Each mode carries
> `charges: {passed: false, finding}`, and `check_mode_calibrated(..., has_charges=True)` refuses
> with `CHARGES_NOT_CALIBRATED`. The accounting-invoice calibration never had a charges line.
> See "Charges: the GST base gap" below.

## Company features (F11) and inventory masters: field names

| Screen | Company field | Seen |
|---|---|---|
| Maintain inventory | `ISINVENTORYON` | Yes |
| Integrate accounts with inventory | `ISINTEGRATED` | Yes |
| Separate discount column | `ISDISCOUNTSON` | Yes |
| Cost centres | `ISCOSTCENTRESON` | Yes |
| Bill-wise | `ISBILLWISEON` | Yes |
| Batches | `ISBATCHWISEON` | No |

These go into the firm profile (`inventory_on`, `integrated_inventory`, `discount_column_on`,
`cost_centres_on`, `billwise_on`, `batches_on`, `godowns`, `receipt_note_types`).

- Stock item GST rates: `RATEDETAILS.LIST` (`GSTRATEDUTYHEAD` CGST / SGST/UTGST / IGST / Cess,
  `GSTRATE`) under `GSTDETAILS.LIST`; HSN in `HSNDETAILS.LIST > HSNCODE`.
- Unit: `DECIMALPLACES`, UQC in `REPORTINGUQCDETAILS.LIST > REPORTINGUQCNAME` (`MTS-METRIC TON`).
- Ledger "Inventory values are affected" = `AFFECTSSTOCK`.
- Godown-wise stock: `TYPE=Godown`, FETCH `CLOSINGBALANCE, CLOSINGVALUE` (with `SVTODATE`).

## Additional-expense ledger (freight)

TallyPrime help ("Set Up Expense Ledgers for GST", "Additional Expense Ledger"): with *Include in
assessable value calculation for: GST*, **GST applicability is Not Applicable and cannot be
changed**; the tax is computed on the goods after apportionment. Created and re-exported:

| Screen | XML | Value as created |
|---|---|---|
| Under | `PARENT` | Direct Expenses |
| Inventory values are affected | `AFFECTSSTOCK` | No |
| Cost centres | `ISCOSTCENTRESON` | No |
| GST applicability | `GSTAPPLICABLE` | `&#4; Not Applicable` |
| Include in assessable value calculation for | `APPROPRIATEFOR` | GST |
| Appropriate to | `GSTAPPROPRIATETO` | Goods |
| Method of calculation | `EXCISEALLOCTYPE` | Based on Value (`LEDADDLALLOCTYPE` stays blank) |

No HSN/SAC or rate on the ledger.

## Item-invoice voucher

`VCHENTRYMODE` = `Item Invoice`. One `ALLINVENTORYENTRIES.LIST` per item: `STOCKITEMNAME`,
`ISDEEMEDPOSITIVE=Yes`, `RATE` "815.00/MT" (the printed rate), `DISCOUNT` "2" (percent, the
discount column), `AMOUNT` negative (net of discount), `ACTUALQTY`/`BILLEDQTY` " 30.000 MT";
`BATCHALLOCATIONS.LIST` with `GODOWNNAME`, `BATCHNAME` "Primary Batch"; `ACCOUNTINGALLOCATIONS.LIST`
with the purchase ledger (Inventory values are affected = Yes). Freight, taxes, round-off and the
party are ordinary `LEDGERENTRIES.LIST` lines. Same sign convention as accounting invoices.

Results:
- CAL-ITEM/001: 29.520 MT × 815.00 = 24,058.80. Stock 0 → 29.520 MT, value 24,058.80, all in godown Main.
- CAL-ITEM/002: 30.000 MT × 815.00 less 2% = 23,961.00 in the discount column (the rate stays
  815.00). Freight Inward 500.00 is a separate Dr line. CGST/SGST 611.53 each are stored unchanged
  (= 2.50%, Tally's item rate, × 24,461.00, item + freight). Stock 29.520 → 59.520 MT in Main.
  **But Tally's tax analysis shows taxable 23,961.00** (freight left out): see the gap below.

### ⚠ An imported voucher does NOT apportion freight into stock

After CAL-ITEM/002 the stock value of Lime Stone Chips went 24,058.80 → 48,019.80: **+23,961.00**,
the item value alone. The 500.00 freight stayed on Freight Inward and did not enter the stock value.
The voucher screen, with the appropriation settings, may apportion it; an XML import did not.
Consequences: stock valuation excludes the freight unless the user re-saves the voucher on screen
(not tested; tia never re-saves or alters a voucher). The GST base is wrong too (next section).

### ⚠ Charges: the GST base gap (CAL-ITEM/002)

What the user saw in Tally (voucher → Related Reports → Tax Analysis): **taxable 23,961.00** with
CGST/SGST 611.53 each, i.e. 2.55% instead of 2.50%. GSTR-2/3B would show a tax mismatch.

What the re-export shows on that voucher (`22_reexport_item002.response.xml`): the Freight Inward
entry carries the fields below, all **empty**, although the ledger master has them set
(`APPROPRIATEFOR` GST, `GSTAPPROPRIATETO` Goods, `EXCISEALLOCTYPE` Based on Value):

| On the voucher's freight entry | On the item entry |
|---|---|
| `ADDLALLOCTYPE`, `APPROPRIATEFOR`, `GSTAPPROPRIATETO`, `EXCISEALLOCTYPE` | `GSTASSESSABLEVALUE`, `GSTOVRDNASSESSABLEVALUE` |
| `GSTASSESSABLEVALUE`, `GSTOVRDNASSESSABLEVALUE`, `STRDCOMPUTEDASSESSABLEVALUE` | `STRDCOMPUTEDASSESSABLEVALUE` |

The import did not send them, and Tally did not copy them from the ledger. Whether sending them is
enough is **not known yet**: the fix is learned from a voucher entered by hand, never guessed.

### CAL-ITEM/004: the same bill entered on Tally's screen (user, 2026-11-26)

Tax analysis: taxable **24,461.00**, tax 1,223.06 (611.53 each). On the screen Tally **did not ask to
apportion** the freight and **filled CGST/SGST itself** (611.53 each, equal to the printed tax).
CAL-ITEM/003 (no charges, imported) shows taxable 8,150.00 in its tax analysis (user), as expected.
Exported read-only and compared with 002 field by field (same figures; `<stamp>_compare004`,
gitignored). Differences that matter:

| Field | 002 (import) | 004 (screen) |
|---|---|---|
| Freight line `APPROPRIATEFOR` / `GSTAPPROPRIATETO` / `EXCISEALLOCTYPE` | empty | GST / Goods / Based on Value (copied from the ledger master) |
| `VATEXPAMOUNT` on freight, CGST, SGST, round-off lines | empty | = the line's AMOUNT (not on the party or purchase line) |
| Voucher `VCHGSTSTATUSISINCLUDED` / `VCHGSTSTATUSISUNCERTAIN` | No / **Yes** | **Yes** / No |
| Batch `DESTINATIONGODOWNNAME` | empty | Main (same as the godown; 001/003 are Included without it) |
| Round-off −0.06 | `ISDEEMEDPOSITIVE` No, +0.06 | Yes, +0.06 (entered as a negative debit; same effect) |
| Header buyer/consignee names, GSTIN, state; `PARTYMAILINGNAME` | empty | filled from the company / party |

Other findings:
- **Tally's own GST status is exportable** (`VCHGSTSTATUSISINCLUDED`, `…ISUNCERTAIN`, `…ISEXCLUDED`):
  an automatic signal for "this voucher is not clean for GST returns". CAL-ITEM/001, 003, 004 are
  Included; CAL-ITEM/002 is Uncertain. `voucher_dict` returns it as `gst_status`.
- **The three accounting-invoice calibration vouchers (a, b, c) are all Uncertain too.** Their
  cause is not known yet (no screen-entered accounting voucher to compare with).
- **The screen voucher did not put the freight into stock value either**: stock 69.520 → 99.520 MT,
  value 56,169.80 → 80,130.80 (+23,961.00). "Include in assessable value for GST" affects the GST
  base only. Apportioning freight into stock cost would need a different ledger setup (not tested);
  follow each company's own practice.

Fix (in `voucher.appropriation`, item invoices only): for a charge line whose ledger master has
"Include in assessable value calculation for: GST", copy the master's `APPROPRIATEFOR`,
`GSTAPPROPRIATETO`, `EXCISEALLOCTYPE` (or `LEDADDLALLOCTYPE`) onto the voucher line, and send
`VATEXPAMOUNT` = AMOUNT on every non-party ledger line, as the screen voucher has them. A master
with "GST" but a blank "Appropriate to" or method is refused (`APPROPRIATION_INCOMPLETE`).
Accounting invoices send none of this (charges stay refused in that mode).

## GST status: a required read-back check (both modes)

Rule (user, 2026-11-26): after every post, the re-exported voucher must be `VCHGSTSTATUSISINCLUDED=Yes`
and not `VCHGSTSTATUSISUNCERTAIN=Yes`. Anything else is a **failed post**, reported
(`tia/tally/verify.py`: `GST_STATUS_UNCERTAIN`, `GST_STATUS_NOT_INCLUDED`, `GST_STATUS_MISSING`). Both
calibrations check it on every voucher they post.

Each mode in `state/tally_calibration.json` carries `gst_status: {passed, finding}`; the posting gate
refuses a mode whose calibration vouchers are not proven Included (`GST_STATUS_NOT_CALIBRATED`):
- **accounting_invoice: blocked.** Its three calibration imports are Uncertain. Note: in the test
  company both purchase ledgers have "Inventory values are affected = Yes", so those bills went
  ledger-only into stock ledgers, which `check_mode` now refuses anyway. Next: the user enters
  CAL-ACC/004 by hand into a ledger that does not affect inventory; export and compare.
- **item_invoice:** CAL-ITEM/001 and 003 read back Included; recorded by `calibrate-item --step
  charges` (rows `8 GST status …`) and written by `--step finalize`.

### CAL-ACC/004: an accounting invoice entered on screen (user, 2026-11-26)

New ledger "Repairs & Maintenance @18%" created by hand (Indirect Expenses, inventory not affected,
GST Applicable, Services, Taxable, SAC 998719, CGST/SGST 9, IGST 18). Voucher 29-Oct-2026,
Accounting Invoice: 10,170.00 + CGST 915.30 + SGST 915.30, round-off entered as −0.60 on the debit
side (`ISDEEMEDPOSITIVE=Yes`, AMOUNT +0.60), party Cr 12,000.00. GST status **Included**.

Compared (read-only) with the Uncertain import 2359/26-27:

| | 2359/26-27 (import) | CAL-ACC/004 (screen) |
|---|---|---|
| Debit ledger master | "Purchase @5% Local": plain, **no GST details** (no taxability, rate, HSN), affects stock | GST Applicable, `TAXABILITY` Taxable, `GSTTYPEOFSUPPLY` Services, `HSNCODE` 998719, `RATEDETAILS` 9/9/18 |
| Line: taxability, type of supply, HSN | empty | `GSTOVRDNTAXABILITY` Taxable, `GSTOVRDNTYPEOFSUPPLY` Services, `GSTHSNNAME` 998719, `GSTSOURCETYPE`/`HSNSOURCETYPE` Ledger |
| Line `RATEDETAILS` | duty heads only, no rates | CGST 9, SGST 9, IGST 18 |
| `VATEXPAMOUNT` on the non-party lines | empty | = AMOUNT |
| GST status | Uncertain | Included |

**Cause of Uncertain (most likely):** the debit ledger had no GST rate or HSN/SAC, so Tally could
not classify the line ("As per Masters/Company" found nothing). Consequence for posting: in
accounting-invoice mode the debit ledger must carry GST details whose rate matches the bill; tia
must check this before posting, never fill it in on the voucher by guess. Not proven yet: an
*import* into such a ledger (CAL-ACC/005, same figures), with and without `VATEXPAMOUNT`.

### Fix and calibration plan (user, 2026-11-26)

1. **Masters:** any purchase/expense ledger tia creates carries GST details (`masters.gst_ledger`:
   applicability, type of supply, taxability, HSN/SAC, rate; `describe_gst_ledger` is shown to the
   user first). `plain_ledger` refuses Purchase Accounts / Direct / Indirect Expenses / Fixed Assets
   unless `no_gst=True` (round-off, or a deliberate test). The calibration's purchase ledgers now
   carry HSN 25210090 @ 5%. The live test company's two purchase ledgers stay as created (plain).
2. **Ledger GST details are not a hard requirement yet.** `tia tally calibrate-acc` posts the same
   bill (10,170.00 + 915.30 + 915.30 − 0.60 = 12,000.00) two ways:
   - **CAL-ACC/005** into "Repairs & Maintenance @18%" (GST details on the ledger); the line repeats
     them as the screen does (`LineGst` source "ledger").
   - **CAL-ACC/006** into "Repairs & Maintenance (no GST details)" with the bill's printed rate and
     SAC on the voucher line only (`LineGst` source "voucher": no ledger source, infer applicability
     "Specify Details Here"; field values are a **hypothesis**).
   Each passes only if Tally's GST status is Included and the user confirms the taxable value in the
   tax analysis. `finalize` writes `modes.accounting_invoice.gst_status` (from 005) and
   `.ledger_without_gst_details.supported` (from 006). If 006 fails, posting requires GST details on
   the debit ledger and explains the error to the user (`LEDGER_NO_GST_DETAILS`).

**Results so far (2026-11-26):**
- CAL-ACC/004 (screen): the user read taxable **10,170.00**, tax 1,830.60, SAC 998719, nature "Local
  Purchase - Taxable". GST status Included.
- Ledger "Repairs & Maintenance (no GST details)" created (CREATED=1; no GST details, not inventory).
- **CAL-ACC/005 (import, ledger with GST details): Uncertain.** Lines, amounts, Σ=0, balances and the
  line's taxability / type of supply / SAC / rates all came back as sent; only the GST status
  failed. Compared field by field with 004, what 005 lacks on the expense line:
  `GSTOVRDNSTOREDNATURE` (nature of transaction, 004: System Inferred), `GSTOVRDNINELIGIBLEITC` and
  `GSTOVRDNISREVCHARGEAPPL` (004: Not Applicable), and the Cess / State Cess rate rows. Also different:
  round-off −0.60 (005 credit `ISDEEMEDPOSITIVE=No`; 004 entered on the debit side, `Yes`), and the
  header consignee/buyer fields (absent on the Included item imports too). Reading: sending some line
  GST fields stops Tally inferring the rest (the plain-ledger import 2359/26-27 did get "System
  Inferred").
  The user read 005's tax analysis: taxable 10,170.00, tax 1,830.60, SAC 998719: the figures were
  right, the **classification** was not.
- **CAL-ACC/007 (= 005 + the screen's line fields, round-off unchanged): Included.** So the missing
  nature of transaction / ITC / reverse-charge fields (and cess rows) were the cause; the round-off
  style and the header consignee fields do not matter. The planned fallback (CAL-ACC/008, no GST
  fields on the line at all) was not needed.
- **CAL-ACC/006 (ledger without GST details, the bill's rate and SAC on the voucher line, same
  fields): no GST flag at all** — not Included, not Uncertain, not even `VCHGSTSTATUSISAPPLICABLE`.
  Tally treats it as outside GST: it would be missing from the returns and its ITC lost, silently.
  New read-back code `GST_STATUS_NOT_APPLICABLE`. Whether Tally supports voucher-level GST details for
  such a ledger at all, or our field values are wrong, is decided by a voucher the user enters by
  hand (CAL-ACC/009) and a field-by-field comparison.
- **CAL-ITEM/005 (freight with the screen's appropriation fields): Included**; freight line, VATEXPAMOUNT
  and GST status identical to the screen voucher CAL-ITEM/004; stock value +23,961.00 (freight not in
  stock, as on the screen). User's tax analysis: taxable **24,461.00**, tax 1,223.06, HSN 25210090.
- CAL-ACC/007 tax analysis (user): taxable **10,170.00**, tax 1,830.60, SAC 998719.
- **CAL-ACC/009 (user, on screen, not saved):** with F12 "Modify GST & HSN/SAC related details" = Yes,
  a line into "Repairs & Maintenance (no GST details)" opens no GST/HSN screen; Ctrl+I More Details
  offers only "Assessable Value Calculation" and "GST Registration Details". **A ledger with GST
  applicability off cannot carry voucher-level GST.**

### Final records (2026-11-26, `state/tally_calibration.json`)

| Mode | passed | gst_status | charges | ledger without GST details |
|---|---|---|---|---|
| accounting_invoice | yes | **passed** (CAL-ACC/007) | not calibrated (refused) | **not supported** |
| item_invoice | yes | **passed** (CAL-ITEM/001, 003, 005) | **passed** (CAL-ITEM/005) | n/a |

Posting rule (`voucher.check_ledger_gst`, run by `import_xml(..., ledger_gst=…)`): an
accounting-invoice GST line must go into a ledger with GST applicability on and its own GST details
matching the bill (rate, HSN/SAC, type of supply), sent with the screen's line fields. Otherwise:
`LEDGER_GST_NOT_APPLICABLE`, `LEDGER_GST_DETAILS_MISSING`, `LEDGER_GST_RATE_MISMATCH`,
`LEDGER_HSN_MISMATCH`, `LEDGER_SUPPLY_MISMATCH`, `VOUCHER_LEVEL_GST_UNSUPPORTED`, `LINE_GST_MISSING`.
The dashboard offers (a) choose a GST-ready ledger or (b) update that ledger's GST details in Tally
after the user confirms; never a guess.

Known: the accounting calibration's bills a/b/c went ledger-only into stock-affecting purchase
ledgers (it posts with `to_xml()` directly, before `check_mode` existed); real posts are refused that
way (`LEDGER_AFFECTS_STOCK`).

`tia tally calibrate`'s finalize now keeps the other modes' records (a re-run used to rewrite the
whole file, which would have dropped the item-invoice record and every finding).

Calibration: `tia tally calibrate-item --step charges --confirm` posts **CAL-ITEM/005** (same
figures as 002, dated 28-Oct) and compares it with 004 (appropriation fields, VATEXPAMOUNT, GST
status); then `--step confirm-charges --taxable <value>` records what the **user** read in 005's
tax analysis; `--step finalize` sets `modes.item_invoice.charges.passed` only if every row passed.

Plan (each step stops for the user):
1. The user enters **CAL-ITEM/004** by hand in the test company with the same figures as 002.
2. tia exports it read-only and compares it with 002 field by field (and records whether the stock
   value includes the freight).
3. tia imports **CAL-ITEM/005** with those fields (figures shown first, user's yes). It passes only
   if the user sees **24,461.00** in its tax analysis and its re-export matches 004.
4. Fallback if the screen voucher does not include the freight either: a freight ledger that is
   itself taxable at the goods' rate (500.00 @ 5%), tax analysis 23,961.00 + 500.00. Needs a new
   ledger (asked first). For real companies, follow their own past practice.

The "stored tax = item rate × printed base" check stays: it proves the tax was stored as sent. It
does not prove Tally's own GST base, which tia cannot export (no REPORTNAME); that is a
user-confirmed row in the charges calibration.

CAL-ITEM/002 itself is left as it is (tia never alters or deletes a voucher). CAL-ITEM/001 and 003
have no charges.

### Tally keeps no assessable value on the voucher

A full export (`AllInventoryEntries.*`, `AllLedgerEntries.*`) and named FETCHes
(`GSTAssessableValue`, `AssessableValue`, `GSTTaxableValue`, `TaxableValue`, `AddlAmount`, …) return
no assessable or taxable value. Tally computes it in its GST reports, which tia does not export
(no REPORTNAME). So the automatic check is: the tax lines are stored unchanged, and they equal
Tally's own item rate (`RATEDETAILS`) × the printed base. That is **not** Tally's base: to see it,
open the voucher's tax analysis or GSTR-2 in Tally (CAL-ITEM/002 showed 23,961.00 there).

### Fetch details for item vouchers

- A plain `FETCH ALLINVENTORYENTRIES.LIST` leaves out `GODOWNNAME` and `RATEDETAILS`. Use the
  method form `AllInventoryEntries.*`, `AllInventoryEntries.BatchAllocations.*`, … to get them.
- The `NATIVEMETHOD *` export returns scalar fields only, never sub-lists.
- `DISCOUNT` comes back as `0` when there is none.

## Cost centres

The company has cost centres on, and "Purchase @5% Local" and "Round Off" have cost centres on.
Both item vouchers were sent **without** a cost-centre allocation and were accepted (CREATED=1, no
LINEERROR). The re-export (`AllLedgerEntries.CategoryAllocations.*`, and the same under the
inventory accounting allocation) shows no `CATEGORYALLOCATIONS`: Tally neither refused nor
auto-allocated. Caveat: no voucher with an allocation was exported, so the fetch path is not proven
on a positive case. For Part 3 (posting): learn from each company's own recent purchase vouchers
whether it allocates cost centres on purchases, and follow that (never invent an allocation).

## Ledger-only into an inventory ledger: blocked before Tally

Tally *accepts* a ledger-only voucher into a ledger with Inventory values are affected = Yes, and
the stock does not move. `tia` refuses it before sending: `ITEM_BILL_AS_LEDGER_ONLY` (the bill has
items) or `LEDGER_AFFECTS_STOCK` (any ledger-only line into such a ledger). Calibration step 5:
refused, 0 imports sent, no voucher in the books.

## Several companies loaded: imports go only where `SVCURRENTCOMPANY` says

CAL-ITEM/003 (10.000 MT × 815.00 = 8,150.00, CGST/SGST 203.75, round-off +0.50, total 8,558.00)
was imported with three companies loaded and **another company active on screen** (on purpose).
- Every request addressed to a company resolved to that company (`##SVCurrentCompany`).
- It landed in the test company only: all checks as for 001/002, stock 59.520 → 69.520 MT in Main
  (value +8,150.00).
- Read-only before/after on both other companies: identical October purchase vouchers (count and any
  `CAL-` reference), ledger count, stock items and closing quantities, and the Company change
  counters `ALTVCHID` / `ALTMSTID` (exposed, and unchanged). Neither other company had
  October purchase vouchers, so the change counters are the strong evidence here.
- Each other company's period covered 27-Oct-2026 and the served dates were inside the window, so
  the re-exports were valid (a wrong-period answer would fail the row, not pass it).

So the on-screen company does not matter for an import that names `SVCURRENTCOMPANY`; the
firm-profile check (same GUID, name, GSTIN, routing) still runs before every batch.

## Freight apportionment: plan for posting (Part 3)

Charges are refused for posting until the charges calibration passes (see the GST base gap above,
which comes first). Imports do not apportion freight into stock. Before mirroring it, ask the user to enter **one**
voucher by hand in Tally with freight apportioned to stock, export it, and learn the exact XML
fields Tally uses for the apportionment; then send those fields on import and verify the stock
value. Until then, follow each company's own past practice (how its recent purchase vouchers carry
freight), never a guess.

## Receipt Notes

Not supported. Detected only: voucher types with PARENT `Receipt Note` go into the profile, and the
calibration counts Receipt Note vouchers (0 here). If any exist, warn; never link.
