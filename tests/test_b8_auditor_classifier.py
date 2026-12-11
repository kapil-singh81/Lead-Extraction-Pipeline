from core import auditor_gate0, auditor_probes


def test_p1_m13_parse_json_ld_mailto_normalization():
    """Verify parse_json_ld strips mailto:, query strings, unquotes, and lowercases."""
    html = """
    <html>
    <head>
        <script type="application/ld+json">
        {
            "@context": "https://schema.org",
            "@type": "LocalBusiness",
            "name": "Apex Roofing",
            "email": "mailto:Owner%20Bob@ApexRoofingTX.com?subject=Inquiry",
            "contactPoint": [
                {
                    "@type": "ContactPoint",
                    "email": "mailto:support@apexroofingtx.com?body=hello"
                }
            ]
        }
        </script>
    </head>
    <body><h1>Test</h1></body>
    </html>
    """
    data = auditor_probes.parse_json_ld(html)
    assert "owner bob@apexroofingtx.com" in data["emails"]
    assert "support@apexroofingtx.com" in data["emails"]
    # Check that mailto: and query strings were stripped
    for email in data["emails"]:
        assert not email.startswith("mailto:")
        assert "?" not in email
        assert email == email.lower()


def test_p1_m13_json_ld_noise_filtering():
    """Verify JSON-LD noise emails are filtered out during merge in auditor."""
    generic_prefixes = ["info@", "contact@"]
    noise_tokens = ["sentry", "wixpress", "example.com"]
    
    raw_jsonld = ["mailto:clean.owner@roofing.com", "bad@wixpress.com", "test@example.com"]
    j_dm, j_gen = auditor_gate0.extract_emails(" ".join(raw_jsonld), generic_prefixes, noise_tokens=noise_tokens)
    
    dm_emails = ["scraped@roofing.com"]
    merged_dm = list(dict.fromkeys(j_dm + dm_emails))
    
    assert "clean.owner@roofing.com" in merged_dm
    assert "scraped@roofing.com" in merged_dm
    assert "bad@wixpress.com" not in merged_dm
    assert "test@example.com" not in merged_dm


def test_p1_m13_social_links_facebook_and_youtube():
    """Verify Facebook /p/ is allowed and YouTube routes are properly categorized."""
    links = [
        # Facebook
        "https://www.facebook.com/p/Apex-Roofing-Solutions-100063548291/",
        "https://www.facebook.com/share/somepost123",
        "https://www.facebook.com/sharer/sharer.php?u=https://example.com",
        
        # YouTube - channels & vanities
        "https://www.youtube.com/apexroofingtx",
        "https://www.youtube.com/@apexroofingtx",
        "https://www.youtube.com/c/ApexRoofingTX",
        "https://www.youtube.com/channel/UC1234567890abcdef",
        
        # YouTube - non-channel routes (should be rejected)
        "https://youtu.be/dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/abcdef12345",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://www.youtube.com/playlist?list=PL123456",
        "https://www.youtube.com/feed/explore",
        
        # Instagram post (should still be excluded)
        "https://www.instagram.com/p/C3m2Xyz123/"
    ]
    
    socials = auditor_probes.extract_social_links(links, business_name="Apex Roofing", clean_domain="apexroofingtx.com")
    
    # Facebook should accept /p/ business page, not /share/
    assert socials["facebook_url"] == "https://www.facebook.com/p/Apex-Roofing-Solutions-100063548291"
    
    # Instagram post should still be ignored
    assert socials["instagram_url"] is None
    
    # YouTube should pick a valid channel/vanity and never a watch link or youtu.be
    assert socials["youtube_url"] in [
        "https://www.youtube.com/apexroofingtx",
        "https://www.youtube.com/@apexroofingtx",
        "https://www.youtube.com/c/ApexRoofingTX",
        "https://www.youtube.com/channel/UC1234567890abcdef"
    ]
