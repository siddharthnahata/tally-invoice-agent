# Handoff: GST portal GSTR-2B fetch and GSTIN lookup (for tally-invoice-agent)

How GSTPilot logs into the GST portal, fetches GSTR-2B, and looks up GSTINs,
written so a separate Python tool can reuse it. Everything here comes from
reading the code at commit `ccac3f7` (v4.0.1). Every claim is marked as one of:

- **confirmed live:** the code comments record a check against the real portal;
- **in use:** the app depends on it daily, so it works in practice;
- **unverified:** the route exists but nothing in GSTPilot calls it, so no real
  response shape is recorded anywhere in this repo.

All GSTINs, names and numbers below are synthetic placeholders.

---

## 0. The main difference from the flow you described

You want a **visible browser where the user types username, password and
captcha themselves**. GSTPilot does not work that way:

- The browser is **Puppeteer-driven Chromium, headless by default**.
- The user types username and password into **GSTPilot's own form** (or they
  come from a saved, `safeStorage`-encrypted account).
- The API types them into the portal page with `page.type`.
- The captcha is **screenshotted out of the page** and shown in an in-app modal.
  The user (or the remote solver) types the answer there, and the API types it
  into the page.

What carries over unchanged is everything **after** the dashboard appears:

- how a successful login is detected;
- the WAF-safe navigation;
- the GSTR-2B fetch, including multi-part periods;
- the taxpayer-search and filing-history calls;
- cleanup.

So the recommendation in §G is to reuse that post-login code as is and swap
the login step for a **human-in-the-browser** wait. That is a small, contained
change.

---

## A. Structure

```
GSTPilot/
├── main.js                     Electron main: starts the API, HTTP proxy to it (apiFetch), 2B -> Excel
├── preload.js                  window.gstApp.* bridge (login, submitCaptcha, logout, downloadGstr2bBulk, checkFilingStatus…)
├── renderer.js                 UI: captcha modal, login controller, Tab 1 batch, re-auth-on-expiry
├── shared-helpers.js           pure logic: isValidGSTIN, findMatchingEntry, extractGstr2bInvoiceTax, period helpers
├── .claude/docs/gst-domain.md  confirmed-live GSTR-2B / GSTR-1 / GSTR-3B JSON semantics  ← read this
└── api/                        ← the portable part (plain Node, no Electron)
    ├── package.json            express, puppeteer, puppeteer-extra(+stealth), uuid
    └── src/
        ├── index.js            Express on 127.0.0.1:$PORT, /health, route mounting, SIGTERM -> destroyAll
        ├── middleware/api-key.js   optional x-api-key (open when no keys file; GSTPilot runs it open)
        ├── routes/auth.js      POST /auth/login, /auth/captcha, /auth/logout
        ├── routes/returns.js   POST /returns/gstr2b/download-json, /returns/gstr2b/download-json-bulk (+ GSTR-1/3B)
        ├── routes/public.js    POST /public/taxpayer, /public/filing-status, /public/financial-years, /public/filing-frequency
        ├── routes/notices.js   (not relevant here)
        └── services/
            ├── session-manager.js  one Chromium per session: launch options, UA/client hints, download dir, 30-min idle reaper
            ├── rate-limiter.js     serial queue, 1200 ms minimum gap (GST_MIN_GAP_MS)
            └── gst-portal.js       ALL portal logic: login, navigation, 2B fetch, search APIs, settled-period cache
```

**How the pieces connect:** the renderer calls `window.gstApp.x()`. That goes
over IPC to `main.js`, which makes an HTTP POST to the local API (`apiFetch`,
`main.js:1449`, with a 180 s timeout and 900 s for bulk). The route calls a
`gst-portal.js` method, which drives the Puppeteer page that
`session-manager.js` owns. Everything below the IPC layer is plain Node.

Entry points:

| Feature | UI / IPC | API route | `gst-portal.js` method |
|---|---|---|---|
| Login | `createLoginController` → `gstApp.login` / `gstApp.submitCaptcha` (`renderer.js:562`, `:295`) | `/auth/login`, `/auth/captcha` | `initLogin` (`:153`), `submitLogin` (`:166`) |
| GSTR-2B, one period | `api-download-pdf` with `returnType:'GSTR2B'` (`main.js:4938`) | `/returns/gstr2b/download-json` | `downloadGstr2bJson` (`:1558`) |
| GSTR-2B, many periods | `gstApp.downloadGstr2bBulk` → `api-download-gstr2b-bulk` (`main.js:5609`) | `/returns/gstr2b/download-json-bulk` | `downloadGstr2bJsonBulk` (`:1610`) |
| Filing history (any GSTIN) | `gstApp.checkFilingStatus` → `api-filing-status`; Tab 1 `runBatch` (`renderer.js:1092`) | `/public/filing-status` | `getPublicFilingStatus` (`:1724`) |
| Taxpayer details (any GSTIN) | **not called by the app** | `/public/taxpayer` | `getPublicTaxpayerDetails` (`:1686`) |
| Filing frequency | **not called by the app** | `/public/filing-frequency` | `getPublicFilingFrequency` (`:1745`) |
| Logout | `endGstSession` (`renderer.js:262`) → `api-logout` | `/auth/logout` | `sessionManager.destroySession` |

(Line numbers are `api/src/services/gst-portal.js` unless another file is
named.)

---

## B. Browser and session

**Engine:** Puppeteer 24 through `puppeteer-extra` with the **stealth plugin**
(`session-manager.js:1-9`). GSTPilot supplies a bundled Windows Chromium via
`PUPPETEER_EXECUTABLE_PATH` (`main.js:91`). No Electron `BrowserWindow` touches
the portal.

**Launch** (`SessionManager.createSession`, `session-manager.js:29`): **one
Chromium process per session.**

- **Launch flags:** `--disable-blink-features=AutomationControlled` and
  `--window-size=1280,900`. On Linux it also adds `--no-sandbox` and the
  related flags, but **never** `--single-process`: that breaks downloads.
- **Headless:** `PUPPETEER_HEADLESS`. GSTPilot sets it from the
  **Settings › headless** toggle (default on). Run standalone on Windows, it
  defaults to **visible**.
- **User-agent and client hints:** rebuilt from the **actual** Chromium version
  (`browser.version()`): `platform:'Windows'`, `platformVersion:'15.0.0'`, and
  Chromium / Google Chrome brands at the same major version. *The comment
  records that a stale or spoofed UA mismatched with `sec-ch-ua` is caught by
  the portal's bot defence and returns Access Denied.* `GST_UA_OVERRIDE=0`
  turns this off, but only for testing.
- **Profile:** no `userDataDir`, so each session gets a **throwaway temp
  profile**. Cookies never touch a persistent profile.
- **Downloads:** set per session to `%TEMP%/gst-api-downloads/<sessionId>`.

**Opening the login page** (`initLogin`):
`page.goto('https://services.gst.gov.in/services/login', {waitUntil:'networkidle2', timeout:60000})`.
This is the **only** `page.goto` in the whole flow. Every page after login is
reached by clicking (see §F, WAF).

**Submitting** (`submitLogin`):

1. Wait for `#username` (10 s), then type into `#username`, `#user_pass` and
   `#captcha` with a 30 ms delay per key.
2. Click `button[type="submit"]`.
3. Race a navigation wait (5 s) against `_waitForLoginResult` (6 s, then 2 s
   more). `_waitForLoginResult` (`:2723`) waits for any of: URL changed, a
   captcha image, an error element, or a dashboard URL.

**How success is detected (in use):**

```js
const isLoggedIn = currentUrl.includes('fowelcome') || currentUrl.includes('dashboard');
```

URL only: no cookie check and no API probe. On failure the API reads the first
visible element among `.error-msg, .alert-danger, #err_message, .err,
.text-danger` (`_getErrorMessage`). If a captcha image is present
(`#imgCaptcha, .captcha-img, img[alt*="captcha" i]`), it screenshots the
**element** as base64 and returns `needsCaptcha:true`.

**After success:**

1. `_dismissPopup` clicks "Remind me later" or a modal close button, if one
   appears.
2. `session.userInfo` is scraped from the dashboard text: the first
   GSTIN-shaped match and `Welcome <name> to`.
3. `_navigateToReturnsDashboard`, despite its name, **clicks through to Search
   Taxpayer** (`/services/auth/searchtp`). That page is the base for every
   later search API call.

**Timeouts:**

| Where | Value |
|---|---|
| Login page load | 60 s |
| `#username` appears | 10 s |
| Login result | about 5–8 s |
| Menu navigation | 8–12 s |
| File download | 30 s (60 s on Linux); `GST_DOWNLOAD_TIMEOUT_MS` |
| Any API call, app side | 180 s; bulk 900 s (`GSTPILOT_API_TIMEOUT_MS` / `_BULK_MS`) |
| Idle session | 30 min, swept every 5 min; this closes the browser |

**If the user closes the window:** not handled. GSTPilot normally runs headless
and the user never sees the window. With headless off, closing it kills the
Chromium the session owns. The next Puppeteer call throws (`Target closed` /
`Protocol error`), which the route returns as HTTP 500 with that message.
`isSessionExpiredResponse` does not see that as expiry, so there is no
re-login. **Your tool must handle this itself:** listen for
`browser.on('disconnected')`.

**If the session expires mid-fetch** (`isSessionExpiredResponse`,
`renderer.js:224`):

- **Counts as expired:**
  - HTTP **401** (other than an API-key 401);
  - a body containing `invalid session`, `session expired`,
    `session invalid`, `please login again` or `not logged in`.
- **Does not count:** **403** is "permission denied", not expiry. Treating it
  as expiry was a real bug.
- **What happens:** the call is retried **exactly once** after a fresh login
  (`withReauthRetry` `:244`; Tab 1 `reAuthenticate` `:1047`).
- **The retry must read the new session id** inside the call
  (`ctx.getSessionId()`). An earlier bug retried with the old, expired id and
  always failed.
- ⚠ For GSTR-2B specifically, see §C, "not generated": an expired session can
  be misreported there as "not generated".

---

## C. GSTR-2B fetch

**Mechanism: portal JSON API called from inside the logged-in page** (confirmed
live). There is no UI download of a file. The page's own `fetch()` sends the
request, so cookies, `Origin` and `Sec-Fetch-*` headers are exactly what the
portal's Angular app would send.

**Steps in order** (`_ensureGstr2bPageOnce` `:1467`, then
`gstr2bFetchPeriodInPage` `:83`):

1. **Click through, never goto:** SERVICES → RETURNS → **RETURNS DASHBOARD**
   (`_openReturnsDashboard` `:1374`). Fail on `/error/accessdenied`, and wait
   for a `<select>`.
2. On the dashboard, select the **financial year**, then the quarter (derived
   from the month), then the **month**, and click **SEARCH**.
3. Find the tile whose text is exactly `GSTR-2B` and click **its own**
   Download button. Tiles repeat, so a bare "Download" match hits the wrong
   tile.
4. Wait for a page or tab whose URL contains **`gstr2b.gst.gov.in`**. The
   portal sometimes opens a new tab and sometimes navigates the same tab; both
   are handled.
5. From that page, for each period:

   ```
   GET /gstr2b/auth/api/gstr2b/getjson?rtnprd=MMYYYY           (same-origin, page cookies)
   ```

   - The request is **stateless**: confirmed live, it returns any period you
     ask for, whatever is on screen. So steps 1–4 run **once per call**, even
     for a 12-month range.
   - If the response's `data.fc` (file count) is > 0, the documents are **not**
     in this response. Fetch them separately and merge each `docdata` section
     array:

     ```
     GET /gstr2b/auth/api/gstr2b/getjson?rtnprd=MMYYYY&fn=1 … fn=fc
     ```

6. Close the 2B tab and restore `session.page` (`_closeGstr2bPage` `:1443`). If
   the tab is left open, the next navigation in the session is hijacked.
7. The whole page-reaching step is wrapped in `_withRetry` (3 attempts,
   300 ms apart). Live, the menu click once landed on Search Taxpayer instead,
   and a plain retry fixed it.

**Headers and cookies:** none are set by hand for 2B. It is a bare
`fetch(url)` in the page context, so the browser attaches the portal's session
cookies and its own headers. *(The search APIs in §D do set JSON headers; see
there.)* No cookie names are read, stored or logged anywhere.

**Bulk:** `downloadGstr2bJsonBulk` reaches the page using the **first uncached
period**, then fires every period's fetch **concurrently** (`Promise.all` of
one `page.evaluate` each). The comment explains that `page.evaluate` must get a
**real function**, not a source string. A string goes to `Runtime.evaluate`,
the arguments are **silently dropped**, and every fetch returns `{}`.

**Choosing return periods:** the caller passes an explicit list of `MMYYYY`
strings plus a `financialYear`. The FY is used only to drive the dashboard
dropdowns in step 2. GSTPilot has **no "bill month + next 1–2 months" logic**.
The Books Audit fetches the same month range as the books
(`getMonthRange`, `shared-helpers.js`; caller at `renderer.js:4714`). For your
need, just build the list yourself:

```python
def periods_for_bill(month: int, year: int, ahead: int = 2) -> list[str]:
    out = []
    for i in range(ahead + 1):
        m = (month - 1 + i) % 12 + 1
        y = year + (month - 1 + i) // 12
        out.append(f"{m:02d}{y}")
    return out          # periods_for_bill(11, 2026) -> ['112026', '122026', '012027']
```

Caveats:

- **Opening the page:** the 2B page is opened using the first period. A range
  that crosses a financial year still works after that, because every fetch
  passes its own `rtnprd`.
- **Unverified:** what the dashboard does when the opening period's 2B tile
  has no Download button (for example, a future month). Put the bill month,
  which certainly exists, first.
- **Timing:** 2B for month M is generated on the **14th of M+1**. So "bill
  month + 2" will often legitimately come back as not generated.

**Detecting "2B not generated yet"** (`gstr2bFetchPeriodInPage`): the first GET
returning **non-2xx**, or **2xx with no `data`**, is reported as
`notGenerated:true`. The single-period route then returns
`{status:'NOT_FILED', error:'GSTR-2B has not been generated for this period.'}`
and the bulk route sets `notGenerated` per period.

⚠ **This is too broad, and worth fixing in a port.** A 401/403 from an expired
session, or a 5xx while the portal is down, is also reported as "not
generated". Sort them out explicitly:

- **401** → session expired;
- **5xx** → portal down, so retry;
- **200 with an error body** → read the portal's own error code. *Unverified:*
  no real "not generated" body is recorded here; capture one.

A failed **part** (`fn=n`) is reported correctly as an error, not as "not
generated".

**Large files** (confirmed live): one real period's summary was 36 KB with
`fc=1`, and part 1 was 1.1 MB holding 348 b2b and 940 cdnr documents.

- If you fetch only the summary, the call looks like a success but contains
  zero documents.
- Over GSTPilot's HTTP route, every period comes back **base64 inside one JSON
  response**, and the 900 s bulk timeout exists for this.
- A sidecar should write straight to the output file instead.
- Express's `10mb` limit applies to **requests** only.

**Output:** the raw portal JSON, unchanged (`{ "data": { … } }`), with the parts
merged into `data.docdata`. It is cached on disk only when the period is
**settled** (see §E). GSTPilot turns it into Excel separately
(`buildGstr2bExcel`, `main.js:2587`), and those column choices show which
fields are actually read.

Redacted sample. Shape from the code and `.claude/docs/gst-domain.md`; values
synthetic:

```jsonc
{
  "data": {
    "gstin": "<OWN_GSTIN>",
    "rtnprd": "102026",
    "version": "1.0",
    "gendt": "14-11-2026",
    "fc": 1,                                  // present => documents were split into fn=1..fc (already merged here)
    "itcsumm": {
      "itcavl": {
        "nonrevsup": {                        // ITC available, NOT reverse charge: b2b + cdnr typ 'D'
          "b2b":  { "txval": 100000.0, "igst": 0, "cgst": 9000.0, "sgst": 9000.0, "cess": 0 },
          "b2ba": { "txval": -500.0,   "igst": 0, "cgst": -45.0,  "sgst": -45.0,  "cess": 0 },
          "cdnr": { "txval": 200.0,    "igst": 0, "cgst": 18.0,   "sgst": 18.0,   "cess": 0 },
          "igst": 0, "cgst": 8973.0, "sgst": 8973.0, "cess": 0      // flat roll-up = sum of the nested objects above
        },
        "revsup":   { /* reverse-charge purchases, same shape */ },
        "othersup": { /* ITC-REDUCING: cdnr typ 'C' (supplier credit notes) */ }
      },
      "itcunavl": { /* ineligible ITC, same bucket structure */ }
    },
    "docdata": {
      "b2b": [
        {
          "ctin": "<SUPPLIER_GSTIN_1>", "trdnm": "SUPPLIER ONE PVT LTD",
          "supprd": "102026", "supfildt": "11-11-2026",
          "inv": [
            {
              "inum": "INV/0001/26-27", "dt": "05-10-2026", "val": 118000.0,
              "pos": "27", "typ": "R", "rev": "N",
              "itcavl": "Y", "rsn": "",               // rsn = reason when itcavl = "N"
              "srctyp": "e-Invoice",
              "irn": "<64-hex IRN>", "irngendate": "05-10-2026",
              "imsStatus": "N",                       // N=No action, A=Accepted, R=Rejected, P=Pending
              "txval": 100000.0, "igst": 0, "cgst": 9000.0, "sgst": 9000.0, "cess": 0
              // OLDER periods (before roughly Apr 2024–Apr 2025): no flat tax fields; instead
              // "items": [{ "rt": 18, "txval": …, "igst": …, "cgst": …, "sgst": …, "cess": … }]
            }
          ]
        }
      ],
      "b2ba": [ { "ctin": "…", "trdnm": "…", "inv": [ { "inum": "…", /* same fields as b2b */ } ] } ],
      "cdnr": [
        {
          "ctin": "<SUPPLIER_GSTIN_2>", "trdnm": "SUPPLIER TWO LLP", "supprd": "102026", "supfildt": "…",
          "nt": [                                     // ⚠ NOT "inv"
            { "ntnum": "CN/07/26-27",                 // ⚠ NOT "inum"
              "typ": "C",                             // C = supplier's credit note (reduces your ITC); D = debit note
              "dt": "20-10-2026", "val": 2360.0, "pos": "27", "rev": "N",
              "itcavl": "Y", "rsn": "", "imsStatus": "N",
              "txval": 2000.0, "igst": 0, "cgst": 180.0, "sgst": 180.0, "cess": 0 }
          ]
        }
      ],
      "cdnra": [ /* same as cdnr: nt / ntnum */ ],
      "isd": [], "isda": [], "impg": [], "impga": []
    }
  }
}
```

Field notes:

- **Confirmed live:**
  - `cdnr`/`cdnra` use `nt`/`ntnum`. Reading `inv` returns `[]` with no error.
  - Tax fields come in two schema generations. Normalise them the way
    `extractGstr2bInvoiceTax` does (`shared-helpers.js:234`).
  - `itcsumm` buckets can be **absent** when they are empty.
- **Used but not separately verified:** `irn`, `irngendate`, `srctyp`,
  `imsStatus` and `rsn` are read straight into the Excel export
  (`main.js:2685`). No comment records checking them against real data.
- **Never read by GSTPilot:** the original-invoice fields on `b2ba`/`cdnra`
  (the amended document's original number and date). Treat their names as
  **unverified**.
- **Imports:** `impg`/`impga` are *assumed* to use `inv`/`inum`. No real
  import sample has been checked (`shared-helpers.js:98`).

---

## D. GSTIN lookup (logged-in taxpayer search)

**How it is called after login:**
`callPortalApi(sessionId, url, method, body)` (`:1835`). It:

1. queues the call on the **serial rate limiter**;
2. ensures the page is on `/services/auth/searchtp` (`_goToSearchTaxpayer`
   `:2758` opens the "Search Taxpayer" dropdown and **clicks** the "Search by
   GSTIN/UIN" link);
3. runs this in the page:

```js
fetch(url, { method, credentials: 'include', headers: {
  'Content-Type': 'application/json',
  'Accept': 'application/json, text/plain, */*',
  'Accept-Language': 'en-US,en;q=0.9',
  'X-Requested-With': 'XMLHttpRequest' }, body: JSON.stringify(body) })
```

The response is parsed as JSON and falls back to text. An empty body comes
back as a diagnostic object carrying `status`, `contentType`, the URL and the
**cookie names only**.

**The calls:**

| Purpose | Request | Status |
|---|---|---|
| **Filing history** (per period, per return type) | `POST https://services.gst.gov.in/services/api/search/taxpayerReturnDetails` body `{"gstin":"…","fy":"2026"}` (FY **start year**) | **in use**: Tab 1 checks hundreds of GSTINs with it |
| Taxpayer details (status, names, type, dates, address) | `POST https://services.gst.gov.in/services/auth/api/search/tp` body `{"gstin":"…"}` | **unverified**: route exists, never called |
| Filing frequency (monthly / quarterly per quarter) | `GET …/services/auth/api/search/taxpayerProfileDetails?fy=2026&gstin=…` | **unverified** ("verified 200" per a comment; no shape recorded) |
| FY dropdown for a GSTIN | `GET …/services/auth/api/dropdownfinyear?gstin=…` | **unverified** |

Notes:

- **Why the same-origin "prelogin" path** for filing history: the post-login
  variant lives on `publicservices.gst.gov.in` and is CORS-locked to the
  portal's Angular app. A logged-in page can call the same-origin path, and no
  captcha is enforced on it.
- **Filing history response** (**in use**; documented at `:1710` and consumed
  by `findMatchingEntry`, `shared-helpers.js:2249`):

```jsonc
{
  "status": "…",                       // top-level; "no records" text when the GSTIN has nothing (Tab 1 notes it)
  "filingStatus": [[                   // nested arrays — flatten fully before use
    { "fy": "2026-2027", "taxp": "October", "mof": "ONLINE", "dof": "11-11-2026",
      "rtntype": "GSTR1", "arn": "<ARN>", "status": "Filed" },
    { "fy": "2026-2027", "taxp": "Jul-Sep", "rtntype": "GSTR1FF", "status": "Filed", "…": "…" },
    { "fy": "2026-2027", "taxp": "Annual",  "rtntype": "GSTR9",   "status": "Filed", "…": "…" }
  ]]
}
```

How to read the filing-history fields:

- **`taxp`** can be a month, a range like `Jul-Sep`, a quarter key, or
  `Annual`.
  - The matching rules are in `matchesPeriod`.
  - Never use a substring match: it produced false positives.
- **Quarterly filers** show GSTR-1 as **`GSTR1FF`**.
- **Composition filers** show `CMP08` (quarterly) and `GSTR4`/`GSTR4X`
  (annual).
- **Filing frequency** can be inferred from GSTR1 vs GSTR1FF rows, or read from
  `taxpayerProfileDetails`.

**Fields you asked for that come from `search/tp`: unverified here.** GSTPilot
has never parsed this response. The portal's public-search response is widely
reported to look like the following (do not rely on it until you have captured
one real response):

```jsonc
{ "gstin": "<GSTIN>", "lgnm": "LEGAL NAME", "tradeNam": "TRADE NAME",
  "sts": "Active", "rgdt": "01/07/2017", "cxdt": "",           // registration / cancellation date
  "dty": "Regular",                                          // taxpayer type: "Regular" / "Composition" / …
  "ctb": "Private Limited Company", "stj": "…", "ctj": "…",
  "pradr": { "addr": { "stcd": "Maharashtra", "…": "…" } }, "nba": ["…"] }
```

For the state, the first two digits of the GSTIN are authoritative anyway.

**Batching and pacing** (in use):

- `callPortalApi` (taxpayer details, filing frequency, FY list) goes through
  `rate-limiter.js`: **one call at a time, at least 1200 ms between starts**
  (`GST_MIN_GAP_MS`).
- **Filing history bypasses the limiter** (it calls `_callPortalApi`
  directly). Tab 1 paces it from the client instead: sequential calls and a
  **3 s pause every 50 GSTINs** (`renderer.js:1185`).
- Why pacing exists (from `rate-limiter.js`): a burst gets the IP a portal
  "system error, try after sometime" or a **decoy "invalid password"**
  cooldown.
- **One login serves the whole list.** The search APIs work for *any* GSTIN,
  so do not log in once per GSTIN.

**Caching:** none for lookups. Only the return JSON/PDFs are cached (§E).

**Telling failures apart from an invalid GSTIN:**

1. **Before calling:** a format check with `isValidGSTIN`
   (`shared-helpers.js:56`), regex
   `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$`. A bad format is
   reported as `Invalid GSTIN` and **never sent**. ⚠ The regex does **not**
   verify the check digit. Add the standard mod-36 checksum in your port, so a
   typo is caught locally.
2. **The call fails** (non-OK, thrown, or HTTP error): reported as `Error` with
   the message. An expired session triggers one re-login and a retry.
3. **OK, but nothing matches:** `Not Filed`. If there are no records at all
   and the top-level `status` says "no records", the note reads
   `No records on portal`.

   A well-formed GSTIN that is not registered ends up here. GSTPilot does not
   separate "unregistered" from "registered but never filed".

   *Unverified:* what the portal returns for an unregistered GSTIN. Capture it
   and map it explicitly.

---

## E. Logout and cleanup

- **Logout = close the browser.** `/auth/logout` → `destroySession`
  (`session-manager.js:128`):
  1. `browser.close()`;
  2. remove the session from the map;
  3. `rm -rf` its download dir.

  **GSTPilot never clicks the portal's own Logout.** The server-side portal
  session is simply abandoned and expires on the portal's side. If you want a
  clean server-side logout (it may matter for "already logged in elsewhere";
  see §F), click the portal's Logout link before closing. That is
  **unverified** in this repo.
- **Cookies and storage:** there is nothing to clear. No `userDataDir` is set,
  so the profile is a Puppeteer temp directory that goes away with the
  browser. No cookie is ever read out, persisted or logged.
- **Leak guards:**
  - **Every** caller ends a session through `endGstSession`: on re-auth,
    captcha refresh, three wrong captchas, run end or stop, or a job skipping
    an account.
  - The API reaps idle sessions after 30 min.
  - `/health` reports `openSessions`.
  - SIGINT/SIGTERM run `destroyAll`.
  - A Chromium process is *not* freed just because you stop using its id.
- **Credentials:** held in memory (`pendingCredentials`) only between
  `/auth/login` and a successful captcha, then nulled. Nothing about the
  captcha is saved (since 4.0.1).
- **What stays on disk:**
  - **The return cache** in `PDF_CACHE_DIR`:
    - GSTPilot: `%APPDATA%/gstpilot/pdf-cache`; standalone: `%TEMP%/gst-pdf-cache`.
    - Files: `GSTR2B_<GSTIN>_<MMYYYY>.json` (plus GSTR-1/3B JSON and PDFs).
    - **Plain text, holding client data, with the GSTIN in the filename.**
    - Written **only for settled periods**: two or more calendar months old
      (`_isPeriodSettled`, `:444`). The same rule is applied **on read**.
      Failures are never cached.
  - **Diagnostics:** only with `GST_DEBUG=1`. `_dumpDiag` writes a full-page
    screenshot, the page HTML and the tab URLs to `%TEMP%/gst-diag/`. **These
    contain client data.** Keep it off in production and delete the files
    after debugging.
  - **Stale download dirs:** removed after 24 h at startup.

---

## F. Errors seen live, and how the code handles them

| Situation | What actually happens | Handling |
|---|---|---|
| **Direct URL navigation** (`page.goto` to any deep page) | The F5 WAF answers `/error/accessdenied` (the request carries `Sec-Fetch-Site: none`) and **poisons the session** | Reach every page by **clicking** the real nav (`Sec-Fetch-Site: same-origin`). Check for `/error/accessdenied` after each navigation and throw. *This cost the most debugging time; it is the portal-side equivalent of the Tally collection-cache trap.* |
| **Bot detection** (Akamai/F5) | Spoofed or stale UA versus client hints → Access Denied | Stealth plugin, `AutomationControlled` disabled, UA rebuilt from the real Chromium version |
| **Rapid requests / rate limit** | "System error, try after sometime", or a **decoy "invalid password"** during a cooldown | Serial limiter with a 1.2 s gap; 3 s pause every 50 filing checks; jobs leave 2 s between accounts. No automatic back-off on the error itself |
| **Captcha refresh** | The portal issues a **new captcha after *any* failed attempt**, including a correct captcha with a wrong password | Always display the **latest** image. If the error text mentions username, password or credential, stop and report bad credentials instead of blaming the captcha (`isBadCredentialsMessage`) |
| **Three wrong captchas** | That login attempt is **burned**: even a *correct* captcha then returns a bogus "invalid username or password" | Close the session and start a brand-new login before asking a human (`renderer.js:433`) |
| **"Bad credentials" fluke** | One bad-credentials read can be a misread captcha | Unattended jobs retry the whole login once more before skipping (`runHeadlessJobLoginWithRetry`) |
| **Session expired** | 401, or a body containing "invalid session", "session expired", "please login again" or "not logged in"; the API says `Invalid session` (404) once it has reaped the session | One re-login and one retry, reading the new session id. 403 is *not* expiry |
| **Flaky menu click** | Navigating to Returns Dashboard once landed on Search Taxpayer | `_withRetry` (3×) around page-reaching steps |
| **New tab versus same tab** | The 2B Download sometimes opens a tab, sometimes navigates in place | `_getLatestActivePage` and `_closeGstr2bPage` (restore `session.page`; never close the main tab) |
| **2B split into parts** | The summary alone has `fc>0` and no documents. It **looks like success** | Always fetch `fn=1..fc` and merge |
| **`page.evaluate(string, args)`** | Arguments are silently dropped and `{}` is returned | Always pass a real function |
| **Portal hangs** (often `/auth/captcha`) | A fetch with no timeout left the UI frozen forever | 180 s / 900 s caps returning `{ok:false,timedOut:true}` |
| **Portal downtime** | Not separately detected; shows up as a navigation timeout, `accessdenied`, or 5xx | Reported as a plain error. For 2B, it is **misclassified as "not generated"** (§C) |
| **OTP prompts** | **Not handled and not seen.** The code has no OTP path | Your human-login design covers it for free: the user completes the OTP in the browser before the dashboard URL appears |
| **Multiple logins / "already logged in elsewhere"** | **Not handled and not recorded.** Each GSTPilot session is a fresh profile, and the portal's own Logout is never clicked | *Unverified.* Watch for it. Clicking the portal's Logout before closing is the likely mitigation |
| **Linux `--single-process`** | Downloads silently time out | Never add it |
| **Leaked browsers** | One Chromium per skipped account, until the 30-min sweep | Close every session on every exit path (§E) |

Related Tally lessons (`.claude/docs/tally-integration.md`), relevant to
tally-invoice-agent:

- Tally **caches a collection by name for the whole session**, so a changed
  TDL under the same name returns stale fields. Use a new name per definition
  change.
- Voucher export **ignores date filters** outside Tally's current period.
- `REFERENCE` versus `VOUCHERNUMBER` depends on direction: a purchase uses
  REFERENCE, a sale uses VOUCHERNUMBER, and a note uses VOUCHERNUMBER.
- A note's side comes from its GST ledger, not its voucher-type name.
- On the GSTR-2B side, a 2B `typ:'C'` note pairs with a books **Debit Note**,
  and `typ:'D'` with a **Credit Note**. See `gst-domain.md`.

---

## G. Reuse

### What is portable and what is glue

| Portable (plain Node, reuse as is) | GSTPilot / Electron glue (do not take) |
|---|---|
| `api/src/services/gst-portal.js`: navigation, 2B fetch, `gstr2bFetchPeriodInPage`, search APIs, settled-period cache | `main.js`: IPC handlers, `apiFetch`, Excel builders, `utilityProcess` launch |
| `api/src/services/session-manager.js`: launch, UA and client hints, download dir, reaper | `renderer.js`: captcha modal, login controller, Tab 1 batch UI, auto-solve |
| `api/src/services/rate-limiter.js` | `preload.js`, `index.html` |
| `api/src/routes/*` + `index.js` (only if you want the HTTP server) | captcha-solver client, saved accounts, `safeStorage` |
| Pure rules worth porting to Python: `isValidGSTIN`, `matchesPeriod` / `findMatchingEntry`, `extractGstr2bInvoiceTax`, `_isPeriodSettled` | |

### Recommendation: (a), a Node sidecar CLI built on GSTPilot's own `api/src/services`, with a human-login step added

**Why not (b), Python + Playwright:**

- **It means re-learning the hard part.** The value is not the calls (there
  are about four URLs). It is the dozen live-confirmed traps in §F, plus the
  bot-detection setup.
  - Puppeteer's `puppeteer-extra-plugin-stealth` has no equally maintained
    Playwright-Python equivalent.
  - Akamai's UA and client-hint consistency check would need re-verifying
    from scratch, against a portal you can only test with real logins.
- **Two copies drift.** Every portal change would need fixing twice.

**Why not plain (a), the existing HTTP API as is:** its login *requires*
username and password in the request body, and it types them itself. That
contradicts your "no passwords handled by the tool" rule.

**The shape:** a small CLI (`gstp`, roughly 150 lines) that `require`s
`session-manager`, `gst-portal` and `rate-limiter` unchanged, and replaces only
the login:

1. `sessionManager.createSession()` with `PUPPETEER_HEADLESS=0`, giving a
   visible Chromium with the same stealth and UA setup.
2. `page.goto(GST_LOGIN_URL)`. The **user types everything**: username,
   password, captcha, and an OTP if asked.
3. Poll until the URL contains `fowelcome` or `dashboard` (the same rule as
   `submitLogin`), with a timeout (default 5 min). Also listen for
   `browser.on('disconnected')`, which means the user closed the window. An
   optional `--confirm` mode waits for a line on stdin instead.
4. Repeat `submitLogin`'s post-login steps: `_dismissPopup`, scrape
   `userInfo`, `_navigateToReturnsDashboard`, then set
   `session.loggedIn = true`.
5. Call `downloadGstr2bJsonBulk(...)` and/or `_callPortalApi(...)` exactly as
   the routes do. Write the result straight to `--out`.
6. `destroySession()` in a `finally` (optionally click the portal's Logout
   first), then exit.

Pros:

- **Maximum reuse:** every WAF and 2B fix comes along, and GSTPilot fixes can
  be pulled in by copying three files.
- **No secrets pass through your tool**, and OTP and captcha are handled by
  the human.
- **A process boundary** keeps Node out of your Python code.

Cons:

- **A Node runtime and a Chromium** ship with tally-invoice-agent. You can
  point `PUPPETEER_EXECUTABLE_PATH` at an installed Chrome to save about
  150 MB, but then the UA must still be built from *that* binary's version,
  which the code already does.
- **It is a copy (or a submodule) of three files.** Choose deliberately which
  one; a submodule keeps it in sync.
- **The `notGenerated` over-classification must be fixed** in your copy (§C).
- **`sessionManager` is a singleton** that starts a reaper timer. Call
  `process.exit` when done, or `clearInterval(sessionManager.cleanupTimer)`.

**One login, both jobs.** Every login costs the user a captcha. So let one
invocation do both:

```
gstp run    --fetch-2b --periods 102026,112026,122026 --fy 2026-27 \
            --lookup 27AAAAA0000A1Z5,29BBBBB1111B1Z6 --lookup-fy 2026 \
            --out result.json [--expect-gstin <OWN_GSTIN>] [--login-timeout 300] [--no-cache]
gstp fetch-2b     --periods 102026,112026 --fy 2026-27 --out 2b.json      # shorthand
gstp gstin-lookup --gstins A,B,C --fy 2026 --out lookup.json               # shorthand
```

About these flags:

- **No `--gstin` for 2B:** the 2B is always the **logged-in** taxpayer's.
  `--expect-gstin` just guards against the user logging into the wrong client.
  The check compares against `userInfo.gstin`, which is scraped from the
  dashboard text; confirm this works on a live account.
- **`--fy`** is the dashboard FY of the **first** period. Pass the bill month
  first.

**Output schema**: JSON on stdout or `--out`. Progress goes to **stderr** as
JSON lines, for example `{"event":"waiting_for_login"}`,
`{"event":"logged_in","gstin":"…"}` and `{"event":"period","rtnprd":"…","state":"ok"}`.

```jsonc
{
  "schema": "gstp/1",
  "loggedInGstin": "<OWN_GSTIN>",
  "startedAt": "2026-11-24T10:00:00Z", "finishedAt": "…",
  "gstr2b": {
    "periods": [
      { "rtnprd": "102026", "state": "ok", "cached": false, "parts": 1, "data": { /* raw portal `data` object, parts merged */ } },
      { "rtnprd": "112026", "state": "not_generated" },
      { "rtnprd": "122026", "state": "error", "error": "HTTP 503" }
    ]
  },
  "lookup": {
    "results": [
      { "gstin": "…", "state": "ok",
        "details": { /* raw search/tp response */ },
        "filing": { "fy": "2026", "filingStatus": [ /* flattened taxpayerReturnDetails rows */ ] } },
      { "gstin": "…", "state": "invalid_format" },
      { "gstin": "…", "state": "not_found" },
      { "gstin": "…", "state": "error", "error": "…" }
    ]
  }
}
```

The 2B `state` and lookup `state` values are mutually exclusive. Keep
`not_generated` and `not_found` **separate from** `error`; that is the bug
noted in §C.

**Exit codes:**

| Code | Meaning |
|---|---|
| 0 | Everything requested came back `ok` (a `not_generated` 2B period still counts as success) |
| 2 | Bad arguments |
| 3 | Login abandoned: the user closed the browser window |
| 4 | Login timed out (dashboard never reached) |
| 5 | Logged-in GSTIN ≠ `--expect-gstin` |
| 6 | Session expired mid-run and could not continue (the human must log in again) |
| 7 | Portal blocked or unreachable (`/error/accessdenied`, navigation failure, WAF cooldown) |
| 8 | Partial: output written, but at least one item is `error` |
| 1 | Unexpected internal error |

The JSON file is written on 0 and 8, and when possible on 6 and 7 as well.
Your Python side then needs only `subprocess.run([...], capture_output=True)`,
`returncode` and `json.load`.
