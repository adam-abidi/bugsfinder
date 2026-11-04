# BugsFinder

*The product is called BugsFinder. The Python package, the `bughunter` command,
`bughunter.yaml` and `bughunter.sqlite3` keep their names, so install and run
instructions below stay as they are.*

Automated website QA in Python: crawl a site the way a tester would, run ten
categories of checks in real browsers, and get a report a human can triage —
severity, reproduction steps, expected vs actual, an annotated screenshot and a
suggested fix for every finding. Confirmed bugs can then be dressed as Testbirds
bug-report drafts and exported as files, for you to copy into the platform by
hand.

It is a scanner for sites **you own or are authorised to test**. Read the
[legal note](#only-scan-sites-you-are-allowed-to-test) before the first run.

---

## Install

Python 3.11 or newer is required, and the scanner is tested on 3.14.

```bash
git clone <this repo> && cd bughunter
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pip install -e .                   # puts the `bughunter` command on your PATH
playwright install chromium        # or: playwright install chromium firefox webkit
```

Check it landed:

```bash
bughunter version
```

---

## Try it on the bundled broken site

The package ships a small shop with deliberate defects (dead links, a 500, a
redirect loop, missing alt text, low contrast, overlapping text, a faked mobile
viewport, Lorem Ipsum copy, duplicate titles). Scanning it is the fastest way to
see a full report:

```bash
bughunter demo --scan --format html,pdf,json,csv
```

That run takes about 65 seconds on a laptop and ends with something like:

```
Scan 20261102-054309-c64955 of http://127.0.0.1:8126/index.html
  8 pages, 82 findings, score 27.3/100 (grade E)
  Critical=2  Major=48  Minor=29  Cosmetic=3
  ...
  html  reports\demo\20261102-054309-c64955\report.html
```

`bughunter demo` on its own serves the site so you can click through it in a
browser and compare what you see with what the report says.

---

## Scan a real site

```bash
bughunter scan https://your-site.example                     # defaults: 15 pages, desktop + mobile, chromium
bughunter scan https://your-site.example --max-pages 40 --max-depth 3
bughunter scan https://your-site.example -d desktop,laptop,tablet,mobile -b chromium,firefox
bughunter scan https://your-site.example --check links,console,seo -f html,pdf,json,csv
bughunter scan https://your-site.example --out runs/nightly --db runs/nightly.sqlite3
bughunter scan https://your-site.example --fail-on critical  # exit 1 if anything is Critical (CI gate)
```

Every scan is stored in a SQLite history and written to its own folder under
`reports/<scan-id>/`:

```
reports/20261102-054309-c64955/
├── report.html      # the reviewable report (self-contained apart from the images)
├── report.pdf       # same report, paginated for sending to a client
├── report.json      # machine-readable, one entry per finding, form fields included
├── findings.csv     # 19 columns, opens straight in Excel
├── screenshots/     # one full-page capture per page and profile, plus a
│                    # `-window.png` of the live browser when it could be shot
└── annotated/       # the same captures with the problem boxed and captioned
```

`report.html` opens with the score ring and the arithmetic behind it, then the
findings grouped by page. Severity filters narrow the list on screen and are
switched off on paper. `report.pdf` is that same page printed by Chromium; the
folded "Technical evidence" panels stay folded there, so the PDF stays a triage
document and the HTML, JSON and CSV carry every detail. Printing it takes about
five seconds for a 133-page report, so both the CLI and the web UI write all four
formats; a stored scan can be re-rendered with `bughunter report <scan-id>`
(HTML, JSON and CSV) or `bughunter report <scan-id> -f pdf` for the PDF alone.

Every finding card also carries a **Testbirds form** block with the three lists
the tester has to pick from - Bug Category (`Crash`, `Malfunction`,
`Content issue`, `Display Error`, `Loading issues`, `Spelling/Grammar`, `Other`),
Occurrence (`Once`, `Sometimes`, `Always`) and Severity (`Low`, `Medium`, `High`,
`Critical`) - each with the one line explaining why it was chosen. They are the
same values `testbirds export` writes into a draft, derived from the same
evidence, so the report and the draft cannot disagree. Occurrence reads
`not measured` until the 5-run re-check has actually been run.

Useful options:

| Flag | Effect |
| --- | --- |
| `--device`, `-d` | `desktop`, `laptop`, `tablet`, `mobile` (comma separated) |
| `--browser`, `-b` | `chromium`, `firefox`, `webkit`, `operagx` |
| `--check` | run a subset of the ten checks |
| `--format`, `-f` | `html`, `pdf`, `json`, `csv` (default `html,json,csv`) |
| `--allow-domain` | let the crawler leave the start host |
| `--config`, `-c` | load a YAML profile |
| `--headful` | watch the browser work; on Windows each page is also photographed as a real window, address bar included |
| `--impolite` | remove the polite-mode guard rails (see below) |
| `--fail-on` | `critical`/`major`/`minor`/`cosmetic` for CI |

### Browsers

`chromium`, `firefox` and `webkit` are the engines Playwright downloads and
drives itself, so they need `playwright install <engine>` first.

`operagx` is different: it drives the Opera GX you already have installed,
through Playwright's Chromium driver. Nothing extra to download, and the report
labels those findings `Opera GX` so you can tell them apart.

```bash
bughunter scan https://your-site.example -b chromium,operagx
```

BugsFinder looks for Opera GX in its usual install folders. If yours sits somewhere
else, point at it:

```bash
set BUGHUNTER_OPERAGX_PATH=D:\Games\Opera GX\opera_gx.exe   # Windows
export BUGHUNTER_OPERAGX_PATH=/opt/opera-gx/opera-gx         # macOS/Linux
```

When the browser is missing the scan stops before it crawls anything, with the
path it looked for in the message. The web UI and the JSON API offer the same
choice; a browser that cannot be launched is shown greyed out as *not installed
here*, and posting for it is refused with a `422`.

---

## What gets checked

| Check | Looks at |
| --- | --- |
| `links` | HTTP status of every anchor, redirect chains and loops, links whose text names a different domain from the destination, off-site `target="_blank"` without `rel=noopener`, hrefs a script rewrites |
| `console` | JavaScript errors, failed network requests, mixed HTTP/HTTPS content |
| `layout` | horizontal scrolling, overlapping elements, clipped text, zero-size or failed images |
| `images` | missing alt text, broken loads, oversized files and badly downscaled images |
| `accessibility` | axe-core rules, colour contrast, form labels, heading order, missing `lang`, keyboard traps |
| `content` | doubled words, misspellings, regional spelling mixed on one site, empty list items, placeholder copy |
| `interactive` | dead buttons and tabs, dropdowns that do not update a dependent field |
| `performance` | load time, LCP, page weight, request count |
| `seo` | title and description presence/length, canonical, duplicate titles across pages |
| `responsive` | layout compared across the selected profiles, faked viewports, navigation that disappears with no toggle |

Findings are de-duplicated: the same dead nav link found on eight pages is one
finding with eight occurrences, not eight findings. Device-scoped checks
(`layout`, `responsive`, `interactive`, `accessibility`) stay separate per
profile, because a break at 390px really is a different defect from a break at
1920px.

The score is 100 minus a severity-weighted penalty per *distinct* defect, capped
so that ten minor issues cannot bury one critical one, and multiplied by how many
pages the defect reaches. The arithmetic is printed in the report, so a reviewer
can see why a site scored 27.3 rather than take it on faith.

---

## Polite mode

On by default, and the reason this is safe to point at a staging or production
site:

- at most 2 requests per second (default 1.5),
- `robots.txt` is fetched and disallowed URLs are skipped,
- forms are read but never submitted,
- no login is ever attempted, and no credentials are accepted,
- buttons and links whose label, id, class or href mentions `buy`, `checkout`,
  `pay`, `delete`, `sign in`, `log in`, `download` and similar are never clicked,
- off-site links are probed with `HEAD` only, never fetched into the crawl.

`--impolite` lifts the rate limit, the robots.txt rule and the click guard on
purpose, for a site you control and want pushed on. It is a deliberate opt-in per
run; nothing about it is silent.

---

## The web UI

```bash
bughunter ui --port 8777            # then open http://127.0.0.1:8777
```

The UI starts scans, shows live progress, serves each report and its screenshots,
keeps the scan history, and gives every finding a **Bug or usability problem?**
dropdown (`needs-review`, `bug`, `usability`, `not-a-problem`). Labels are stored
against the finding id in the history database, so the classification survives a
reload and is exported in `findings.csv` and `report.json`.

Five screens, one design sheet (`templates/_design.css.jinja`) shared with the
report so a Critical is the same red everywhere:

- **New scan** - URL, page and depth budgets, device chips with the resolution they
  imply, browser chips that say *not installed here* when the engine cannot be
  launched, one line of explanation per check, the polite-mode rules spelled out, a
  **Show the browser window** switch that runs the scan headful so each page is also
  photographed as a real window with its address bar, and a live count of the page
  captures the choices add up to.
- **Scan** - progress bar while it runs, then the score ring, the severity counts
  and the eight worst findings.
- **Review** - every finding with its label, filterable by current label, with a
  save bar that counts how many labels you changed.
- **Testbirds drafts** - the same findings dressed as bug-report drafts, ready
  count, duplicate flags and the usability notes kept in their own list.
- **Testbirds form view** - the ten fields in form order, each editable and each
  with its own Copy button.

`POST /api/scan` with a JSON body starts the same scans for scripting:

```bash
curl -X POST http://127.0.0.1:8777/api/scan -H 'content-type: application/json' \
  -d '{"url":"https://your-site.example","max_pages":5,"devices":["desktop"]}'
```

---

## History and diffs

```bash
bughunter history --db bughunter.sqlite3
bughunter diff <older-scan-id> <newer-scan-id> --db bughunter.sqlite3
bughunter report <scan-id> --format pdf          # re-render from stored results
```

`diff` compares findings by fingerprint, so it reports what is genuinely new,
what got fixed and what only changed severity — not what moved house because a
page URL changed.

---

## Testbirds bug-report drafts

A finding is not a bug report yet. `bughunter testbirds` dresses every finding
into the ten fields of the Testbirds **Bug Report** form, in the order the form
asks for them, so you can read one field off the screen and type it into
Testbirds yourself.

**The tool never submits anything to Testbirds.** There is no account, no login,
no upload and no request to the platform anywhere in this code path.

```bash
bughunter testbirds export <scan-id>                             # every draft, as files
bughunter testbirds export <scan-id> --known-bugs bugs.csv       # + the duplicate check
bughunter testbirds export <scan-id> --out drafts/ --max-bugs 3
bughunter testbirds occurrence <scan-id> <finding-id> --runs 5 --headful
bughunter testbirds captures   <scan-id> <finding-id>
bughunter testbirds screencast <scan-id> <finding-id>
```

`export` writes per bug a `testbirds/bug_<id>/` folder holding `bug_<id>.md`,
`bug_<id>.json` and `screenshots/` numbered `01..10`, plus one
`testbirds/usability_notes.md`. `bughunter ui` serves the same drafts two more
ways: `/testbirds/<scan-id>` is the **Review before submitting** list, and
`/testbirds/<scan-id>/<finding-id>` is the form view with a **Copy** button on
every field. Edits typed in the browser are saved to the history database and
win over the scanner's suggestions on the next export.

### The ten fields

1. **Bug Title** - `Area - Description`, checked against `^.{3,60} - .{5,120}$`.
   The warning names the half that is out of range instead of shrugging.
2. **Bug Category** - one of the seven values the form offers (Crash,
   Malfunction, Content issue, Display Error, Loading issues, Spelling/Grammar,
   Other), suggested from the check that produced the finding, with the reason
   next to it so you can overrule it knowing what you gave up.
3. **Occurrence** - `occurrence` re-opens the page and counts how often the same
   defect comes back, printing `Reproduced X out of 5 runs`: 1 is Once, 2-4 are
   Sometimes, 5 is Always. A defect that is read straight out of the served page
   (a dead link, missing copy) is pre-filled Always and the five runs are
   optional; a timing or interaction defect is left blank until measured.
4. **Severity** - Low/Medium/High/Critical from the U/S/R matrix, then adjusted
   one step for *a workaround exists* or *it blocks the main task*. The
   one-sentence reasoning is part of the field, and a category with no row in
   the matrix says which row it borrowed.
5. **Quick check** - Bug or usability problem. `--known-bugs bugs.csv` imports
   the export of bugs other testers already submitted and fuzzy-matches title
   and page against each draft: anything at **70% or more is warned about and
   blocks the draft** until you tick *this is still a new bug*.
6. **Confirmation checkboxes** - the five required boxes, never ticked for you.
   A draft is only called *Ready* once all five are on.
7. **Steps that led to the Bug** - numbered, one action per line, action word
   first, taken from what the scanner actually did and editable. A line that
   starts with anything other than an action word is flagged, not rewritten.
8. **Expected Result / Actual Result** - two separate fields, facts only.
9. **Screenshots** - between 1 and 10 per bug. `export` copies what the scan
   already captured; `captures` re-opens the page in a headed browser and shoots
   the visible window. A capture that is more than 60% one colour *and* holds no
   colour variety at all is flagged as a large blank area - a white page with
   text on it is not. Playwright only sees the page viewport, so on
   Windows the browser window itself is photographed with `PrintWindow()` - tab
   strip, address bar and page in one image. Headless runs, other platforms and
   windows that refuse to paint fall back to the viewport and the draft says the
   address bar is missing, so you know which shots to retake by hand.
10. **Screencast** - required for Crash, Malfunction, Loading issues, any media
    problem and any control that only misbehaves while it is used; the draft
    says `Screencast needed: yes/no` with the reason. `screencast` records the
    reproduction and converts it to MP4 with **ffmpeg** (an external binary, not
    a Python package). Without ffmpeg the webm is kept on disk, the exact
    conversion command is printed, and the draft says *Not uploadable yet*
    rather than pretending - `swf` is never produced and `webm` is never handed
    over as if the platform accepted it.

The Entry Test allows three bugs, so `export` ranks the drafts by certainty then
severity and stars at most `max_bugs_per_report` (default 3) as *Recommended to
submit*. Usability problems are never exported as bugs: they are listed in
`usability_notes.md`, and a finding you marked `not-a-problem` gets no folder.

The re-run commands obey the same rules as a scan: polite mode by default,
`robots.txt` honoured, the request rate kept low, forms never submitted, logins
never touched and buy/checkout/delete controls never clicked.

---

## Config profiles

```bash
bughunter config init bughunter.yaml     # writes the defaults
bughunter config show bughunter.yaml
bughunter scan --config bughunter.yaml   # a URL argument overrides the profile
```

A `bughunter.yaml` in the working directory is picked up automatically.
`bughunter.example.yaml` in this repo documents every key.

---

## Only scan sites you are allowed to test

A scanner is a load, and its interactive checks click buttons in a real browser.
Before the first run on anything that is not your own machine:

- Scan sites **you own**, or for which you hold **written permission** to test.
  Unauthorised access testing is illegal in most jurisdictions (for example the
  CFAA in the US, the Computer Misuse Act in the UK), permission-scoped or not.
- Respect the operator's rules: keep polite mode on, honour `robots.txt`, stay
  inside the crawl and rate limits you agreed, and test against a staging
  environment when one exists.
- Never point it at a site with real user accounts, live payments or production
  data. `--impolite` can activate destructive controls; that is only ever
  acceptable on a throwaway environment you control.
- Reports contain screenshots and URLs that may expose unpublished features or
  personal data. Handle them as confidential.

The Testbirds export follows the same rules, spelled out:

- **Never log into or submit anything to Testbirds automatically.**
- **Never submit forms, log in, buy, or contact the tested company.**
- **Respect robots.txt and keep the request rate low.**
- **Scan only sites you own or have permission to test.**

This tool is provided as-is, with no warranty. You are responsible for how it is
used.

---

## Project layout

```
bughunter/
├── cli.py            Typer commands: scan, report, history, diff, testbirds, config, demo, ui
├── webapp.py         FastAPI app: scan form, live status, report, review labels, drafts
├── engine.py         the scan loop: crawl, snapshot, run checks, de-duplicate, score
├── browser.py        Playwright session, device profiles, throttle, polite guards
├── windowcapture.py  photographing the browser's own window on Windows
├── crawler.py        same-origin BFS with depth and page budgets
├── config.py         ScanConfig, device profiles, YAML profiles
├── models.py         Finding, ScanResult, severity/category enums, de-duplication
├── scoring.py        the score, grade and its published arithmetic
├── annotator.py      screenshot budget and the annotation overlay
├── reports.py        HTML/PDF/JSON/CSV writers
├── testbirds.py      the ten form fields, the Ready gate and the draft files
├── repro.py          re-runs for the occurrence count, captures and the screencast
├── db.py             SQLite history, scan diff and saved drafts
├── progress.py       progress bar and logging
├── checks/           the ten checks, plus the scan-level ones and word lists
├── templates/        one shared design sheet, the report, and the UI screens
├── assets/           bundled axe-core
└── demo_site/        the deliberately broken fixture site
tests/                pytest suite (unit + CLI + web + a real-browser end-to-end scan)
```

## Running the tests

```bash
python -m pytest                     # the whole suite
python -m pytest -m "not e2e"        # skip the real-browser scan if Chromium is absent
```

The suite covers the checks against synthetic DOM snapshots, the polite-mode
policy, de-duplication and scoring, every report format, the CLI, the web UI and
the history database. The Testbirds form model is tested field by field - title
regex, category mapping, the severity matrix and its adjustments, the occurrence
bands, the 70% duplicate line, the five confirmations and the Ready gate - and
one module launches a real Chromium against the bundled demo site, asserts that
the planted defects are found, merged and rendered, and exports their drafts.
That end-to-end module skips itself when Playwright's browser is not installed.
