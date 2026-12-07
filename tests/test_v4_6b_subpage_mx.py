import json
from pathlib import Path
from types import SimpleNamespace

import dns.exception
import dns.resolver

from core import contact_enrichment


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def test_subpage_link_selection_and_priority():
    cfg = _load_config()
    homepage_html = """
    <html><body>
      <nav>
        <a href="/">Home</a>
        <a href="#footer">Jump</a>
        <a href="mailto:info@smithlaw.com">Email</a>
        <a href="https://facebook.com/smithlaw/contact">Facebook</a>
        <a href="/brochure.pdf">Brochure</a>
        <a href="/blog/2026/how-to-contact-our-support-desk">Blog Contact</a>
        <a href="/about-us">About Us</a>
        <a href="/contact/">Contact</a>
        <a href="/attorneys">Our Attorneys</a>
        <a href="/our-team">Team</a>
      </nav>
    </body></html>
    """
    site = "https://www.smithlaw.com/"

    # prefer_team_first=False -> /contact comes ahead of /attorneys, capped at 2
    contact_first = contact_enrichment.select_enrichment_subpages(
        homepage_html,
        site,
        config=cfg,
        prefer_team_first=False,
    )
    assert len(contact_first) == 2
    assert contact_first[0] == "https://www.smithlaw.com/contact"
    assert all("facebook.com" not in u and ".pdf" not in u for u in contact_first)
    assert all(u != "https://www.smithlaw.com/" for u in contact_first)

    # prefer_team_first=True -> /attorneys & /our-team prioritized ahead of /contact
    team_first = contact_enrichment.select_enrichment_subpages(
        homepage_html,
        site,
        config=cfg,
        prefer_team_first=True,
    )
    assert len(team_first) == 2
    assert set(team_first) == {
        "https://www.smithlaw.com/attorneys",
        "https://www.smithlaw.com/our-team",
    }

    assert contact_enrichment.select_enrichment_subpages("", site, config=cfg) == []


def test_safe_subpage_fetching():
    site = "https://smithlaw.com"

    # Non-200 status
    assert (
        contact_enrichment.fetch_subpage_html(
            "https://smithlaw.com/contact",
            website_url=site,
            http_get=lambda u, **kw: SimpleNamespace(
                status_code=404,
                url=u,
                headers={"Content-Type": "text/html"},
                text="Not Found",
            ),
        )
        is None
    )

    # Non-HTML Content-Type (application/pdf)
    assert (
        contact_enrichment.fetch_subpage_html(
            "https://smithlaw.com/contact",
            website_url=site,
            http_get=lambda u, **kw: SimpleNamespace(
                status_code=200,
                url=u,
                headers={"Content-Type": "application/pdf"},
                text="%PDF-1.4",
            ),
        )
        is None
    )

    # Off-domain redirect rejected
    assert (
        contact_enrichment.fetch_subpage_html(
            "https://smithlaw.com/contact",
            website_url=site,
            http_get=lambda u, **kw: SimpleNamespace(
                status_code=200,
                url="https://linktr.ee/smithlaw",
                headers={"Content-Type": "text/html"},
                text="<html>off domain</html>",
            ),
        )
        is None
    )

    # Network timeout returns None cleanly
    def _raise_timeout(u, **kw):
        raise TimeoutError("timed out")

    assert (
        contact_enrichment.fetch_subpage_html(
            "https://smithlaw.com/contact",
            website_url=site,
            http_get=_raise_timeout,
        )
        is None
    )

    # Valid HTML response capped at 1,000,000 chars
    big_html = "<html>" + ("a" * 1_000_050)
    fetched = contact_enrichment.fetch_subpage_html(
        "https://smithlaw.com/contact",
        website_url=site,
        http_get=lambda u, **kw: SimpleNamespace(
            status_code=200,
            url="https://www.smithlaw.com/contact",
            headers={"content-type": "text/html; charset=utf-8"},
            text=big_html,
        ),
    )
    assert fetched is not None
    assert len(fetched) == 1_000_000


def test_cached_dns_mx_validator():
    cfg = _load_config()
    contact_enrichment.clear_mx_cache()

    calls = {"valid": 0, "null": 0, "nx": 0, "timeout": 0}

    def _valid_resolver(domain: str, timeout_sec: float):
        calls["valid"] += 1
        return ["aspmx.l.google.com."]

    assert contact_enrichment.check_domain_mx("smithlaw.com", cfg, resolver_fn=_valid_resolver) == "valid_mx"
    assert contact_enrichment.check_domain_mx("smithlaw.com", cfg, resolver_fn=_valid_resolver) == "valid_mx"
    assert calls["valid"] == 1

    def _null_mx_resolver(domain: str, timeout_sec: float):
        calls["null"] += 1
        return ["."]

    assert contact_enrichment.check_domain_mx("nullmx.example", cfg, resolver_fn=_null_mx_resolver) == "no_mx_dead"
    assert contact_enrichment.check_domain_mx("nullmx.example", cfg, resolver_fn=_null_mx_resolver) == "no_mx_dead"
    assert calls["null"] == 1

    def _nx_resolver(domain: str, timeout_sec: float):
        calls["nx"] += 1
        raise dns.resolver.NXDOMAIN()

    assert contact_enrichment.check_domain_mx("nonexistent.invalid", cfg, resolver_fn=_nx_resolver) == "no_mx_dead"
    assert contact_enrichment.check_domain_mx("nonexistent.invalid", cfg, resolver_fn=_nx_resolver) == "no_mx_dead"
    assert calls["nx"] == 1

    def _no_answer_resolver(domain: str, timeout_sec: float):
        raise dns.resolver.NoAnswer()

    local_cache = {}
    assert (
        contact_enrichment.check_domain_mx("noanswer.example", cfg, resolver_fn=_no_answer_resolver, cache=local_cache)
        == "no_mx_dead"
    )
    assert local_cache["noanswer.example"] == "no_mx_dead"

    # Transient timeout fails open without negatively caching
    def _timeout_resolver(domain: str, timeout_sec: float):
        calls["timeout"] += 1
        raise TimeoutError("DNS timeout")

    assert contact_enrichment.check_domain_mx("flaky.example", cfg, resolver_fn=_timeout_resolver) == "check_skipped"
    assert contact_enrichment.check_domain_mx("flaky.example", cfg, resolver_fn=_timeout_resolver) == "check_skipped"
    assert calls["timeout"] == 2
    assert "flaky.example" not in contact_enrichment._MX_CACHE


def test_end_to_end_enrich_lead_contacts_orchestration():
    cfg = _load_config()
    contact_enrichment.clear_mx_cache()

    # 1. US Generic Upgrade + Early Stop
    us_homepage = """
    <html><body>
      <p>Call <a href="tel:+15125550101">(512) 555-0101</a> or write <a href="mailto:info@smithlaw.com">info@smithlaw.com</a></p>
      <a href="/attorneys">Attorneys</a>
      <a href="/contact">Contact</a>
    </body></html>
    """
    fetched_us = []

    def _us_http_get(url, **kw):
        fetched_us.append(url)
        if url.endswith("/attorneys"):
            return SimpleNamespace(
                status_code=200,
                url=url,
                headers={"Content-Type": "text/html"},
                text='<p>Partner Sarah Smith: <a href="mailto:sarah.smith@smithlaw.com">Email Sarah</a></p>',
            )
        return SimpleNamespace(
            status_code=200,
            url=url,
            headers={"Content-Type": "text/html"},
            text="<p>Contact desk</p>",
        )

    res_us = contact_enrichment.enrich_lead_contacts(
        {"business_name": "Smith Law", "country_code": "US", "website_url": "https://smithlaw.com"},
        homepage_html=us_homepage,
        config=cfg,
        http_get=_us_http_get,
        mx_resolver=lambda dom, t: ["mail.smithlaw.com."],
        mx_cache={},
    )
    assert res_us["subpages_fetched"] == ["https://smithlaw.com/attorneys"]
    assert res_us["best_email"] == "sarah.smith@smithlaw.com"
    assert res_us["best_tier"] == 1
    assert res_us["best_mx_status"] == "valid_mx"
    assert res_us["upgraded_from_homepage"] is True

    # 2. India Landline-Only Homepage Recovery (email + WhatsApp)
    in_homepage = """
    <html><body>
      <p>Landline: <a href="tel:+911123456789">011-2345-6789</a></p>
      <a href="/contact">Contact Us</a>
    </body></html>
    """

    def _in_http_get(url, **kw):
        return SimpleNamespace(
            status_code=200,
            url=url,
            headers={"Content-Type": "text/html"},
            text=(
                '<p>Lead Derm: <a href="mailto:dr.mehta@luxderm.co.in">dr.mehta@luxderm.co.in</a></p>'
                '<a href="https://wa.me/919876543210?text=Hello">WhatsApp Clinic</a>'
            ),
        )

    res_in = contact_enrichment.enrich_lead_contacts(
        {
            "business_name": "LuxDerm",
            "country_code": "IN",
            "website_url": "https://luxderm.co.in",
            "clean_phone": "+911123456789",
        },
        homepage_html=in_homepage,
        config=cfg,
        http_get=_in_http_get,
        mx_resolver=lambda dom, t: ["mx.luxderm.co.in."],
        mx_cache={},
    )
    assert res_in["best_email"] == "dr.mehta@luxderm.co.in"
    assert res_in["best_tier"] == 1
    assert res_in["upgraded_from_homepage"] is True
    assert res_in["recovered_whatsapp"] == "+919876543210"
    assert "+919876543210" in res_in["direct_phones"]["whatsapp_numbers"]

    # 3. Dead MX Domain Demotion -> promotes surviving gmail backup
    dead_html = """
    <html><body>
      <a href="mailto:dr.dead@deadclinic.com">Dr Dead</a>
      <a href="mailto:luxclinic@gmail.com">Gmail</a>
    </body></html>
    """

    def _dead_then_live_mx(domain: str, timeout_sec: float):
        if domain == "deadclinic.com":
            raise dns.resolver.NXDOMAIN()
        return ["gmail-smtp-in.l.google.com."]

    res_dead = contact_enrichment.enrich_lead_contacts(
        {"business_name": "Dead Clinic", "country_code": "US", "website_url": "https://deadclinic.com", "clean_phone": "+15125550199"},
        homepage_html=dead_html,
        config=cfg,
        http_get=lambda *a, **kw: None,
        mx_resolver=_dead_then_live_mx,
        mx_cache={},
    )
    assert "dr.dead@deadclinic.com" in res_dead["dead_mx_emails"]
    assert res_dead["best_email"] == "luxclinic@gmail.com"
    assert res_dead["best_tier"] == 4
    assert res_dead["best_mx_status"] == "valid_mx"
    assert res_dead["upgraded_from_homepage"] is False

    # 4. No Subpage Waste When Homepage Already Has Tier 1 + Phone
    rich_homepage = """
    <html><body>
      <a href="mailto:dr.patel@clinic.com">Dr. Patel</a>
      <a href="tel:+15125550188">Call</a>
      <a href="/contact">Contact</a>
      <a href="/team">Team</a>
    </body></html>
    """
    sub_calls = []

    def _spy_get(url, **kw):
        sub_calls.append(url)
        return None

    res_rich = contact_enrichment.enrich_lead_contacts(
        {"business_name": "Clinic", "country_code": "US", "website_url": "https://clinic.com", "clean_phone": "+15125550188"},
        homepage_html=rich_homepage,
        config=cfg,
        http_get=_spy_get,
        mx_resolver=lambda dom, t: ["mx.clinic.com."],
        mx_cache={},
    )
    assert sub_calls == []
    assert res_rich["subpages_fetched"] == []
    assert res_rich["best_email"] == "dr.patel@clinic.com"
    assert res_rich["best_tier"] == 1
