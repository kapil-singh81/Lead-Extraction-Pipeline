# Lead Extraction, Auditing & Outreach Cockpit (`v4.11`)

A local-first lead generation, website auditing, and outreach workspace built for finding local service businesses (US & India), spotting real website conversion problems, scoring opportunities out of 100, writing plain-English outreach messages with AI, and managing follow-ups from one browser dashboard.

Everything runs locally on your machine using Python, Playwright, FastAPI, HTMX, and SQLite (WAL mode). No external SaaS database or paid CRM subscription is required.

---

## Table of Contents

1. [What This Tool Does (In Plain English)](#1-what-this-tool-does-in-plain-english)
2. [Before You Start (Requirements)](#2-before-you-start-requirements)
3. [First-Time Setup (Step-by-Step)](#3-first-time-setup-step-by-step)
4. [Main Launcher Menu (`run.bat`)](#4-main-launcher-menu-runbat)
5. [Using the Web Dashboard (`http://127.0.0.1:8000`)](#5-using-the-web-dashboard-http1270018000)
6. [How Classification, Scoring, Ads & Outreach Work](#6-how-classification-scoring-ads--outreach-work)
7. [Workspaces & Sandboxes](#7-workspaces--sandboxes)
8. [Command-Line Reference (Optional Power-User Commands)](#8-command-line-reference-optional-power-user-commands)
9. [Project Structure](#9-project-structure)
10. [Troubleshooting & Common Questions](#10-troubleshooting--common-questions)

---

## 1. What This Tool Does (In Plain English)

When you run a search (for example, `"med spa Austin TX"` or `"schools delhi"`), the pipeline runs through six automatic stages:

1. **Extracts Google Maps Listings:** Scrolls Google Maps results (and expands to a geographic grid automatically for large searches), capturing business names, ratings, review counts, phone numbers, websites, and Sponsored ad markers while deduplicating repeat businesses.
2. **Audits Each Website Automatically:** Opens every business website in a mobile browser and a desktop browser, takes screenshots of both, checks page speed/layout/forms/booking flows, detects website builders (WordPress, Wix, GoDaddy, Blogger, Shopify, Webflow, etc.), and checks for active **Google Ads**, **Meta Pixel**, **Bing Ads**, and **TikTok Pixel** tags (filtering out false signals like YouTube embeds).
3. **Finds & Verifies Contact Channels:** Crawls contact/about/team pages for email addresses, validates mail servers (`MX` DNS checks) to filter dead/fake emails, extracts WhatsApp/Facebook/Instagram links, and classifies US phone lines (Mobile vs Landline vs Toll-Free) using an offline FCC/NANPA database.
4. **Optional AI Visual Critique (Gemini Vision):** Inspects the captured mobile and desktop screenshots to rate visual polish, clarity, and missing trust details.
5. **Routes Leads Into 5 Clear Lanes & Scores `0–100`:** Separates outdated redesign prospects (*Prime Rebuild*), broken inquiry/booking flows (*Conversion Fix*), businesses with no working site (*No-Site Separate*), blocked/broken pages (*Quarantined*), and already-modern sites (*Modern / Skipped*).
6. **Writes & Tracks Outreach in One Cockpit:** Generates 3 subject lines, a Day 1 email, a Day 1 WhatsApp/SMS message, Follow-Up 1, and Follow-Up 2 in simple everyday language—then lets you review and send directly via Gmail/SMTP or open WhatsApp/forms and track replies and deals.

---

## 2. Before You Start (Requirements)

- **Operating System:** Windows 10 or Windows 11 (uses `run.bat` and PowerShell/CMD).
- **Python:** Python 3.10+ installed (recommended: **Python 3.12**) with **"Add python.exe to PATH"** checked (or the Windows `py` launcher installed).
- **Internet Connection:** Needed during setup (to download Python libraries, Playwright Chromium, and FCC phone prefix data) and when scraping/auditing live sites or calling Gemini AI.
- **Google Chrome *(Recommended)*:** The scraper uses your installed Chrome by default (`browser_channel: "chrome"`) and falls back to Playwright Chromium automatically if Chrome is unavailable.
  - **Important Tip for Review Counts:** Google Maps sometimes hides review counts (`"reviews hidden"`) on anonymous/signed-out sessions (*Limited View*). Opening the scraper profile (`data/chrome_lead_profile`) or running once with a signed-in Google account restores full review counts.
- **Folder Location Tip *(Recommended)*:** Place this repository in a normal local folder (such as `C:\Projects\lead_extraction_pipeline`) rather than inside `OneDrive`, `Dropbox`, or `Google Drive`. Cloud-sync folders can cause SQLite lock warnings while writing database files.

---

## 3. First-Time Setup (Step-by-Step)

You do not need to write any code or manually run complex commands to get started.

### Step 1: Double-click `run.bat`
This opens the interactive **Lead Extraction Pipeline - Main Launcher**.

### Step 2: Run `[9] Setup / Repair Environment`
Select **`9`** and press `Enter`. This automatically:
- Creates (or verifies) the isolated `venv\` Python environment.
- Installs all required libraries from `requirements.txt` (`FastAPI`, `uvicorn`, `Playwright`, `Pillow`, `dnspython`, `pytest`, etc.).
- Downloads Playwright's headless Chromium browser binary.
- Creates `data\screenshots\` and `data\backups\`.
- Copies `.env.example` to `.env` if you don't have one yet.
- Initializes the SQLite WAL database schema (`data\lead_pipeline.db`).
- Downloads and seeds the offline FCC/NANPA US phone-prefix table so landline vs mobile detection works offline.

### Step 3: Add Your API Keys & Email Settings
You can either run **`[5] Setup / Modify Basic Settings`** inside `run.bat`, OR open `.env` directly in any text editor and fill in:

1. **Gemini API Key(s)** *(Required for AI pitch generation & Gemini Vision visual audits)*:
   ```env
   GEMINI_API_KEYS=your-gemini-key-1,your-gemini-key-2
   ```
   - Multiple keys separated by commas are supported and rotate automatically if one hits a rate limit (`429`) or invalid key (`403`).
2. **Email Sending (SMTP / Gmail)** *(Required only if sending emails directly from the dashboard)*:
   ```env
   SMTP_USER=you@gmail.com
   SMTP_PASS=xxxx-xxxx-xxxx-xxxx
   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=465
   SMTP_FROM_NAME=Your Name
   ```
   - **Gmail Note:** Enable **2-Step Verification** on your Google account and create a 16-character **App Password** (`https://myaccount.google.com/apppasswords`). Never put your normal Gmail password here.
   - To rotate multiple outreach inboxes automatically, define `SMTP_ACCOUNT_1_USER`, `SMTP_ACCOUNT_1_PASS`, `SMTP_ACCOUNT_2_USER`, etc. (see `.env.example` for the exact format).
3. **Database Erase Password** *(Optional safety lock)*:
   ```env
   DB_ERASE_PASSWORD=choose-a-strong-passcode
   ```
   - Protects the destructive `/workspace/erase` page in the dashboard. Leave blank to keep database erasing locked.

### Step 4: Verify Everything Works (`[6]` & `[7]`)
- Run **`[6] Test System, DB, NANPA, API Keys, Gmail & Playwright Health`** to confirm every dependency, database column, API key slot, and SMTP configuration is healthy.
- Run **`[7] Run Automated Test Suite (pytest)`** to confirm all automated unit and UI tests pass cleanly.

---

## 4. Main Launcher Menu (`run.bat`)

Double-clicking `run.bat` displays options `[1]` through `[10]`:

| Option | What It Does | Where Data Goes |
| :--- | :--- | :--- |
| **`[1]` Normal Extraction** | Prompts for search query, city, and country (`US` / `IN`), scrapes Google Maps, audits websites, classifies leads, prepares AI/fallback pitches, and launches the dashboard. | `data/lead_pipeline.db` (`normal` workspace) |
| **`[2]` 30-Day Test Batch** | Runs your daily structured US + India multi-industry cohort batch (`core.test_30day_runner`), applies the Top-10 daily cutoff per run, backs up the DB first, and launches the dashboard. | `data/test_30day.db` (`test_30day` workspace) |
| **`[3]` Real-World Testing QA** | Runs a safe isolated extraction test into a temporary sandbox (auto-deleted when done unless you click **Save DB** in the dashboard) or a saved sandbox. Live SMTP email sending is **blocked** in sandboxes for safety. | `data/sandboxes/` |
| **`[4]` Open Unified Dashboard** | Opens the web cockpit at `http://127.0.0.1:8000` without starting a scrape. You can switch between `normal`, `test_30day`, and sandbox workspaces inside Settings. | Active workspace DB |
| **`[5]` Setup / Modify Basic Settings** | Guided CLI wizard to edit Gemini API keys, Gmail/SMTP credentials, and basic `config.json` defaults. | `.env` & `config.json` |
| **`[6]` Health Check** | Inspects packages, Playwright, SQLite v4 columns, NANPA prefixes, Gemini keys, and SMTP logins. | Read-only |
| **`[7]` Run Automated Tests** | Runs the offline `pytest` verification suite (`tests/`). | Ephemeral temp test DBs |
| **`[8]` Re-Audit / Upgrade Existing Leads** | Re-runs website audits, contact discovery, and updated v4 scoring/lanes on uncontacted leads in `normal` or `test_30day`. Protected contacted/manual leads are preserved. | Chosen workspace DB |
| **`[9]` Setup / Repair Environment** | Installs/repairs `venv`, Python dependencies, Chromium, SQLite schema, and NANPA prefixes. | Repo environment |
| **`[10]` Exit** | Closes the launcher. | — |

---

## 5. Using the Web Dashboard (`http://127.0.0.1:8000`)

Once the dashboard is open (`[4]`), you have five main screens in the left navigation bar plus workspace controls at the top:

### A. Daily Queue (`/`)
The split-screen **Daily Verification Queue** ranks your best uncontacted prospects by Opportunity Score (`0–100`) and lets you filter by **Outreach Lane** in the left sidebar or **Country** / **Quick Chips** (`All`, `WA`, `Mobile`, `Call`, `Speed`, `4.8+`) above the list.

Inside each lead card:
- **Header & Badges:** Business name, current status, lane badge, verified ad platform pills (`Google Ads`, `Meta Pixel`, `Google Maps Ads`), rating (`★ 4.4 (reviews hidden)` when Maps hides the count), website link, Google Maps link, inline **Edit Contact** pencil button, and **Opportunity Score**.
- **Visual Captures (`Mobile` / `Desktop` + `🔄 Re-Audit`):**
  - Switch between **Mobile** and **Desktop** screenshot tabs.
  - Click any screenshot to open the zoom viewer: desktop captures open wide and scroll vertically cleanly, with a **`100% Zoom` / `Fit Width`** toggle in the modal header for 1:1 inspection.
  - Click **`🔄 Re-Audit`** to immediately re-visit the live site, refresh mobile/desktop screenshots, run Gemini Vision (if enabled), and recalculate the lead's score and lane.
- **Business Diagnosis & Conversion Probe:** Shows the 4 scoring axes (`Viability`, `Visual Gap`, `Conv Pain`, `Trust Gap`), verified weak points in plain English, and quick verification links to **Meta Ad Library** and **Google Ads Transparency Center**.
- **Contact Info & Digital Channels:** Verified decision-maker or business emails, phone line type (`Mobile`, `Landline`, `Toll-Free`, `International / Other`), WhatsApp link, contact form link, Facebook, and Instagram.
- **Outreach Message Cockpit:**
  - Switch across **Day 1 (Email & DM)**, **Follow-Up 1**, and **Follow-Up 2** tabs.
  - Click **`⚙ Model / API`** to pick `Auto` or a specific Gemini model / API key slot.
  - Click **`✨ Generate AI Pitch`** (or **`Regenerate AI Pitch`**). Generation runs with a **30-second hard timeout**—if every key/model fails (e.g., `HTTP 404`, `429` rate limit, or timeout), the spinner stops cleanly, a clear warning banner explains the exact error, and deterministic backup copy is provided without losing any earlier AI pitch.
  - Click **`✉️ Review & Send`** to inspect/edit the recipient, subject option, sender account, and body before sending live email via SMTP, or click **Copy** (`C` for Email, `S` for DM/SMS).
- **Sticky Bottom Action Bar:** Log outreach (`Open WhatsApp`, `Send Email`, `WA Sent`, `FB Sent`, `Call Logged`, `Email Sent`, `Form Filled`), `Save & Next`, `Missing Info`, `Defer 24h`, or `Disqualify` (with keyboard shortcuts shown when clicking **`?`**). Disqualifying or deferring immediately removes the lead from the queue and updates the sidebar counters.

### B. Follow-Ups Today (`/followups`)
Lists only leads that have reached their automated **`Day 0 -> Day 2 -> Day 5`** follow-up schedule due today, excluding anyone who already replied, bounced, opted out, or was disqualified. You can mark `Follow-Up 1 Sent`, `Follow-Up 2 Sent`, or `Replied`.

### C. Contacted Leads (`/contacted`) & All Stored Leads (`/leads`)
- **`/contacted`:** Table of contacted prospects with outreach channel history, reply logs, delete-entry undo (reverts accidental logs cleanly), and CRM deal stage updates (`contacted`, `replied`, `mockup_sent`, `call_booked`, `closed_won`, `closed_lost`) plus deal value and notes.
- **`/leads`:** Master searchable table of every lead in the active workspace, filterable by status (`Outreach Ready`, `Deprioritized Cutoff`, `Missing Info`, `Deferred`, `Disqualified`, `Contacted`, `All`) and lane. Click any row to open the slide-over inspection drawer.

### D. Analytics (`/analytics`) & Settings Modal
- **`/analytics`:** Cohort performance across lanes, diagnoses, industries, response rates, and `30-Day` vs `All Time` conversion metrics.
- **`Settings` Modal:** Switch active workspaces (`normal`, `test_30day`, saved sandboxes), merge a reviewed sandbox cleanly into `normal`, or jump to the password-locked **`/workspace/erase`** page.

---

## 6. How Classification, Scoring, Ads & Outreach Work

### The 5 Outreach Lanes
| Sidebar Label | Internal Lane | Meaning |
| :--- | :--- | :--- |
| **Prime Rebuild** | `lane_prime_rebuild` | Dated visual presentation, legacy site builders (Wix, GoDaddy, Weebly, Blogger), broken hero/logos, or poor mobile layout (`visual_luxury_gap` high). |
| **Conversion Fix** | `lane_conversion_fix` | Site looks decent or average, but loses ready customers due to dead buttons, login walls, long 8+ field forms, third-party booking portals taking fees, hidden reviews, or blocked after-hours contact. |
| **No-Site Separate** | `lane_no_site_or_broken` | Business has no website or only links to a directory/social profile (Instagram, Facebook, Linktree, Practo, Justdial, etc.). Kept in its own lane so it doesn't crowd rebuild leads. |
| **Quarantined** | `lane_quarantine_blocked` | Site failed security/access checks (bot/Cloudflare challenge, WAF/403 block, SSL certificate error, parked/expired domain, blank capture, or timeout). Inspect manually before pitching. |
| *(Excluded from Queue)* | `lane_skip_modern_or_locked` | Multi-city corporate chains/franchises or already modern, agency-grade sites with working inquiry flows (can still be manually pitched via **Override & Generate** if desired). |

### Opportunity Score (`0–100`)
- Every lead is scored across **Commercial Viability** (reviews/rating, inferred baseline when Maps hides review count on a rated business, paid ads, and reachable channel) and **Weighted Business Pain** (visual gap, conversion leak, and missing industry trust signals—re-normalizing weights when trust checks don't apply to a free-form query).
- Combined via geometric mean (`sqrt(Viability × Pain)` with a strategic deal-value tier adjustment for `Prime Rebuild`), producing well-spread scores (`~25–90` for real opportunities, `0.0` only for completely uncontactable or skipped leads).

### Paid Ad Verification
- Only verified ad tags count (`gtag/js?id=AW-`, `googleadservices.com`, 1st-party `google.com/pagead/1p-*`, Meta Pixel `fbevents.js`/`facebook.com/tr`, Bing `bat.js`, TikTok `events.js`, or Google Maps `Sponsored` badges).
- Third-party iframe requests (like embedded YouTube videos firing `googleads.g.doubleclick.net/pagead`) are ignored at both capture time and read time so non-advertisers aren't falsely flagged as running Google Ads.

### Outreach Copy Rules (Plain English & Spam Safety)
- **Simple Everyday Language:** Written at an easy 7th-grade reading level focused strictly on **business outcomes** (stopping wasted ad spend, getting more calls/admissions/bookings)—no developer or agency jargon (`WordPress`, `CTA`, `after hours capture`, `friction point`, `DOM`, `LCP`, `SEO`, `UX/UI`).
- **No Greeting Fluff:** Starts directly with the real visitor problem instead of `"Hope this finds you well"`.
- **Anti-Spam First Message Rule:** Initial emails and DMs keep clickable links, bare domain URLs, and attachments **out** of the first message, offering to send the 60-second video or homepage mockup only after the prospect replies.

---

## 7. Workspaces & Sandboxes

| Workspace | Database Path |Purpose | Top-N Cutoff | Live Email Send |
| :--- | :--- | :--- | :--- | :--- |
| **`normal`** | `data/lead_pipeline.db` | Everyday production scraping & outreach | None (`null` — keeps all leads) | Allowed |
| **`test_30day`** | `data/test_30day.db` | 8-industry US + India structured daily test | Top 10 eligible per batch | Allowed |
| **`qa` / Sandboxes** | `data/sandboxes/` | Safe testing runs (`_temp_*.db` or saved name) | None (`null`) | **Blocked** (dry-run safe) |

- Configured industries in `config.json` (`test_30day` / `--industry`):
  - **US:** `us_home_services`, `us_med_spas`, `us_cosmetic_dentistry`, `us_boutique_law`
  - **India:** `in_luxury_interiors`, `in_b2b_manufacturing`, `in_aesthetic_clinics`, `in_boutique_resorts`

---

## 8. Command-Line Reference (Optional Power-User Commands)

### Using `run.bat` Shortcuts
```cmd
run.bat                                   # Interactive launcher menu [1]-[10]
run.bat setup --non-interactive           # Automated environment setup/repair
run.bat start --query "med spa" --location "Austin TX" --country US
run.bat dashboard                         # Open http://127.0.0.1:8000
run.bat 30day --us-city "Austin, TX" --in-city "Jaipur" --day 1
run.bat qa                                # Launch interactive Real-World QA sandbox runner
run.bat reaudit --workspace normal        # Bulk re-audit leads in normal workspace
run.bat config                            # Settings wizard (.env & config.json)
run.bat health                            # System & API/SMTP/DB health check
run.bat inspect                           # Print DB row, status & outreach log counts
run.bat test                              # Run full pytest verification suite
```

### Using Python Directly (`venv\Scripts\activate`)
```powershell
# Run Normal Extraction
python main.py --query "schools delhi" --country IN --grid auto --max-results 50
python main.py --industry us_med_spas --location "Austin, TX" --no-vision --dry-run

# Launch Dashboard explicitly
python dashboard.py --host 127.0.0.1 --port 8000 --open-browser

# Bulk Re-Audit existing uncontacted leads (with optional limit & --no-vision)
python -m core.auditor --reaudit-all --workspace normal --with-sites-only --no-vision --limit 50

# Re-audit a single lead by ID
python -m core.auditor --lead-id 125

# Run 30-Day Batch (optional --country US/IN/ALL, --resume-batch, --dry-run)
python -m core.test_30day_runner --country ALL --day 1

# Health check, DB inspection & NANPA refresh
python scripts/config_and_health.py --health
python scripts/inspect_db.py --db-path data/lead_pipeline.db
python scripts/seed_nanpa.py --force

# Run all automated tests
python -m pytest tests/ -v
```

---

## 9. Project Structure

```text
lead_extraction_pipeline/
├── main.py                         # CLI entrypoint for Normal Extraction -> Pipeline Orchestrator
├── dashboard.py                    # FastAPI + Jinja2 + HTMX web cockpit & REST endpoints
├── config.json                     # App thresholds, ad trackers, 8 industries, outreach & hardening rules
├── requirements.txt                # Python dependencies
├── .env.example                    # Template for local secrets (copy to .env — never commit .env)
├── .gitignore                      # Ignores .env, venv/, data/, logs, and *.db* artifacts
├── .gitattributes                  # Normalizes line endings (e.g., CRLF on .bat)
├── pytest.ini                      # Pytest configuration
├── run.bat                         # Unified Windows launcher & CLI dispatcher
├── README.md                       # Project guide & operator manual
│
├── core/                           # Pipeline backend modules
│   ├── __init__.py
│   ├── c1_scraper.py               # Google Maps scraper (geo-grid, Limited-View detection, phone/review parsing)
│   ├── auditor.py                  # Site auditor orchestrator & bulk/single re-audit runner
│   ├── auditor_gate0.py            # Gate 0 access/WAF/SSL/directory/chain detection & contact gates
│   ├── auditor_capture.py          # Mobile + full-page desktop screenshot capture & Pillow overlay guards
│   ├── auditor_probes.py           # DOM probes, ad-signal filtering, tech stack & closing-proof evaluators
│   ├── contact_enrichment.py       # Subpage crawler, email tier ranking & dnspython MX validation
│   ├── visual_auditor.py           # Gemini Vision screenshot audit & payload normalization
│   ├── v4_classifier.py            # 5-lane router, 0–100 geometric scoring, diagnoses & Top-N cutoff
│   ├── v4_outreach.py              # Grounded AI prompts, key/model rotation, fallback copy & spam/jargon guards
│   ├── v4_operations.py            # 0->2->5 follow-up scheduler & cohort analytics
│   ├── v4_preflight.py             # Rolling WAL backups & /api/v4/health diagnostics
│   ├── email_sender.py             # Multi-account SMTP sender, daily caps, dry-run & lock safety
│   ├── database.py                 # SQLite WAL connection, schema migrations & atomic lead/outreach queries
│   ├── pipeline_core.py            # Unified stage runner (scrape -> audit -> vision -> classify -> prep)
│   ├── qa_runner.py                # Real-World QA sandbox session runner
│   ├── test_30day_runner.py        # Daily US + India 8-industry batch runner
│   └── workspaces.py               # Named/sandbox workspace resolution, merge & password-locked erase
│
├── scripts/
│   ├── config_and_health.py        # Interactive .env/config wizard & diagnostic health checker
│   ├── inspect_db.py               # CLI database status & outreach log summary
│   └── seed_nanpa.py               # Offline FCC/NANPA phone prefix downloader & seeder
│
├── templates/                      # Jinja2 HTML views & HTMX partials
│   ├── base.html, queue.html, followups.html, contacted.html, leads_table.html, analytics.html, workspace_erase.html
│   └── partials/                   # Lead card, queue tiles, pitch tabs, email modal, sidebar lanes, etc.
│
├── static/                         # Custom theme CSS, dark/light theme switcher & vendored HTMX
├── tests/                          # Offline automated pytest suite covering all pipeline stages & UI
└── data/                           # Local SQLite DBs, backups/, sandboxes/, Chrome profiles & screenshots (git-ignored)
```

---

## 10. Troubleshooting & Common Questions

- **Why do some leads show `★ 4.4 (reviews hidden)`?**
  - Google Maps sometimes serves a **Limited View** to unsigned or ephemeral browser sessions that displays the star rating while omitting the review count from the page. Signing into a Google account inside the persistent scraper Chrome profile (`data/chrome_lead_profile` with `use_profile: true`) restores review counts; meanwhile, the scorer automatically infers a baseline from the star rating so strong leads aren't dropped.
- **Why did AI Pitch generation show a warning banner or fall back to template copy?**
  - Check `[6] Health Check` or `/api/v4/health` to confirm your `GEMINI_API_KEYS` in `.env` are valid. Requests abort cleanly after 30 seconds and display the exact API error (`403` invalid key, `404` unknown model, `429` quota/rate limit, or timeout) instead of hanging indefinitely.
- **Gmail rejects my login when clicking Send Email (`SMTPAuthenticationError`):**
  - Regular Google passwords are blocked by Gmail SMTP. Turn on 2-Step Verification and generate an **App Password** for `SMTP_PASS` in `.env`.
- **Dashboard health shows a `cloud_sync_path_warning`:**
  - Your project lives inside a synced folder like OneDrive. Move the repo (or `db_path` in `config.json`) to a plain local directory like `C:\Projects\lead_extraction_pipeline` to prevent SQLite WAL contention during heavy writes.
- **Dashboard opens in the wrong workspace after a QA sandbox run:**
  - Open **Settings** (`⚙`) in the sidebar and switch back to **Normal Extraction (`normal`)**.
- **Want to verify nothing is broken after modifying settings or code?**
  - Run `run.bat test` (or `venv\Scripts\pytest.exe -q`) — all offline tests should pass cleanly before live runs.
