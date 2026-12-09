import asyncio
import copy
import inspect
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple, TypeVar

from core import (
    auditor,
    c1_scraper,
    classifier,
    database,
    v4_classifier,
    v4_outreach,
    visual_auditor,
    workspaces,
)

T = TypeVar("T")


@dataclass
class JobSpec:
    """Mode-agnostic specification for a single pipeline extraction job."""

    workspace_id: str
    query: str
    extract_limit: int = 40
    industry_key: Optional[str] = None
    city: Optional[str] = None
    country_code: Optional[str] = None
    top_n_cutoff: Optional[int] = None
    context_refresh_every: int = 25
    vision_enabled: bool = True
    run_outreach_prep: bool = True
    dry_run: bool = False
    orchestrator_mode: str = "normal"
    batch_id: Optional[str] = None
    query_candidates: Optional[List[str]] = None


def _run_coro_sync(coro_factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Executes an async coroutine safely whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())

    result_box: Dict[str, Any] = {}
    error_box: Dict[str, BaseException] = {}
    import threading

    def _runner() -> None:
        try:
            result_box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # pragma: no cover - defensive thread bridge
            error_box["error"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in error_box:
        raise error_box["error"]
    return result_box["value"]


def _sync_industry_weights(
    effective_cfg: Dict[str, Any],
    industry_key: str,
    industry_spec: Dict[str, Any],
) -> None:
    """Projects config['industries'][key]['scoring_weights'] into v4_classifier['industry_weights']."""
    raw_weights = industry_spec.get("scoring_weights")
    if not isinstance(raw_weights, dict) or not raw_weights:
        return

    def _pick_float(*keys: str, default: float) -> float:
        for key in keys:
            if key in raw_weights and raw_weights[key] is not None:
                try:
                    val = float(raw_weights[key])
                    return val if val >= 0.0 else 0.0
                except (TypeError, ValueError):
                    return default
        return default

    mapped = {
        "visual": _pick_float("visual", "visual_design", default=0.35),
        "conversion": _pick_float("conversion", "conversion_leak", default=0.35),
        "trust": _pick_float("trust", "trust_proof", default=0.30),
    }
    v4_cls = effective_cfg.setdefault("v4_classifier", {})
    weights_map = v4_cls.setdefault("industry_weights", {})
    weights_map[industry_key] = mapped


def build_job_effective_config(
    job_spec: JobSpec,
    base_config: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Returns an isolated (effective_config, workspace_info) pair without mutating base_config.
    Injects workspace isolation paths, runtime cadence/Vision controls, and synced industry weights.
    """
    effective_cfg = copy.deepcopy(base_config or {})
    ws = workspaces.resolve_workspace(job_spec.workspace_id, effective_cfg)

    industry_spec = (
        workspaces.get_industry_spec(job_spec.industry_key, effective_cfg)
        if job_spec.industry_key
        else None
    )
    country_code = str(
        job_spec.country_code
        or (industry_spec or {}).get("country_code")
        or (effective_cfg.get("app") or {}).get("target_country")
        or "US"
    ).strip().upper() or "US"

    app_cfg = effective_cfg.setdefault("app", {})
    app_cfg["db_path"] = ws["db_path"]
    app_cfg["target_country"] = country_code
    app_cfg["allow_live_send"] = bool(ws.get("allow_live_send", True))

    ev_cfg = effective_cfg.setdefault("v3_evidence", {})
    ev_shots = ev_cfg.setdefault("screenshots", {})
    ev_shots["dir"] = ws["screenshot_dir"]

    v4_aud_cfg = effective_cfg.setdefault("v4_auditor", {})
    cap_cfg = v4_aud_cfg.setdefault("capture", {})
    cap_cfg["screenshot_dir"] = ws["screenshot_dir"]
    cap_cfg["context_recycle_interval"] = max(1, int(job_spec.context_refresh_every or 25))

    va_cfg = v4_aud_cfg.setdefault("visual_audit", {})
    va_cfg["enabled"] = bool(job_spec.vision_enabled)

    prefix_map = app_cfg.get("country_prefix_map") or {"US": "+1", "IN": "+91"}
    sc_cfg = effective_cfg.setdefault("scraper_c1", {})
    if str(job_spec.query or "").strip():
        sc_cfg["target_queries"] = [str(job_spec.query).strip()]
    sc_cfg["max_results_per_query"] = max(1, int(job_spec.extract_limit or 40))
    sc_cfg["default_phone_prefix"] = prefix_map.get(country_code, sc_cfg.get("default_phone_prefix", "+1"))
    if job_spec.city:
        sc_cfg["target_city"] = str(job_spec.city).strip()

    if job_spec.industry_key and isinstance(industry_spec, dict):
        _sync_industry_weights(effective_cfg, job_spec.industry_key, industry_spec)

    return effective_cfg, ws


def _format_industry_query(search_term: str, city: str) -> str:
    """Combines industry search_term and city without duplicating city if already present."""
    term_clean = str(search_term or "").strip()
    city_clean = str(city or "").strip()
    if not city_clean:
        return term_clean
    if not term_clean:
        return city_clean
    if city_clean.lower() in term_clean.lower():
        return term_clean
    return f"{term_clean} {city_clean}"


def build_job_spec_from_industry(
    industry_key: str,
    city: str,
    workspace_id: str,
    config: Dict[str, Any],
    orchestrator_mode: str = "test_30day",
    extract_limit_override: Optional[int] = None,
    vision_enabled_override: Optional[bool] = None,
    top_n_override: Optional[int] = None,
    dry_run: bool = False,
) -> JobSpec:
    """Constructs a normalized JobSpec from config['industries'] and config['orchestrators']."""
    spec = workspaces.get_industry_spec(industry_key, config)
    if not isinstance(spec, dict):
        raise ValueError(f"Unknown industry_key: {industry_key!r}")

    orch_cfg = workspaces.get_orchestrator_cfg(orchestrator_mode, config)
    query = _format_industry_query(spec.get("search_term") or "", city)

    raw_limit = (
        extract_limit_override
        if extract_limit_override is not None
        else (spec.get("extract_limit") or orch_cfg.get("default_extract_limit") or 40)
    )
    extract_limit = max(1, int(raw_limit))

    if top_n_override is not None:
        top_n_cutoff = int(top_n_override) if int(top_n_override) > 0 else None
    elif "top_n_cutoff" in orch_cfg:
        orch_top = orch_cfg.get("top_n_cutoff")
        if orch_top is not None and spec.get("top_n_cutoff") is not None:
            raw_spec_top = int(spec["top_n_cutoff"])
            top_n_cutoff = raw_spec_top if raw_spec_top > 0 else None
        else:
            top_n_cutoff = int(orch_top) if orch_top is not None and int(orch_top) > 0 else None
    else:
        raw_spec_top = spec.get("top_n_cutoff")
        top_n_cutoff = int(raw_spec_top) if raw_spec_top is not None and int(raw_spec_top) > 0 else None

    context_refresh_every = max(1, int(orch_cfg.get("context_refresh_every") or 25))
    cfg_va_enabled = bool(((config or {}).get("v4_auditor") or {}).get("visual_audit", {}).get("enabled", True))
    vision_enabled = (
        bool(vision_enabled_override)
        if vision_enabled_override is not None
        else (bool(orch_cfg.get("vision_enabled", True)) and cfg_va_enabled)
    )

    return JobSpec(
        workspace_id=workspace_id,
        query=query,
        extract_limit=extract_limit,
        industry_key=industry_key,
        city=str(city or "").strip() or None,
        country_code=str(spec.get("country_code") or "US").strip().upper() or "US",
        top_n_cutoff=top_n_cutoff,
        context_refresh_every=context_refresh_every,
        vision_enabled=vision_enabled,
        run_outreach_prep=True,
        dry_run=bool(dry_run),
        orchestrator_mode=str(orchestrator_mode or "normal").strip() or "normal",
    )


def _call_hook(hook_fn: Callable[..., Any], **available_kwargs: Any) -> Any:
    """Invokes an injectable test hook passing only parameters declared in its signature."""
    sig = inspect.signature(hook_fn)
    params = sig.parameters.values()
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return hook_fn(**available_kwargs)
    accepted = {
        name: val
        for name, val in available_kwargs.items()
        if name in sig.parameters
    }
    return hook_fn(**accepted)


def _get_max_lead_id(db_path: str) -> int:
    conn = database.get_connection(db_path)
    try:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM leads").fetchone()
        return int(row["max_id"]) if row else 0
    finally:
        conn.close()


def _count_scoped_leads(db_path: str, run_id: int, job_spec: JobSpec) -> int:
    conn = database.get_connection(db_path)
    try:
        if job_spec.batch_id and job_spec.industry_key:
            row = conn.execute(
                "SELECT COUNT(*) FROM leads WHERE test_30day_batch_id = ? AND industry_key = ?",
                (job_spec.batch_id, job_spec.industry_key),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM leads WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _tag_job_scraped_leads(
    db_path: str,
    run_id: int,
    max_id_before: int,
    job_spec: JobSpec,
    effective_cfg: Dict[str, Any],
) -> None:
    """Associates newly inserted leads with run_id and populates industry_key, country_code, and optional batch_id."""
    country_code = str(
        (effective_cfg.get("app") or {}).get("target_country")
        or job_spec.country_code
        or "US"
    ).strip().upper()

    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                UPDATE leads
                SET run_id = ?
                WHERE id > ? AND run_id IS NULL
                """,
                (run_id, max_id_before),
            )
            rows = conn.execute(
                """
                SELECT id, business_name, niche, industry_key, country_code, test_30day_batch_id
                FROM leads
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchall()
            for row in rows:
                ikey = str(row["industry_key"] or "").strip()
                if not ikey:
                    if job_spec.industry_key:
                        ikey = job_spec.industry_key
                    else:
                        detected = classifier.classify_target_industry(
                            row["niche"] or "",
                            row["business_name"] or "",
                            country_code,
                            effective_cfg,
                        )
                        ikey = detected if detected and detected != "other" else (job_spec.industry_key or "")
                ccode = str(row["country_code"] or "").strip() or country_code
                batch_val = str(row["test_30day_batch_id"] or "").strip() or (job_spec.batch_id or "")
                conn.execute(
                    """
                    UPDATE leads
                    SET industry_key = NULLIF(?, ''),
                        country_code = ?,
                        test_30day_batch_id = NULLIF(?, ''),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (ikey, ccode, batch_val, row["id"]),
                )
    finally:
        conn.close()


def _fetch_job_leads(
    db_path: str,
    run_id: int,
    fallback_all_when_empty: bool = False,
    job_spec: Optional[JobSpec] = None,
) -> List[Dict[str, Any]]:
    conn = database.get_connection(db_path)
    try:
        if job_spec is not None and job_spec.batch_id and job_spec.industry_key:
            rows = conn.execute(
                "SELECT * FROM leads WHERE test_30day_batch_id = ? AND industry_key = ? ORDER BY id ASC",
                (job_spec.batch_id, job_spec.industry_key),
            ).fetchall()
        else:
            rows = []
        if not rows:
            rows = conn.execute(
                "SELECT * FROM leads WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        if not rows and fallback_all_when_empty:
            rows = conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _stage_scrape(
    job_spec: JobSpec,
    effective_cfg: Dict[str, Any],
    ws: Dict[str, Any],
    run_id: int,
    hooks: Optional[Dict[str, Callable[..., Any]]] = None,
) -> int:
    max_id_before = _get_max_lead_id(ws["db_path"])
    hook_fn = (hooks or {}).get("scrape")
    if hook_fn is not None:
        raw_res = _call_hook(
            hook_fn,
            effective_cfg=effective_cfg,
            config=effective_cfg,
            job_spec=job_spec,
            ws=ws,
            workspace=ws,
            run_id=run_id,
            db_path=ws["db_path"],
        )
        _tag_job_scraped_leads(ws["db_path"], run_id, max_id_before, job_spec, effective_cfg)
        if isinstance(raw_res, dict):
            return int(raw_res.get("scraped_count", raw_res.get("count", 0)) or 0)
        return int(raw_res or 0)

    candidates = [str(q).strip() for q in (job_spec.query_candidates or []) if str(q).strip()]
    if len(candidates) <= 1:
        raw_res = _run_coro_sync(
            lambda: c1_scraper.run_maps_scraper(effective_cfg, run_id=run_id)
        )
        _tag_job_scraped_leads(ws["db_path"], run_id, max_id_before, job_spec, effective_cfg)
        return int(raw_res or 0)

    target_limit = max(1, int(job_spec.extract_limit or 40))
    total_raw = 0
    for q_cand in candidates:
        cur_count = _count_scoped_leads(ws["db_path"], run_id, job_spec)
        if cur_count >= target_limit:
            break
        remaining = target_limit - cur_count
        step_cfg = copy.deepcopy(effective_cfg)
        sc_step = step_cfg.setdefault("scraper_c1", {})
        sc_step["target_queries"] = [q_cand]
        sc_step["max_results_per_query"] = remaining
        raw_res = _run_coro_sync(
            lambda sc=step_cfg: c1_scraper.run_maps_scraper(sc, run_id=run_id)
        )
        total_raw += int(raw_res or 0)
        _tag_job_scraped_leads(ws["db_path"], run_id, max_id_before, job_spec, effective_cfg)
        max_id_before = _get_max_lead_id(ws["db_path"])
    return max(total_raw, _count_scoped_leads(ws["db_path"], run_id, job_spec))


def _stage_audit(
    job_spec: JobSpec,
    effective_cfg: Dict[str, Any],
    ws: Dict[str, Any],
    run_id: int,
    hooks: Optional[Dict[str, Callable[..., Any]]] = None,
) -> int:
    hook_fn = (hooks or {}).get("audit")
    fallback_all = bool(hooks)
    if hook_fn is not None:
        leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
        raw_res = _call_hook(
            hook_fn,
            effective_cfg=effective_cfg,
            config=effective_cfg,
            job_spec=job_spec,
            ws=ws,
            workspace=ws,
            run_id=run_id,
            db_path=ws["db_path"],
            screenshot_dir=ws["screenshot_dir"],
            screenshots_dir=ws["screenshot_dir"],
            context_refresh_every=job_spec.context_refresh_every,
            vision_enabled=job_spec.vision_enabled,
            leads=leads,
        )
        if isinstance(raw_res, dict):
            return int(raw_res.get("audited_count", raw_res.get("count", 0)) or 0)
        if raw_res is not None:
            return int(raw_res)

    auditor.process_no_website_leads(effective_cfg)
    _run_coro_sync(
        lambda: auditor.run_site_auditor(
            effective_cfg,
            screenshots_dir=ws["screenshot_dir"],
            context_refresh_every=job_spec.context_refresh_every,
            vision_enabled=job_spec.vision_enabled,
        )
    )
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    if v4_classifier.should_use_v4_classifier(effective_cfg):
        unclassified = [
            l
            for l in leads
            if str(l.get("status") or "").lower() != "new" and not str(l.get("lead_lane") or "").strip()
        ]
        if unclassified:
            v4_classifier.reclassify_leads_v4_batch(unclassified, effective_cfg, db_path=ws["db_path"])
            leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    return sum(
        1
        for l in leads
        if str(l.get("status") or "").lower() != "new"
        and (str(l.get("audit_json") or "").strip() or str(l.get("lead_lane") or "").strip())
    )


def _stage_vision(
    job_spec: JobSpec,
    effective_cfg: Dict[str, Any],
    ws: Dict[str, Any],
    run_id: int,
    hooks: Optional[Dict[str, Callable[..., Any]]] = None,
) -> int:
    va_cfg = visual_auditor.get_v4_visual_audit_cfg(effective_cfg)
    if not job_spec.vision_enabled or not bool(va_cfg.get("enabled", True)) or not bool(va_cfg.get("run_pre_cutoff", True)):
        return 0

    fallback_all = bool(hooks)
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    hook_fn = (hooks or {}).get("vision")
    if hook_fn is not None:
        raw_res = _call_hook(
            hook_fn,
            effective_cfg=effective_cfg,
            config=effective_cfg,
            job_spec=job_spec,
            ws=ws,
            workspace=ws,
            run_id=run_id,
            db_path=ws["db_path"],
            screenshot_dir=ws["screenshot_dir"],
            leads=leads,
        )
        if isinstance(raw_res, dict):
            return int(raw_res.get("vision_audited_count", raw_res.get("succeeded", 0)) or 0)
        return int(raw_res or 0)

    if not leads:
        return 0

    stats = visual_auditor.run_pre_cutoff_visual_batch(
        leads,
        effective_cfg,
        db_path=ws["db_path"],
    )
    succeeded = int((stats or {}).get("succeeded", 0) or 0)
    if succeeded > 0 and v4_classifier.should_use_v4_classifier(effective_cfg):
        refreshed = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
        v4_classifier.reclassify_leads_v4_batch(refreshed, effective_cfg, db_path=ws["db_path"])
    return succeeded


def _persist_option_b_cutoff(
    db_path: str,
    partition: Dict[str, List[Dict[str, Any]]],
) -> None:
    """Persists Option-B Top-N selection flags without dropping no-site or quarantined leads."""
    selected = partition.get("selected") or []
    deprioritized = partition.get("deprioritized") or []
    separate = partition.get("separate_outreach") or []
    quarantined = partition.get("quarantined") or []

    conn = database.get_connection(db_path)
    try:
        with conn:
            for lead in selected:
                conn.execute(
                    """
                    UPDATE leads
                    SET is_top10_selected = 1,
                        status = CASE
                            WHEN LOWER(COALESCE(status, '')) IN ('contacted', 'replied', 'mockup_sent', 'call_booked', 'closed_won', 'closed_lost')
                            THEN status
                            ELSE 'outreach_ready'
                        END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (lead["id"],),
                )
            for lead in separate + quarantined:
                conn.execute(
                    """
                    UPDATE leads
                    SET is_top10_selected = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (lead["id"],),
                )
            for lead in deprioritized:
                conn.execute(
                    """
                    UPDATE leads
                    SET is_top10_selected = 0,
                        status = CASE
                            WHEN LOWER(COALESCE(status, '')) IN ('contacted', 'replied', 'mockup_sent', 'call_booked', 'closed_won', 'closed_lost')
                            THEN status
                            ELSE 'deprioritized_cutoff'
                        END,
                        status_reason = COALESCE(NULLIF(TRIM(status_reason), ''), 'Did not clear Top-N cutoff'),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (lead["id"],),
                )
    finally:
        conn.close()


def _stage_cutoff(
    job_spec: JobSpec,
    effective_cfg: Dict[str, Any],
    ws: Dict[str, Any],
    run_id: int,
    hooks: Optional[Dict[str, Callable[..., Any]]] = None,
) -> int:
    if job_spec.top_n_cutoff is None or int(job_spec.top_n_cutoff) <= 0:
        return 0

    cap = int(job_spec.top_n_cutoff)
    fallback_all = bool(hooks)
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    hook_fn = (hooks or {}).get("cutoff")
    if hook_fn is not None:
        raw_res = _call_hook(
            hook_fn,
            effective_cfg=effective_cfg,
            config=effective_cfg,
            job_spec=job_spec,
            ws=ws,
            workspace=ws,
            run_id=run_id,
            db_path=ws["db_path"],
            top_n=cap,
            top_n_cutoff=cap,
            leads=leads,
        )
        if isinstance(raw_res, dict) and "selected" in raw_res:
            return len(raw_res.get("selected") or [])
        if isinstance(raw_res, dict):
            return int(raw_res.get("top_n_selected_count", raw_res.get("count", 0)) or 0)
        return int(raw_res or 0)

    if not leads:
        return 0
    partition = v4_classifier.select_v4_top_n(leads, top_n=cap, config=effective_cfg)
    _persist_option_b_cutoff(ws["db_path"], partition)
    return len(partition.get("selected") or [])


def _serialize_v4_outreach_envelope(res: Dict[str, Any]) -> str:
    """Formats v4_outreach result into the standard ai_pitches_json envelope."""
    now_iso = datetime.now(timezone.utc).isoformat()
    model_used = res.get("model_used")
    payload = {
        "ok": True,
        "blocked": False,
        "model": model_used or "deterministic_v4_fallback",
        "key_slot": "fallback",
        "generated_at": now_iso,
        "used_screenshot": False,
        "source": str(res.get("source") or "deterministic_v4_fallback"),
        "model_used": model_used,
        "validation_fallback_reasons": list(res.get("validation_fallback_reasons") or []),
        "lead_lane": res.get("lead_lane"),
        "opportunity_diagnosis": res.get("opportunity_diagnosis"),
        "channel_mode": res.get("channel_mode"),
        "pitches": res.get("pitch"),
    }
    return json.dumps(payload, ensure_ascii=False)


def _stage_outreach_prep(
    job_spec: JobSpec,
    effective_cfg: Dict[str, Any],
    ws: Dict[str, Any],
    run_id: int,
    hooks: Optional[Dict[str, Callable[..., Any]]] = None,
) -> int:
    if not job_spec.run_outreach_prep:
        return 0

    fallback_all = bool(hooks)
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    hook_fn = (hooks or {}).get("outreach")
    if hook_fn is not None:
        raw_res = _call_hook(
            hook_fn,
            effective_cfg=effective_cfg,
            config=effective_cfg,
            job_spec=job_spec,
            ws=ws,
            workspace=ws,
            run_id=run_id,
            db_path=ws["db_path"],
            leads=leads,
        )
        if isinstance(raw_res, dict):
            return int(raw_res.get("outreach_prepared_count", raw_res.get("count", 0)) or 0)
        return int(raw_res or 0)

    if not leads:
        return 0

    has_cutoff = job_spec.top_n_cutoff is not None and int(job_spec.top_n_cutoff) > 0
    prepared = 0
    for lead in leads:
        if str(lead.get("ai_pitches_json") or "").strip():
            continue
        lane = str(lead.get("lead_lane") or "").strip().lower()
        if has_cutoff and int(lead.get("is_top10_selected") or 0) != 1 and lane != "lane_no_site_or_broken":
            continue
        res = v4_outreach.generate_v4_outreach(
            lead,
            config=effective_cfg,
            allow_modern_override=False,
            require_contact=True,
            use_ai=False,
        )
        if res.get("blocked") or not res.get("pitch"):
            continue
        database.update_lead_ai_pitches(
            int(lead["id"]),
            _serialize_v4_outreach_envelope(res),
            db_path=ws["db_path"],
        )
        prepared += 1
    return prepared


def run_extraction_job(
    job_spec: JobSpec,
    config: Dict[str, Any],
    hooks: Optional[Dict[str, Callable[..., Any]]] = None,
) -> Dict[str, Any]:
    """
    Executes the unified v4 pipeline stages identically for any caller workspace/orchestrator:
    Scrape -> Audit+Probes+Enrichment+Classify -> Toggleable Vision -> Optional Top-N Cutoff -> Outreach Prep.
    """
    effective_cfg, ws = build_job_effective_config(job_spec, config)

    base_result: Dict[str, Any] = {
        "status": "dry_run" if job_spec.dry_run else "completed",
        "workspace_id": ws["id"],
        "db_path": ws["db_path"],
        "screenshot_dir": ws["screenshot_dir"],
        "orchestrator_mode": job_spec.orchestrator_mode,
        "industry_key": job_spec.industry_key,
        "query": job_spec.query,
        "extract_limit": max(1, int(job_spec.extract_limit or 40)),
        "top_n_cutoff": job_spec.top_n_cutoff,
        "context_refresh_every": max(1, int(job_spec.context_refresh_every or 25)),
        "vision_enabled": bool(job_spec.vision_enabled),
        "scraped_count": 0,
        "audited_count": 0,
        "vision_audited_count": 0,
        "top_n_selected_count": 0,
        "outreach_prepared_count": 0,
        "errors": [],
    }
    if job_spec.dry_run:
        return base_result

    db_dir = os.path.dirname(os.path.abspath(ws["db_path"]))
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    os.makedirs(ws["screenshot_dir"], exist_ok=True)
    database.init_db(ws["db_path"])
    database.copy_nanpa_prefixes_if_empty(ws["db_path"], (config.get("app") or {}).get("db_path") if isinstance(config, dict) else None)

    run_id = database.create_run(
        run_type=job_spec.orchestrator_mode or "normal",
        query=job_spec.query,
        metadata={
            "workspace_id": ws["id"],
            "orchestrator_mode": job_spec.orchestrator_mode,
            "industry_key": job_spec.industry_key,
            "city": job_spec.city,
            "country_code": effective_cfg["app"]["target_country"],
        },
        db_path=ws["db_path"],
    )

    errors: List[str] = []
    stages: List[Tuple[str, str, Callable[..., int]]] = [
        ("scrape", "scraped_count", _stage_scrape),
        ("audit", "audited_count", _stage_audit),
        ("vision", "vision_audited_count", _stage_vision),
        ("cutoff", "top_n_selected_count", _stage_cutoff),
        ("outreach", "outreach_prepared_count", _stage_outreach_prep),
    ]

    for stage_name, count_key, stage_fn in stages:
        try:
            base_result[count_key] = int(
                stage_fn(job_spec, effective_cfg, ws, run_id, hooks=hooks) or 0
            )
        except Exception as exc:
            logging.exception("Pipeline stage '%s' failed for job %s: %s", stage_name, job_spec.query, exc)
            errors.append(f"{stage_name}: {exc}")

    base_result["errors"] = errors
    if errors:
        base_result["status"] = "partial_error"
        database.fail_run(run_id, "; ".join(errors), db_path=ws["db_path"])
    else:
        base_result["status"] = "completed"
        final_leads = _fetch_job_leads(ws["db_path"], run_id, job_spec=job_spec)
        if final_leads:
            base_result["deprioritized_count"] = sum(
                1 for l in final_leads if str(l.get("status") or "").lower() == "deprioritized_cutoff"
            )
            lane_summary: Dict[str, int] = {
                "total": len(final_leads),
                "lane_prime_rebuild": 0,
                "lane_conversion_fix": 0,
                "lane_no_site_or_broken": 0,
                "lane_skip_modern_or_locked": 0,
                "lane_quarantine_blocked": 0,
            }
            for lead_row in final_leads:
                lane_val = str(lead_row.get("lead_lane") or "").strip()
                if lane_val in lane_summary:
                    lane_summary[lane_val] += 1
            base_result["lane_counts"] = lane_summary
        else:
            base_result["deprioritized_count"] = 0
            base_result["lane_counts"] = None
        database.complete_run(
            run_id,
            harvested=base_result["scraped_count"],
            audited=base_result["audited_count"],
            ready=base_result["top_n_selected_count"] or base_result["outreach_prepared_count"],
            db_path=ws["db_path"],
        )

    return base_result
