"""
test_brutal_pipeline.py - Exhaustive stress, regression, and integration test suite
for the redesigned SQLite WAL + Local FastAPI/HTMX Micro-CRM Lead Pipeline (V2).
"""

from core import auditor_gate0, auditor_probes
import gc
import json
import logging
import os
import sys
import sqlite3

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

from core import database, auditor, c1_scraper

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
BRUTAL_DB = "brutal_test_sandbox.db"


def clean_db():
    gc.collect()
    for f in [BRUTAL_DB, f"{BRUTAL_DB}-shm", f"{BRUTAL_DB}-wal"]:
        if os.path.exists(f):
            try:
                os.remove(f)
            except Exception:
                pass


def test_database_brutal():
    logging.info("--> Test 1: Brutal Database Schema, WAL Mode & Foreign Keys...")
    clean_db()
    database.init_db(BRUTAL_DB)

    conn = database.get_connection(BRUTAL_DB)
    try:
        cursor = conn.cursor()

        # 1. Check WAL mode and foreign keys
        journal = cursor.execute("PRAGMA journal_mode;").fetchone()[0]
        assert journal.lower() == "wal", f"Expected WAL journal mode, got {journal}"
        fk = cursor.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert fk == 1, "Foreign keys PRAGMA not enabled"

        # 2. Check 3 core tables exist
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = {row["name"] for row in cursor.fetchall()}
        expected_tables = {"runs", "leads", "outreach_log", "phone_prefixes"}
        assert expected_tables.issubset(tables), f"Missing tables: {expected_tables - tables}"

        # 3. Verify leads schema columns
        cursor.execute("PRAGMA table_info(leads);")
        cols = {row["name"] for row in cursor.fetchall()}
        required_cols = {
            "id", "run_id", "place_id", "business_name", "niche", "city", "country",
            "website_url", "clean_domain", "phone", "clean_phone", "line_type",
            "facebook_url", "instagram_url", "whatsapp_url", "form_url", "dm_name", "dm_title", "dm_email",
            "dm_linkedin", "generic_email", "rating", "review_count",
            "review_snippet", "maps_url", "lead_origin", "search_query",
            "status", "status_reason", "priority_score", "audit_json",
            "manual_notes", "deferred_until", "created_at", "updated_at"
        }
        assert required_cols.issubset(cols), f"Missing columns in leads: {required_cols - cols}"
    finally:
        conn.close()

    # 4. Insert lead and test unique place_id constraint
    run_id = database.create_run("test_run", query="commercial roofer Dallas TX", db_path=BRUTAL_DB)
    lead_id = database.insert_lead({
        "run_id": run_id,
        "place_id": "0x864e9999:0x1111",
        "business_name": "Apex Commercial Roofing, LLC",
        "niche": "Roofing",
        "city": "Dallas",
        "clean_domain": "apexroofing.com",
        "clean_phone": "+12145550199",
        "status": "new"
    }, db_path=BRUTAL_DB)
    assert lead_id > 0

    # Test unique place_id violation raises IntegrityError
    try:
        database.insert_lead({
            "run_id": run_id,
            "place_id": "0x864e9999:0x1111",
            "business_name": "Apex Duplicate",
            "city": "Dallas",
            "status": "new"
        }, db_path=BRUTAL_DB)
        assert False, "Expected sqlite3.IntegrityError on duplicate place_id"
    except sqlite3.IntegrityError:
        pass

    # 5. Test deduplication across place_id, domain, phone, and fuzzy name
    assert database.lead_exists(place_id="0x864e9999:0x1111", db_path=BRUTAL_DB)
    assert database.lead_exists(clean_domain="apexroofing.com", db_path=BRUTAL_DB)
    assert database.lead_exists(clean_phone="+12145550199", db_path=BRUTAL_DB)
    assert database.lead_exists(clean_phone="214-555-0199", db_path=BRUTAL_DB)
    assert database.lead_exists(business_name="Apex Commercial Roofing Inc", city="Dallas", db_path=BRUTAL_DB)
    assert not database.lead_exists(business_name="Zenith Plumbing", city="Dallas", db_path=BRUTAL_DB)

    # Excluded domain deduplication protection (never deduplicate on facebook.com)
    assert not database.lead_exists(clean_domain="facebook.com", db_path=BRUTAL_DB)

    # 6. Test Cascading Deletes in outreach_log
    database.log_outreach(lead_id, channel="phone", notes="Initial call", db_path=BRUTAL_DB)
    history = database.get_lead_outreach_history(lead_id, db_path=BRUTAL_DB)
    assert len(history) == 1

    with database.get_connection(BRUTAL_DB) as conn:
        conn.cursor().execute("DELETE FROM leads WHERE id = ?", (lead_id,))
        conn.commit()

    with database.get_connection(BRUTAL_DB) as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM outreach_log WHERE lead_id = ?", (lead_id,))
        assert c.fetchone()[0] == 0, "Outreach log entry was not cascade-deleted"

    clean_db()
    logging.info("✓ Test 1: Brutal Database Suite PASSED!")


def test_scraper_and_auditor_brutal():
    logging.info("--> Test 3: Brutal Scraper Extraction & Auditor Helpers...")
    with open("config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)

    # 1. Deterministic place_id guarantee
    pid_hex = c1_scraper.get_or_derive_place_id("https://maps.google.com/?cid=123!1s0x864e:0x1111", "Apex", "Dallas", "+12145550199")
    assert pid_hex == "0x864e:0x1111"

    pid_gen1 = c1_scraper.get_or_derive_place_id(None, "Summit Roofing", "Dallas", "+12145550199")
    pid_gen2 = c1_scraper.get_or_derive_place_id(None, "Summit Roofing", "Dallas", "+12145550199")
    assert pid_gen1.startswith("gen:")
    assert pid_gen1 == pid_gen2  # Deterministic hash equality

    # 2. Clean website URL with redirect stripping and excluded_domains filter
    ex_domains = cfg["app"]["excluded_domains"]
    res1 = c1_scraper.classify_social_or_website_url("https://www.google.com/url?q=https://acmeroofing.com/services&sa=D", excluded_domains=ex_domains)
    assert res1["website_url"] == "https://acmeroofing.com/services"
    assert res1["clean_domain"] == "acmeroofing.com"

    res_fb = c1_scraper.classify_social_or_website_url("https://www.facebook.com/pages/acmeroofing", excluded_domains=ex_domains)
    assert res_fb["website_url"] is None and res_fb["clean_domain"] is None  # Excluded domain cleanly preserved as social only

    # 3. Auditor CMS detection
    assert auditor_probes.detect_cms('<div class="elementor-widget"></div>') == "WordPress (Elementor)"
    assert auditor_probes.detect_cms('<script src="https://static.wixstatic.com/test.js"></script>') == "Wix"

    # 4. Auditor Email Extraction & Noise Filtering
    dm_emails, gen_emails = auditor_gate0.extract_emails(
        "Contact info@roofing.com or owner mark@roofing.com or dummy@example.com or 463991d7bca24f02a0baf16f9e6eda73@sentry.wixpress",
        cfg["auditor"]["generic_email_prefixes"]
    )
    assert "mark@roofing.com" in dm_emails
    assert "info@roofing.com" in gen_emails
    assert "dummy@example.com" not in dm_emails and "dummy@example.com" not in gen_emails
    assert not any("sentry" in e for e in dm_emails + gen_emails)

    # 5. Auditor Multi-Channel Social Media Extraction
    test_links = [
        "https://www.facebook.com/sharer/sharer.php?u=https://acme.com",
        "https://www.facebook.com/acmecommercialroofing/",
        "https://www.instagram.com/acme_roofs/?hl=en",
        "https://www.instagram.com/p/C3m2Xyz123/",
        "https://www.linkedin.com/company/acme-roofing-tx",
        "https://x.com/acmeroofs",
        "https://twitter.com/intent/tweet?text=hello",
        "https://www.youtube.com/@acmeroofingchannel"
    ]
    socials = auditor_probes.extract_social_links(test_links)
    assert socials["facebook_url"] == "https://www.facebook.com/acmecommercialroofing"
    assert socials["instagram_url"] == "https://www.instagram.com/acme_roofs"
    assert socials["linkedin_url"] == "https://www.linkedin.com/company/acme-roofing-tx"
    assert socials["twitter_url"] == "https://x.com/acmeroofs"
    assert socials["youtube_url"] == "https://www.youtube.com/@acmeroofingchannel"

    # 6. Auditor Subpage Categorization
    homepage_links = [
        {"href": "https://acmeroofing.com/contact-us", "text": "Contact Us"},
        {"href": "https://acmeroofing.com/our-projects", "text": "Commercial Projects Gallery"},
        {"href": "https://acmeroofing.com/about-our-team", "text": "About Company"},
        {"href": "https://acmeroofing.com/reviews", "text": "Customer Reviews"},
        {"href": "https://google.com/maps", "text": "External Map"}
    ]
    subpages = auditor_probes.discover_key_subpages("https://acmeroofing.com", homepage_links)
    assert subpages.get("contact") == "https://acmeroofing.com/contact-us"
    assert subpages.get("gallery") == "https://acmeroofing.com/our-projects"
    assert subpages.get("about") == "https://acmeroofing.com/about-our-team"
    assert subpages.get("reviews") == "https://acmeroofing.com/reviews"

    # 7. Auditor Phone Line Classification
    assert auditor_gate0.classify_phone_line("+18005550199") == "Toll-Free"
    assert auditor_gate0.classify_phone_line("+12145550199") == "Local (US)"

    logging.info("✓ Test 3: Brutal Scraper & Auditor Suite PASSED!")


def test_whatsapp_extraction_brutal():
    logging.info("--> Test 5: WhatsApp Intelligence Extraction...")
    # 1. Test extraction: direct link
    links_direct = ["https://wa.me/12145550188?text=Hello", "https://roofing.com/about"]
    wa_url, is_active, src = auditor_probes.extract_whatsapp_info(links_direct, "<html></html>", None, "Unknown")
    assert is_active and src == "website_link" and "12145550188" in wa_url

    # 2. Test extraction: widget DOM signature
    html_widget = "<div id='joinchat' class='joinchat-button'>Chat with us</div>"
    wa_url, is_active, src = auditor_probes.extract_whatsapp_info([], html_widget, "+1 (214) 555-0199", "Landline")
    assert is_active and src == "website_widget" and "12145550199" in wa_url

    # 3. Test extraction: mobile line fallback
    wa_url, is_active, src = auditor_probes.extract_whatsapp_info([], "<html><body>Normal Site</body></html>", "+1 (214) 555-0199", "Mobile")
    assert not is_active and src == "mobile_registry" and "12145550199" in wa_url

    # 4. Test extraction: landline with no widget -> None
    wa_url, is_active, src = auditor_probes.extract_whatsapp_info([], "<html><body>Normal Site</body></html>", "+1 (214) 555-0199", "Local (US)")
    assert not is_active and src == "none" and wa_url is None


def run_all():
    print("=" * 65)
    print(" EXECUTING MASTER BRUTAL PIPELINE VERIFICATION SUITE")
    print("=" * 65)
    try:
        test_database_brutal()
        test_scraper_and_auditor_brutal()
        test_whatsapp_extraction_brutal()
        print("=" * 65)
        print(" ALL BRUTAL PIPELINE TEST SUITES PASSED (100% GREEN)!")
        print(" SQLite WAL + Micro-CRM Storage Architecture is Rock Solid.")
        print("=" * 65)
    finally:
        clean_db()


if __name__ == "__main__":
    run_all()
