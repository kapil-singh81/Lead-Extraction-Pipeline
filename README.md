# Lead Extraction & Mobile Site Auditing Pipeline

A zero-cloud, deterministic micro-CRM and automated lead intelligence pipeline for local service businesses.

Harvests Google Maps listings, performs deep headless mobile audits (real load times, TTFB, DOM node bloat, tap-to-call links, JSON-LD social/email extraction), deterministically qualifies leads, and serves an interactive 1-click verification cockpit.

---

## Architecture Overview

```
Google Maps Harvester (Playwright)
          ↓
Mobile Conversion Auditor (Playwright Mobile Context)
          ↓
Deterministic Qualification Gate & Scoring (classifier.py)
          ↓
Local SQLite WAL Database (data/lead_pipeline.db)
          ↓
FastAPI + HTMX Verification Cockpit (dashboard.py)
```

---

## Directory Structure

```
lead_extraction_pipeline/
├── main.py                     # CLI pipeline runner (harvest + audit)
├── dashboard.py                # FastAPI + HTMX Cockpit (http://127.0.0.1:8000)
├── config.json                 # Thresholds, rankings, and operational settings
├── requirements.txt            # Python runtime & test dependencies
├── .gitignore                  # Git ignore rules (includes data/ and venv/)
├── .gitattributes              # Enforces CRLF on Windows .bat files
├── README.md                   # Documentation & quickstart guide
├── run.bat                     # Single unified Windows launcher (setup, scraper, cockpit, tests)
│
├── core/                       # Core pipeline package
│   ├── __init__.py             # Public package exports
│   ├── auditor.py              # Mobile site auditor & telemetry
│   ├── c1_scraper.py           # Google Maps extractor (Chrome + Chromium fallback)
│   ├── classifier.py           # Lead qualification & scoring
│   ├── database.py             # SQLite WAL access layer
│   └── pitch_generator.py      # 8-approach outreach copy generator
│
├── templates/                  # Jinja2 templates (dashboard UI)
├── static/                     # Static CSS & vendored HTMX
├── scripts/                    # Maintenance & utility scripts
├── tests/                      # Automated pytest suite
└── data/                       # Local SQLite DB & Chrome profiles (git-ignored)
```

---

## Prerequisites (Windows)

- **Python 3.10+** (recommended: **Python 3.12**; during install check **"Add python.exe to PATH"** or install the `py` launcher)
- **Internet connection** during initial setup (`pip` packages + Playwright Chromium download)
- **Google Chrome** *(optional)* — if Chrome is not installed on a device, the scraper automatically falls back to Playwright's bundled Chromium.

---

## Quickstart (`run.bat`)

Double-click `run.bat` to open the unified launcher menu:

1. **First-time setup** — select **[1] Setup / Repair Environment** (detects Python 3.10+, rebuilds any stale/copied `venv/`, installs dependencies, downloads Playwright Chromium, and initializes `data/lead_pipeline.db`).
2. **Run Scraper & Auditor** — select **[2]** (custom query prompt, saves to `data/lead_pipeline.db`).
3. **Open Verification Cockpit** — select **[3]** to launch `http://127.0.0.1:8000`.
4. **Real-World Test (Temporary Session)** — select **[4]** to run a full live scrape + audit + cockpit session for your query & location (with Geo-Grid `auto` / `on` / `off` control, optional max-results limit, and optional `--no-profile` clean-browser stress mode); all test leads vanish automatically when you close the runtime.

### Direct CLI Shortcuts

```cmd
run.bat               # Interactive menu (Setup, Scraper, Cockpit, Real-World Test, NANPA, Health, Tests)
run.bat setup         # Run setup/repair directly (--non-interactive supported)
run.bat start         # Interactive Google Maps harvest + mobile audit
run.bat dashboard     # Open Verification Cockpit (http://127.0.0.1:8000)
run.bat real-test     # Real-world ephemeral test session (--query, --location, --grid, --max-results, --no-profile)
run.bat nanpa         # Seed offline FCC/NANPA mobile vs. landline table
run.bat health        # Verify Python packages, Playwright, and SQLite DB
run.bat test          # Run automated pytest suite
```

### Manual Python Commands

```powershell
venv\Scripts\activate

# Run using default queries from config.json
python main.py

# Target a specific query and country
python main.py --query "commercial roofer Dallas TX" --country US

# Re-audit existing database leads without scraping new ones
python main.py --skip-scrape --re-audit

# Launch local FastAPI web cockpit on http://127.0.0.1:8000
python dashboard.py --open-browser

# Run automated test suite
python -m pytest tests/ -v
```

---

## Shipping / Moving to Another Device or User

1. **Preferred**: Clone via Git (`git clone ...`), then run `run.bat` and choose **[1] Setup / Repair Environment** (or `run.bat setup`).
2. **If sharing as a ZIP/folder**: Exclude `venv/`, `data/`, `__pycache__/`, `.pytest_cache/`, and `*.db*` files so you don't ship machine-specific virtual environments, browser session locks, or local databases.
3. If `venv/` from another device *was* accidentally included, `run.bat setup` detects the mismatched path and recreates a clean local `venv/` automatically.
