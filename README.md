# Lead Extraction & Mobile Site Auditing Pipeline (v4.8)

A local-first, SQLite WAL micro-CRM and automated lead intelligence pipeline for US & Indian local service businesses.

Harvests Google Maps listings, runs modular Playwright Gate 0 + dual mobile/desktop audits, discovers contact/leadership emails with `dnspython` MX safety, evaluates visual flaws with Gemini Vision, routes leads into priority lanes, generates diagnosis-matched outreach sequences, and tracks today-only follow-ups + 30-day cohort analytics in a FastAPI + HTMX cockpit.

---

## Architecture Overview

```
Google Maps Harvester (core/c1_scraper.py)
          ↓
Modular Site Auditor (core/auditor.py -> auditor_gate0, auditor_capture, auditor_probes)
          ↓
Contact & MX Enrichment (core/contact_enrichment.py) + Gemini Vision (core/visual_auditor.py)
          ↓
v4 Lane & Diagnosis Classifier (core/v4_classifier.py + core/classifier.py)
          ↓
Grounded Outreach Sequence (core/v4_outreach.py + core/pitch_generator.py)
          ↓
SQLite WAL DB + Automatic Rolling Backups (core/database.py + core/v4_preflight.py)
          ↓
FastAPI + HTMX Cockpit (dashboard.py -> /, /followups, /leads, /contacted, /analytics)
```

---

## Directory Structure

```
lead_extraction_pipeline/
├── main.py                         # CLI pipeline runner (harvest + audit)
├── dashboard.py                    # FastAPI + HTMX Verification Cockpit (http://127.0.0.1:8000)
├── config.json                     # v3 + v4 thresholds, lanes, outreach rules, and hardening config
├── requirements.txt                # Runtime & test dependencies (Playwright, FastAPI, Pillow, dnspython)
├── .env.example                    # Environment variable template (Gemini keys, SMTP, passcode)
├── .gitignore                      # Git ignore rules (includes data/, venv/, *.db*)
├── .gitattributes                  # Enforces CRLF on Windows .bat files
├── pytest.ini                      # Automated pytest discovery settings
├── README.md                       # Documentation & quickstart guide
├── run.bat                         # Unified Windows launcher (setup, scraper, cockpit, 30-day, tests)
│
├── core/                           # Core pipeline package
│   ├── __init__.py                 # Public package exports
│   ├── auditor.py                  # Auditor orchestrator & compatibility facade
│   ├── auditor_gate0.py            # Gate 0 quarantine, WAF/directory/chain detection & eligibility
│   ├── auditor_capture.py          # Dual mobile/3600px desktop capture, Pillow guards & overlays
│   ├── auditor_probes.py           # DOM/JS extraction, six-pillar scoring & v4.1c business probes
│   ├── c1_scraper.py               # Google Maps extractor (Chrome + Chromium fallback + geo-grid)
│   ├── classifier.py               # Legacy/v3 qualification gate & scoring
│   ├── v4_classifier.py            # v4 triage lanes, opportunity scoring & diagnosis classification
│   ├── visual_auditor.py           # Whole-page Gemini Vision evaluation & score adjustment
│   ├── contact_enrichment.py       # Deep same-origin contact crawler, email ranker & MX validator
│   ├── pitch_generator.py          # AI outreach orchestration, fallback engine & key rotation
│   ├── v4_outreach.py              # Diagnosis-matched grounded outreach prompts, templates & validator
│   ├── v4_operations.py            # 0->2->5 follow-up scheduler, send safety & v4 analytics
│   ├── v4_preflight.py             # Rolling online WAL backups & read-only /api/v4/health checks
│   ├── email_sender.py             # SMTP sender with pre-send deliverability & daily cap safety
│   ├── database.py                 # SQLite WAL schema, migrations & atomic query helpers
│   ├── real_world_db.py            # Ephemeral real-world test DB lifecycle & merge helpers
│   └── test_30day_runner.py        # Daily US + IN 8-industry 30-day cohort batch runner
│
├── templates/                      # Jinja2 templates (queue, followups, leads, contacted, analytics)
├── static/                         # Theme-variable CSS, theme.js & vendored HTMX
├── scripts/                        # Maintenance, health/config wizard, NANPA seed, 30-day & real-world CLIs
├── tests/                          # Offline automated pytest suite
└── data/                           # Local SQLite DB, backups/ & screenshots (git-ignored)
```

---

## Prerequisites (Windows)

- **Python 3.10+** (recommended: **Python 3.12**; check **"Add python.exe to PATH"** or install the `py` launcher)
- **Internet connection** during initial setup (`pip` packages + Playwright Chromium download)
- **Google Chrome** *(optional)* — falls back cleanly to Playwright's bundled Chromium when absent.
- **Local non-cloud-synced path** *(recommended)* — keep active `.db` files outside OneDrive/Dropbox/Google Drive to prevent SQLite WAL file lock contention.

---

## Quickstart (`run.bat`)

Double-click `run.bat` to open the unified launcher menu:

1. **Setup / Repair Environment** (`[1]`) — detects Python 3.10+, validates/rebuilds `venv/`, installs dependencies (`requirements.txt`), installs Playwright Chromium, initializes SQLite WAL DB, and preserves `.env`.
2. **Run Lead Scraper & Auditor** (`[2]`) — interactive query & country prompt saving to `data/lead_pipeline.db`.
3. **Open Verification Cockpit** (`[3]`) — launches `http://127.0.0.1:8000` (Daily Queue, `/followups`, `/contacted`, `/leads`, `/analytics`, `/api/v4/health`, `/api/v4/analytics`).
4. **Real-World Test** (`[4]`) — runs an isolated scrape + audit session with Geo-Grid (`auto`/`on`/`off`) and `--no-profile` options.
5. **Seed NANPA Prefixes** (`[5]`) — populates offline mobile/landline prefix lookup table.
6. **Basic Settings Wizard** (`[6]`) — updates `.env` (Gemini API keys, Gmail/SMTP) and core `config.json` settings.
7. **Health Check** (`[7]`) — checks Python packages (`Playwright`, `FastAPI`, `Pillow`, `dnspython`), Chromium binary, v3 + v4 SQLite WAL schema, Gemini API keys, and SMTP logins.
8. **Run Automated Tests** (`[8]`) — runs `pytest tests/ -v`.
9. **Re-Audit / Upgrade Leads** (`[9]`) — upgrades eligible uncontacted leads to the latest auditor.
10. **Run 30-Day Batch** (`[10]`) — executes daily US + India 8-industry extraction/audit/vision/top-10 cohort batch with automatic rolling WAL backup & preflight logging.

### Direct CLI Shortcuts

```cmd
run.bat               # Interactive launcher menu
run.bat setup         # Setup/repair environment (--non-interactive supported)
run.bat start         # Interactive Google Maps harvest + site audit
run.bat dashboard     # Open Verification Cockpit (http://127.0.0.1:8000)
run.bat 30day         # Run daily US + IN 8-industry 30-day cohort batch
run.bat real-test     # Ephemeral test session (--query, --location, --grid, --max-results)
run.bat reaudit       # Upgrade eligible existing leads to latest auditor
run.bat inspect       # Inspect DB table & outreach counts
run.bat nanpa         # Seed offline FCC/NANPA phone prefix table
run.bat health        # Verify packages, v4 schema, Gemini keys, SMTP, and Playwright
run.bat test          # Run automated pytest suite
```

### Manual Python Commands

```powershell
venv\Scripts\activate

# Run pipeline using config.json queries or custom target
python main.py
python main.py --query "med spa Austin TX" --country US

# Re-audit existing leads without scraping
python main.py --skip-scrape --re-audit

# Launch Verification Cockpit dashboard
python dashboard.py --open-browser

# Run automated test suite
python -m pytest tests/ -v
```

---

## Shipping / Moving to Another Device

1. Clone via Git (`git clone ...`), then run `run.bat setup` (`[1] Setup / Repair Environment`).
2. Exclude `venv/`, `data/`, `__pycache__/`, `.pytest_cache/`, and `*.db*` when packaging manually (`run.bat setup` automatically recreates any stale or foreign `venv/`).
