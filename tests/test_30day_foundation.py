import json
import sqlite3
from pathlib import Path

import pytest

from core import classifier, database


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        return json.load(f)


def test_config_test_30day_structure():
    cfg = _load_config()
    t30 = cfg["test_30day"]

    assert t30["leads_per_industry"] == 50
    assert t30["top_n_per_industry"] == 10

    expected_prefixes = {
        "noreply",
        "no-reply",
        "donotreply",
        "do-not-reply",
        "mailer-daemon",
        "postmaster",
        "bounce",
        "notifications",
        "automated",
    }
    assert expected_prefixes.issubset(set(t30["non_bot_email_blocklist_prefixes"]))

    industries = cfg["industries"]
    assert len(industries) == 8

    us_keys = {k for k, v in industries.items() if v["country_code"] == "US"}
    in_keys = {k for k, v in industries.items() if v["country_code"] == "IN"}
    assert us_keys == {
        "us_home_services",
        "us_med_spas",
        "us_cosmetic_dentistry",
        "us_boutique_law",
    }
    assert in_keys == {
        "in_luxury_interiors",
        "in_b2b_manufacturing",
        "in_aesthetic_clinics",
        "in_boutique_resorts",
    }

    for entry in industries.values():
        assert entry["label"].strip()
        assert 2 <= len(entry["search_queries"]) <= 3
        assert all("{city}" in q for q in entry["search_queries"])
        assert len(entry["classifier_keywords"]) >= 3
        assert entry["niche_angle"].strip()
        assert isinstance(entry["scoring_weights"], dict)


def test_idempotent_migration_on_existing_v3_db(tmp_path: Path):
    db_path = tmp_path / "existing_v3.db"

    # Build a pre-test_30day v3 DB lacking the 5 new columns and test_30day_cities
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_uuid TEXT UNIQUE NOT NULL,
                run_type TEXT NOT NULL DEFAULT 'local_scrape',
                query TEXT,
                leads_harvested INTEGER DEFAULT 0,
                leads_audited INTEGER DEFAULT 0,
                leads_outreach_ready INTEGER DEFAULT 0,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP,
                status TEXT DEFAULT 'running',
                metadata_json TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER,
                place_id TEXT UNIQUE NOT NULL,
                business_name TEXT NOT NULL,
                niche TEXT,
                city TEXT,
                country TEXT DEFAULT 'US',
                clean_domain TEXT,
                clean_phone TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                priority_score REAL DEFAULT 0.0,
                deferred_until TIMESTAMP,
                budget_score INTEGER,
                redesign_score INTEGER,
                deal_tier TEXT,
                visual_grade TEXT,
                ai_pitches_json TEXT,
                maps_sponsored INTEGER DEFAULT 0,
                review_highlights_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute(
            "INSERT INTO leads (place_id, business_name, niche, city, status) VALUES (?, ?, ?, ?, ?)",
            ("v3_place_1", "Legacy V3 Roofer", "Roofing contractor", "Dallas", "outreach_ready"),
        )
    conn.close()

    # Run init_db twice to verify idempotent additive migration
    database.init_db(str(db_path))
    database.init_db(str(db_path))

    conn = database.get_connection(str(db_path))
    try:
        lead_cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads);").fetchall()}
        expected_new_cols = {
            "industry_key",
            "country_code",
            "test_30day_batch_id",
            "is_top10_selected",
            "visual_breakdown_json",
        }
        assert expected_new_cols.issubset(lead_cols)

        # Existing row survived with default value for is_top10_selected
        row = conn.execute("SELECT * FROM leads WHERE place_id = 'v3_place_1'").fetchone()
        assert row is not None
        assert row["business_name"] == "Legacy V3 Roofer"
        assert row["is_top10_selected"] == 0

        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        assert "test_30day_cities" in tables
    finally:
        conn.close()


def test_30day_city_helpers_and_unique_constraint(tmp_path: Path):
    db_path = tmp_path / "cities.db"
    database.init_db(str(db_path))

    assert database.normalize_city_key("  Austin,  TX ") == "austin tx"
    assert database.normalize_city_key("St. Louis, MO") == "st louis mo"
    assert database.normalize_city_key("") == ""

    conn = database.get_connection(str(db_path))
    try:
        assert database.has_used_30day_city(conn, "US", "Austin, TX") is False

        database.record_30day_city(conn, "US", "Austin, TX", "batch-001")
        assert database.has_used_30day_city(conn, "US", "austin tx") is True
        assert database.has_used_30day_city(conn, "us", "Austin,  TX") is True

        # Different country with same city name is permitted
        assert database.has_used_30day_city(conn, "IN", "Austin") is False
        database.record_30day_city(conn, "IN", "Austin", "batch-001")
        assert database.has_used_30day_city(conn, "IN", "austin") is True

        # Duplicate normalized city within the same country is rejected by UNIQUE constraint
        with pytest.raises(sqlite3.IntegrityError):
            database.record_30day_city(conn, "US", "austin tx", "batch-002")
    finally:
        conn.close()


@pytest.mark.parametrize(
    "raw_niche,business_name,country_code,expected_key",
    [
        ("Roofing contractor", "Lone Star Roofs", "US", "us_home_services"),
        ("HVAC contractor", "Cool Breeze Heating & Cooling", "US", "us_home_services"),
        ("Medical spa", "Glow Med Spa", "US", "us_med_spas"),
        ("Cosmetic dentist", "Pearl Smile Dental Implants", "US", "us_cosmetic_dentistry"),
        ("Personal injury attorney", "Carter & Finch Law Firm", "US", "us_boutique_law"),
        ("Interior designer", "Studio Aarav Luxury Interiors", "IN", "in_luxury_interiors"),
        ("Industrial equipment manufacturer", "Bharat CNC Fabrication Pvt Ltd", "IN", "in_b2b_manufacturing"),
        ("Dermatologist", "Aura Skin & Hair Transplant Clinic", "IN", "in_aesthetic_clinics"),
        ("Resort hotel", "Saffron Heritage Boutique Resort", "IN", "in_boutique_resorts"),
        ("Pizza restaurant", "Tony's Pizzeria", "US", "other"),
        ("Lawn care service", "Green Grass Lawn Maintenance", "US", "other"),
        ("Coffee shop", "Third Wave Roasters", "IN", "other"),
        ("Roofing contractor", "Apex Roofs", "CA", "other"),
    ],
)
def test_classify_target_industry(raw_niche, business_name, country_code, expected_key):
    cfg = _load_config()
    assert (
        classifier.classify_target_industry(raw_niche, business_name, country_code, cfg)
        == expected_key
    )


@pytest.mark.parametrize(
    "email,expected",
    [
        ("owner@lonestarroofs.com", True),
        ("Dr.Sharma@auraclinic.in", True),
        ("info@studioaarav.in", True),
        ("noreply@company.com", False),
        ("NO-REPLY@company.com", False),
        ("donotreply@clinic.com", False),
        ("do-not-reply@clinic.com", False),
        ("mailer-daemon@mx.example.com", False),
        ("postmaster@resort.in", False),
        ("bounce+123@mailer.com", False),
        ("notifications@bookingapp.com", False),
        ("automated@alerts.io", False),
        ("not-an-email", False),
        ("logo@2x.png", False),
        ("", False),
        (None, False),
    ],
)
def test_is_valid_non_bot_email(email, expected):
    cfg = _load_config()
    assert classifier.is_valid_non_bot_email(email, cfg) is expected
