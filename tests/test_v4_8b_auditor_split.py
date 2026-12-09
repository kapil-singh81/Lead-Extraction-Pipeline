import ast
import asyncio
import importlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import auditor, auditor_capture, auditor_gate0, auditor_probes, database


def test_submodules_have_zero_circular_imports_to_core_auditor():
    submodules = {
        "core.auditor_gate0": PROJECT_ROOT / "core" / "auditor_gate0.py",
        "core.auditor_capture": PROJECT_ROOT / "core" / "auditor_capture.py",
        "core.auditor_probes": PROJECT_ROOT / "core" / "auditor_probes.py",
    }
    for mod_name, file_path in submodules.items():
        mod = importlib.import_module(mod_name)
        assert mod is not None
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "core.auditor", f"{mod_name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod_ref = node.module or ""
                assert mod_ref != "core.auditor" and not mod_ref.endswith(".auditor"), (
                    f"{mod_name} imports from {mod_ref}"
                )
                if node.level and node.module is None:
                    for alias in node.names:
                        assert alias.name != "auditor", f"{mod_name} relatively imports auditor"


def test_facade_reexports_exact_identity_with_submodules():
    gate0_exports = (
        "DEFAULT_V4_AUDITOR",
        "DEFAULT_CHAIN_DETECTION",
        "is_contact_eligible",
        "classify_url_pre_fetch",
        "classify_access_outcome",
        "detect_chain_signals",
        "is_valid_indian_mobile_or_whatsapp",
        "extract_emails",
        "classify_phone_line",
        "_save_quarantined_audit",
    )
    capture_exports = (
        "resolve_screenshot_paths",
        "capture_mobile_screenshot",
        "_get_v4_capture_cfg",
        "_is_blank_image_bytes",
        "_crop_image_bytes_to_max_height",
        "_dismiss_common_overlays",
        "_capture_desktop_capped_screenshot",
        "_build_chromium_launch_kwargs",
        "_build_mobile_context_kwargs",
        "capture_desktop_screenshot",
        "is_eligible_for_visual_breakdown",
    )
    probes_exports = (
        "V4_SITE_METRICS_JS",
        "V4_SUBPAGE_METRICS_JS",
        "build_site_metrics_cfg",
        "match_ad_tracker",
        "format_ad_signals_json",
        "detect_tech_stack_and_agency",
        "evaluate_visual_hygiene",
        "cross_check_maps_vs_site",
        "evaluate_industry_closing_proof",
        "probe_primary_conversion_flow",
        "synthesize_business_faults",
    )

    for name in gate0_exports:
        assert getattr(auditor, name) is getattr(auditor_gate0, name)
    for name in capture_exports:
        assert getattr(auditor, name) is getattr(auditor_capture, name)
    for name in probes_exports:
        assert getattr(auditor, name) is getattr(auditor_probes, name)


def test_monkeypatch_on_auditor_intercepts_orchestrated_calls(tmp_path, monkeypatch):
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)

    db_path = str(tmp_path / "split_monkeypatch.db")
    database.init_db(db_path)
    cfg["app"]["db_path"] = db_path
    cfg["v4_auditor"]["capture"]["enable_desktop_capture"] = False
    if "v4_contact_enrichment" in cfg:
        cfg["v4_contact_enrichment"]["enabled"] = False

    lead_id = database.insert_lead(
        {
            "place_id": "ChIJ_split_mp_1",
            "business_name": "Austin Dental Split",
            "city": "Austin",
            "category": "Dentist",
            "website_url": "https://austindentalsplit.example.com",
            "status": "new",
        },
        db_path=db_path,
    )
    lead = database.get_lead_by_id(lead_id, db_path=db_path)

    chain_spy_calls = []

    def fake_detect_chain_signals(**kwargs):
        chain_spy_calls.append(kwargs.get("page_url"))
        return 0

    monkeypatch.setattr(auditor, "detect_chain_signals", fake_detect_chain_signals)

    fake_resp = MagicMock(status=200)
    fake_page = MagicMock()
    fake_page.url = "https://austindentalsplit.example.com/"
    fake_page.on = MagicMock()
    fake_page.add_init_script = AsyncMock()
    fake_page.set_extra_http_headers = AsyncMock()
    fake_page.goto = AsyncMock(return_value=fake_resp)
    fake_page.title = AsyncMock(return_value="Austin Dental Split | Home")
    fake_page.content = AsyncMock(
        return_value="<html><body><h1>Welcome</h1><a href='mailto:owner@austindentalsplit.example.com'>Email</a></body></html>"
    )

    async def fake_eval(script, *args):
        s = str(script)
        if "raw_links" in s or "renderedDomNodes" in s or "sticky_header_pct" in s:
            return {
                "ttfb_ms": 180,
                "load_time_sec": 1.2,
                "dom_nodes": 350,
                "mobile_broken": 0,
                "text_length": 900,
                "body_text": "Austin Dental Split comprehensive dental clinic serving local patients " * 6,
                "image_count": 4,
                "has_lead_capture": 1,
                "has_tel_link": 1,
                "sticky_header_pct": 8,
                "trust_signals": ["licensed", "insured"],
                "form_url": "https://austindentalsplit.example.com/contact",
                "raw_links": [{"href": "mailto:owner@austindentalsplit.example.com", "text": "Email", "is_credit": False}],
                "has_viewport_meta": True,
                "viewport_overflow": False,
                "latest_copyright_year": 2026,
                "has_legacy_layout_table": False,
                "asset_urls": [],
                "inline_style_ratio": 0.05,
                "body_font_px": 16.0,
                "above_fold_text_chars": 220,
                "broken_images_count": 0,
                "has_above_fold_cta": True,
                "title_text": "Austin Dental Split | Home",
                "meta_description": "Austin Dental Split clinic",
                "h1_count": 1,
                "json_ld_types": ["Dentist"],
            }
        if "document.body.innerText" in s:
            return "Austin Dental Split comprehensive dental clinic serving local patients " * 6
        return {}

    fake_page.evaluate = AsyncMock(side_effect=fake_eval)
    fake_page.wait_for_timeout = AsyncMock()
    fake_page.wait_for_load_state = AsyncMock()
    fake_page.screenshot = AsyncMock(
        return_value=b"\xff\xd8\xff\xe0" + (bytes(range(256)) * 30) + b"\xff\xd9"
    )
    fake_page.close = AsyncMock()

    fake_ctx = MagicMock()
    fake_ctx.new_page = AsyncMock(return_value=fake_page)
    fake_ctx.browser = None

    ok = asyncio.run(
        auditor.audit_single_site(
            fake_ctx,
            lead,
            cfg,
            asyncio.Semaphore(1),
            screenshots_dir=str(tmp_path / "shots"),
        )
    )
    assert ok is True
    assert len(chain_spy_calls) == 1
    assert "austindentalsplit.example.com" in str(chain_spy_calls[0])


def test_auditor_and_submodule_line_counts():
    auditor_lines = len((PROJECT_ROOT / "core" / "auditor.py").read_text(encoding="utf-8").splitlines())
    gate0_lines = len((PROJECT_ROOT / "core" / "auditor_gate0.py").read_text(encoding="utf-8").splitlines())
    capture_lines = len((PROJECT_ROOT / "core" / "auditor_capture.py").read_text(encoding="utf-8").splitlines())
    probes_lines = len((PROJECT_ROOT / "core" / "auditor_probes.py").read_text(encoding="utf-8").splitlines())

    assert auditor_lines < 2500
    assert gate0_lines > 50
    assert capture_lines > 50
    assert probes_lines > 50
    # Verify SVGAnimatedString-safe href helper remains intact in extracted JS probes
    assert "typeof el.href === 'string'" in auditor_probes.V4_SITE_METRICS_JS
    assert "typeof el.href === 'string'" in auditor_probes.V4_SUBPAGE_METRICS_JS
