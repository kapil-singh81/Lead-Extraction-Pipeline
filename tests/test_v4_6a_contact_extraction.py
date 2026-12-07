import json
from pathlib import Path

from core import contact_enrichment, database


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _encode_cfemail(email: str, key: int = 0x5A) -> str:
    data = bytes([key]) + bytes(b ^ key for b in email.encode("utf-8"))
    return "".join(f"{b:02x}" for b in data)


def test_db_migration_and_isolated_persistence(tmp_path):
    db_path = str(tmp_path / "test_v4_6a.db")
    database.init_db(db_path)
    # Idempotent re-run
    database.init_db(db_path)

    conn = database.get_connection(db_path)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        assert "contact_enrichment_json" in cols
    finally:
        conn.close()

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_v4_6a_db_001",
            "business_name": "Apex Clinic",
            "city": "Austin",
            "country": "US",
            "status": "outreach_ready",
            "audit_json": json.dumps({"score": 7.5}),
        },
        db_path=db_path,
    )

    # update_lead_audit persists contact_enrichment_json when provided
    enrichment_initial = {"best_email": "info@apexclinic.com", "best_tier": 3}
    database.update_lead_audit(
        lead_id,
        status="outreach_ready",
        status_reason="audited",
        priority_score=7.5,
        audit_data={
            "score": 7.5,
            "contact_enrichment_json": enrichment_initial,
        },
        db_path=db_path,
    )
    row = database.get_lead_by_id(lead_id, db_path=db_path)
    assert json.loads(row["contact_enrichment_json"])["best_email"] == "info@apexclinic.com"

    # Calling update_lead_audit WITHOUT contact_enrichment_json leaves existing value untouched
    database.update_lead_audit(
        lead_id,
        status="outreach_ready",
        status_reason="re-checked",
        priority_score=7.8,
        audit_data={"score": 7.8},
        db_path=db_path,
    )
    row2 = database.get_lead_by_id(lead_id, db_path=db_path)
    assert json.loads(row2["contact_enrichment_json"])["best_email"] == "info@apexclinic.com"

    # update_lead_contact_enrichment updates enrichment JSON, email & clean_phone without mutating status or audit_json
    assert database.update_lead_contact_enrichment(None, {"best_email": "x@y.com"}, db_path=db_path) is False
    upgraded_payload = {"best_email": "dr.patel@apexclinic.com", "best_tier": 1, "source_page": "/team"}
    ok = database.update_lead_contact_enrichment(
        lead_id,
        upgraded_payload,
        email="dr.patel@apexclinic.com",
        clean_phone="+15125550199",
        db_path=db_path,
    )
    assert ok is True
    row3 = database.get_lead_by_id(lead_id, db_path=db_path)
    assert json.loads(row3["contact_enrichment_json"])["best_tier"] == 1
    assert row3["dm_email"] == "dr.patel@apexclinic.com"
    assert row3["clean_phone"] == "+15125550199"
    assert row3["status"] == "outreach_ready"
    assert json.loads(row3["audit_json"])["score"] == 7.8


def test_deep_single_page_extraction_and_agency_filter():
    cfg = _load_config()
    assert "v4_contact_enrichment" in cfg
    assert contact_enrichment.extract_registrable_domain("https://mail.clinic.co.in:8443/team") == "clinic.co.in"
    assert contact_enrichment.extract_registrable_domain("www.SmileStudio.co.uk/about") == "smilestudio.co.uk"
    assert contact_enrichment.extract_registrable_domain("https://sub.apexclinic.com/contact") == "apexclinic.com"

    cf_hex_1 = _encode_cfemail("dr.mehta@apexclinic.co.in", key=0x4B)
    cf_hex_2 = _encode_cfemail("appointments@apexclinic.co.in", key=0x7F)
    assert contact_enrichment.decode_cloudflare_cfemail(cf_hex_1) == "dr.mehta@apexclinic.co.in"
    assert contact_enrichment.decode_cloudflare_cfemail(cf_hex_2) == "appointments@apexclinic.co.in"
    assert contact_enrichment.decode_cloudflare_cfemail("zz") is None
    assert contact_enrichment.decode_cloudflare_cfemail("5a") is None

    assert contact_enrichment.is_valid_email_syntax("hero@2x.png") is False
    assert contact_enrichment.is_valid_email_syntax("bad..dot@apex.com") is False
    assert contact_enrichment.is_valid_email_syntax("dr.patel@apexclinic.co.in") is True

    sample_html = f"""
    <html>
      <head>
        <script type="application/ld+json">
          {{
            "@context": "https://schema.org",
            "@type": "MedicalClinic",
            "contactPoint": {{
              "@type": "ContactPoint",
              "email": "care@apexclinic.co.in"
            }}
          }}
        </script>
      </head>
      <body>
        <a href="mailto:dr.patel%40apexclinic.co.in?subject=Consult">Book with Dr. Patel</a>
        <a href="mailto:?subject=Share+this+page">Share</a>
        <a href="/cdn-cgi/l/email-protection#{cf_hex_2}">Appointments</a>
        <span class="__cf_email__" data-cfemail="{cf_hex_1}">[email protected]</span>
        <p>Write to founder.nair [at] apexclinic [dot] co [dot] in directly.</p>
        <img src="/assets/hero@2x.png" alt="Hero" />
        <p>System bots: noreply@apexclinic.co.in and alerts@sentry.io</p>
        <footer>
          <p>Website designed by CraftStudio — hello@craftstudio.io | Partner: team@knownagency.in</p>
        </footer>
      </body>
    </html>
    """

    res = contact_enrichment.extract_emails_from_html(
        sample_html,
        source_page="homepage",
        website_url="https://www.apexclinic.co.in",
        agency_domains={"knownagency.in"},
        config=cfg,
    )
    by_email = {c["email"]: c for c in res["candidates"]}
    assert "care@apexclinic.co.in" in by_email
    assert by_email["care@apexclinic.co.in"]["source_method"] == "json_ld"
    assert "dr.patel@apexclinic.co.in" in by_email
    assert by_email["dr.patel@apexclinic.co.in"]["source_method"] == "mailto"
    assert "dr.mehta@apexclinic.co.in" in by_email
    assert by_email["dr.mehta@apexclinic.co.in"]["source_method"] == "cloudflare_cfemail"
    assert "appointments@apexclinic.co.in" in by_email
    assert by_email["appointments@apexclinic.co.in"]["source_method"] == "cloudflare_cfemail"
    assert "founder.nair@apexclinic.co.in" in by_email
    assert by_email["founder.nair@apexclinic.co.in"]["source_method"] == "obfuscated_text"

    # Filtered out noise & agency emails
    for blocked in ("hero@2x.png", "noreply@apexclinic.co.in", "alerts@sentry.io", "hello@craftstudio.io", "team@knownagency.in"):
        assert blocked not in by_email

    rejected_reasons = {r["email"]: r["reason"] for r in res["rejected"]}
    assert rejected_reasons["hello@craftstudio.io"] == "agency_credit_context"
    assert rejected_reasons["team@knownagency.in"] == "agency_domain"
    assert rejected_reasons["alerts@sentry.io"] == "excluded_domain"
    assert rejected_reasons["noreply@apexclinic.co.in"] == "excluded_local_part"
    assert contact_enrichment.extract_emails_from_html("") == {"candidates": [], "rejected": []}


def test_4_tier_ranking_and_upgrade_trigger_us_and_india():
    cfg = _load_config()
    site = "https://luxclinic.co.in"

    tier_examples = [
        {"email": "luxclinicdelhi@gmail.com", "source_method": "html_text"},
        {"email": "info@luxclinic.co.in", "source_method": "mailto"},
        {"email": "appointments@luxclinic.co.in", "source_method": "mailto"},
        {"email": "dr.sharma@luxclinic.co.in", "source_method": "json_ld"},
    ]
    ranked = contact_enrichment.rank_email_candidates(tier_examples, website_url=site, config=cfg)
    ordered_emails = [c["email"] for c in ranked["candidates"]]
    assert ordered_emails == [
        "dr.sharma@luxclinic.co.in",
        "appointments@luxclinic.co.in",
        "info@luxclinic.co.in",
        "luxclinicdelhi@gmail.com",
    ]
    assert ranked["best_email"] == "dr.sharma@luxclinic.co.in"
    assert ranked["best_tier"] == 1
    assert ranked["best_tier_label"] == "named_business"
    assert ranked["needs_subpage_upgrade"] is False

    # Tier 2 (US clinic) -> needs_subpage_upgrade is False
    us_tier2 = contact_enrichment.rank_email_candidates(
        [{"email": "founder@apexdental.com", "source_method": "mailto"}],
        website_url="https://apexdental.com",
        config=cfg,
    )
    assert us_tier2["best_tier"] == 2
    assert us_tier2["needs_subpage_upgrade"] is False

    # Tier 3 only -> needs_subpage_upgrade is True
    only_t3 = contact_enrichment.rank_email_candidates(
        [{"email": "info@luxclinic.co.in", "source_method": "mailto"}],
        website_url=site,
        config=cfg,
    )
    assert only_t3["best_tier"] == 3
    assert only_t3["needs_subpage_upgrade"] is True

    # Tier 4 only -> needs_subpage_upgrade is True
    only_t4 = contact_enrichment.rank_email_candidates(
        [{"email": "luxclinicdelhi@gmail.com", "source_method": "html_text"}],
        website_url=site,
        config=cfg,
    )
    assert only_t4["best_tier"] == 4
    assert only_t4["needs_subpage_upgrade"] is True

    # Zero candidates -> needs_subpage_upgrade is True
    empty_res = contact_enrichment.rank_email_candidates([], website_url=site, config=cfg)
    assert empty_res["best_email"] is None
    assert empty_res["needs_subpage_upgrade"] is True

    # Drops Tier 1 no_mx_dead and promotes next valid candidate
    with_dead_mx = contact_enrichment.rank_email_candidates(
        [
            {"email": "dr.sharma@luxclinic.co.in", "source_method": "json_ld", "mx_status": "no_mx_dead"},
            {"email": "appointments@luxclinic.co.in", "source_method": "mailto", "mx_status": "valid_mx"},
        ],
        website_url=site,
        config=cfg,
    )
    assert with_dead_mx["best_email"] == "appointments@luxclinic.co.in"
    assert with_dead_mx["best_tier"] == 2
    assert with_dead_mx["rejected_count"] == 1


def test_direct_phone_and_whatsapp_extraction():
    html = """
    <html><body>
      <a href="https://wa.me/919876543210?text=Hi">WhatsApp Us</a>
      <a href="https://wa.me/?text=Hello">Invalid Share</a>
      <a href="tel:+1-512-555-0199">Call US Office</a>
      <p>Direct consultant cell: +91 98111-22334</p>
    </body></html>
    """
    res = contact_enrichment.extract_direct_phones_from_html(html, country_code="IN", source_page="/contact")
    assert res["source_page"] == "/contact"
    assert "+919876543210" in res["whatsapp_numbers"]
    assert len(res["whatsapp_numbers"]) == 1
    assert "+15125550199" in res["tel_numbers"]
    assert "+919811122334" in res["in_mobile_numbers"]
