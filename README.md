# TigerBook Directory Scraper
Automated scraper for Princeton's alumni and student directory ('tigernet.princeton.edu/people'). It logs in through Princeton's CAS, scrapes every profile URL, extracts every field shown on each profile dynamically, and exports to one clean UTF-8 CSV.

## Prerequisites
- Python **3.10 or newer**
- A Princeton NetID with access to TigerNet, and a way to approve Duo on first login
- Google Chrome is not required; Playwright installs its own Chromium

## How it works

1. **Authenticate:** Playwright opens Chromium and programmatically signs in through Princeton CAS with credentials from '.env'. Duo 2-factor Authentication cannot be bypassed programmatically, so it must be handled manually through a push notification. The authenticated session is saved to disk and reused, so Duo is only needed when the session expires (generally only on first Auth). Because of Duo, first time running the scraper should not use the '--headless' flag.
2. **Phase 1, Discovery:** Scraper scrolls through every page, collecting each unique profile ID, which can be translated into a profile URL. URLs and the current page number are saved after every page, so an interrupted run can resume near where it stopped.
3. **Phase 2, Extract:** Using the collected profile ID, the scraper navigates to every profile and dynamically extracts displayed fields. Fields are discovered from the page, rather than hardcoded, so profiles with extra or missing fields are handled in the CSV output
4. **Export:** Writes all profiles to a CSV, with the union of all fields as columns. Profiles that still fail after a retry are logged in "Inaccessible_Profiles.csv"

## Installation

```bash
git clone https://github.com/Merlin46/TigerBookScraper
cd TigerBookScraper
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

## Configuring credentials

```bash
cp .env.example .env
```

Edit `.env`:

```
PRINCETON_NETID=your_netid
PRINCETON_PASSWORD=your_password
```

`.env` is gitignored. Never commit it.

## Running

Single command:

```bash
python src/main.py
```

| Flag | Description                                                                                                                                                      |
|---|------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `--headless` | Run the browser with no visible window. Use after the first login.                                                                                               |
| `--limit N` | Stop after N profiles. Useful for testing.                                                                                                                       |
| `--output PATH` | Where to write the CSV.                                                                                                                                          |
| `--resume` | Keep existing checkpoints and continue. Without it, a run starts fresh and moves old checkpoints aside. To resume from old checkpoints, remove their timestamps. |

Typical full run:

First Run
```bash
python src/main.py 
```

Future Runs
```bash
python src/main.py --headless
```

If a run stops (network failure, expired session, Ctrl+C), continue with:

```bash
python src/main.py --headless --resume
```

**First login:** the first run needs one Duo push approval on your phone. The
session is then saved to `data/session_state.json` and later runs skip login until
it expires. If the saved session expires mid-run, the scraper stops with a clear
message. Delete `data/session_state.json` and run again with `--resume`.

## Output

| File | Contents |
|---|---|
| `tigerbook_output.csv` | Final export. One row per profile, one column per field. |
| `Inaccessible_Profiles.csv` | Profiles that failed twice, with both error messages. Only created if there are failures. |
| `discovered_urls.jsonl` | Phase 1 checkpoint: every profile URL found. |
| `discovery_state.json` | Phase 1 page position and completion flag. |
| `checkpoint_profiles.jsonl` | Phase 2 checkpoint: one JSON object per scraped profile. |

By default, the CSV and checkpoints are written under `src/data/`. The saved login
session is stored in `data/` relative to the directory you run the command from.
All of these are gitignored.

CSV details:
- UTF-8 encoded, with proper quoting of commas, quotes and newlines
- Columns: `display_name` and `profile_url` first, then all other fields in
  alphabetical order
- Missing values are empty cells, never `null` or `NaN`
- Values that begin with `=`, `+`, `-` or `@` are prefixed with `'` so spreadsheet
  apps don't treat them as formulas
- Fields with multiple entries (for example job history) are joined into one cell:
  `|` separates entries and `;` separates parts of one entry
- Private profiles are listed with their name, URL and marked "private" in the `profile_status` field. The scraper doesn't attempt to retrieve restricted fields.

**Importing into Google Sheets:** use File → Import → Upload, and **uncheck
"Convert text to numbers, dates, and formulas"** so phone numbers and years
keep their formatting.

## Resilience

- **Throttling.** A random 1–2.5 s delay between profiles and 0.8–2 s between
  directory pages, one browser, no parallel requests.
- **Retries.** A failed profile waits 5 s, then 10 s, 20 s and 40 s on consecutive
  failures. After 5 consecutive failures the run stops with progress saved.
  Failed profiles get one more attempt at the end of the run.
- **Rate limits and sessions.** HTTP 429/503 responses are treated as failures
  with backoff. A redirect back to CAS stops the run.
- **Progress tracking.** Checkpoints are written every 50 profiles and
  flushed on any exit, including Ctrl+C. Half-written checkpoint lines left by a
  crash are skipped when loading.
- **Cookie banner.** The site's consent dialog is dismissed automatically
  (it prefers "Reject all").

## Known limitations

- First login requires a human to approve Duo 2FA (cannot be programmatically bypassed), so a completely fresh run would need one step of human intervention
- Avatar URLs expire after 2 hours (TigerBook architecture fdesign)
- A complete redesign of TigerNet would require certain selector fields to be updated
- Full run takes ~6 seconds per profile (due to throttling, rate limiting handling), so scraping the entire directory would require 9-10 days
- Only fields visible to your logged-in account are collected

## Architecture

src/
    main.py         CLI Entry point: Parses flags, prepares checkpoint files, runs phase 1 & 2 of profile scraping
    auth.py         Handles CAS login, Duo, session save/reuse, and clean shutdown
    scraper.py      Phase 1 discovery with pagination, Phase 2 profile extraction, retry pass for failed profiles, CSV export. Also handles loading checkpoints
    checkpoint.py   Checkpoint read/write helpers used by both phases + auth.py
    data/           Output folder for all program files. Includes checkpoints, list of discovered URLs, state of discovery (for resuming Phase 1), list of inaccessible profiles, login session state (to reuse across runs), and is default output directory for final CSV. Gitignored by default.
.env.example        Template for Princeton CAS login credentials
requirements.txt    Dependencies (playwright, python-dotenv)

## Data Handling

The TigerBook directory contains highly sensitive personal information, including contact info, addresses, employment history, gender/sexuality identity, etc. The website's TOS prevents the use of this information for bulk outreach, and does not allow for distribution of this information in any way by end users. Important to consider the implications of scraping this data, and how it is stored (especially if saved online through google sheets, etc.).

