import asyncio
import copy
import inspect
import json
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple, TypeVar

from core import auditor, c1_scraper, database, v4_classifier, v4_outreach, visual_auditor, workspaces

T = TypeVar("T")
_TERMINAL_STATUSES = "('contacted', 'replied', 'mockup_sent', 'call_booked', 'closed_won', 'closed_lost')"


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
    geo_grid_mode: Optional[str] = None
    use_profile: Optional[bool] = None


def _run_coro_sync(coro_factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Executes an async coroutine safely whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    result_box: Dict[str, Any] = {}
    error_box: Dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            result_box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # pragma: no cover
            error_box["error"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    if "error" in error_box:
        raise error_box["error"]
    return result_box["value"]


def _sync_industry_weights(effective_cfg: Dict[str, Any], industry_key: str, industry_spec: Dict[str, Any]) -> None:
    """Projects config['industries'][key]['scoring_weights'] into v4_classifier['industry_weights']."""
    raw_weights = industry_spec.get("scoring_weights")
    if not isinstance(raw_weights, dict) or not raw_weights:
        return

    def _pick(*keys: str, default: float) -> float:
        for k in keys:
            if raw_weights.get(k) is not None:
                try:
                    return max(0.0, float(raw_weights[k]))
                except (TypeError, ValueError):
                    return default
        return default

    weights_map = effective_cfg.setdefault("v4_classifier", {}).setdefault("industry_weights", {})
    weights_map[industry_key] = {
        "visual": _pick("visual", "visual_design", default=0.35),
        "conversion": _pick("conversion", "conversion_leak", default=0.35),
        "trust": _pick("trust", "trust_proof", default=0.30),
    }


def build_job_effective_config(job_spec: JobSpec, base_config: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Returns an isolated (effective_config, workspace_info) without mutating base_config."""
    effective_cfg = copy.deepcopy(base_config or {})
    ws = workspaces.resolve_workspace(job_spec.workspace_id, effective_cfg)
    industry_spec = workspaces.get_industry_spec(job_spec.industry_key, effective_cfg) if job_spec.industry_key else None
    country_code = str(job_spec.country_code or (industry_spec or {}).get("country_code") or (effective_cfg.get("app") or {}).get("target_country") or "US").strip().upper() or "US"

    app_cfg = effective_cfg.setdefault("app", {})
    app_cfg.update({"db_path": ws["db_path"], "target_country": country_code, "allow_live_send": bool(ws.get("allow_live_send", True))})
    effective_cfg.setdefault("v3_evidence", {}).setdefault("screenshots", {})["dir"] = ws["screenshot_dir"]

    v4_aud = effective_cfg.setdefault("v4_auditor", {})
    v4_aud.setdefault("capture", {}).update({"screenshot_dir": ws["screenshot_dir"], "context_recycle_interval": max(1, int(job_spec.context_refresh_every or 25))})
    v4_aud.setdefault("visual_audit", {})["enabled"] = bool(job_spec.vision_enabled)

    prefix_map = app_cfg.get("country_prefix_map") or {"US": "+1", "IN": "+91"}
    sc_cfg = effective_cfg.setdefault("scraper_c1", {})
    if q := str(job_spec.query or "").strip():
        sc_cfg["target_queries"] = [q]
    sc_cfg["max_results_per_query"] = max(1, int(job_spec.extract_limit or 40))
    sc_cfg["default_phone_prefix"] = prefix_map.get(country_code, sc_cfg.get("default_phone_prefix", "+1"))
    if job_spec.city:
        sc_cfg["target_city"] = str(job_spec.city).strip()
    if job_spec.geo_grid_mode:
        sc_cfg.setdefault("geo_grid", {})["enabled"] = str(job_spec.geo_grid_mode).strip().lower()
    if job_spec.use_profile is not None:
        sc_cfg["use_profile"] = bool(job_spec.use_profile)

    for reg_key, reg_spec in (workspaces.get_industries_registry(effective_cfg) or {}).items():
        if isinstance(reg_spec, dict):
            _sync_industry_weights(effective_cfg, reg_key, reg_spec)
    if job_spec.industry_key and isinstance(industry_spec, dict):
        _sync_industry_weights(effective_cfg, job_spec.industry_key, industry_spec)
    return effective_cfg, ws


def _format_industry_query(search_term: str, city: str) -> str:
    term_clean, city_clean = str(search_term or "").strip(), str(city or "").strip()
    if not city_clean:
        return term_clean
    if not term_clean:
        return city_clean
    return term_clean if city_clean.lower() in term_clean.lower() else f"{term_clean} {city_clean}"


def build_job_spec_from_industry(
    industry_key: str, city: str, workspace_id: str, config: Dict[str, Any], orchestrator_mode: str = "test_30day",
    extract_limit_override: Optional[int] = None, vision_enabled_override: Optional[bool] = None,
    top_n_override: Optional[int] = None, dry_run: bool = False,
) -> JobSpec:
    """Constructs a normalized JobSpec from config['industries'] and config['orchestrators']."""
    if not isinstance(spec := workspaces.get_industry_spec(industry_key, config), dict):
        raise ValueError(f"Unknown industry_key: {industry_key!r}")
    orch_cfg = workspaces.get_orchestrator_cfg(orchestrator_mode, config)
    extract_limit = max(1, int(extract_limit_override if extract_limit_override is not None else (spec.get("extract_limit") or orch_cfg.get("default_extract_limit") or 40)))

    if top_n_override is not None:
        top_n_cutoff = int(top_n_override) if int(top_n_override) > 0 else None
    else:
        raw_top = spec.get("top_n_cutoff") if ("top_n_cutoff" not in orch_cfg or (orch_cfg.get("top_n_cutoff") is not None and spec.get("top_n_cutoff") is not None)) else orch_cfg.get("top_n_cutoff")
        top_n_cutoff = int(raw_top) if raw_top is not None and int(raw_top) > 0 else None

    cfg_va_enabled = bool(((config or {}).get("v4_auditor") or {}).get("visual_audit", {}).get("enabled", True))
    resolved_ws = str(orch_cfg.get("workspace_id") or workspace_id or "").strip().lower()
    is_t30_ws = (resolved_ws == "test_30day")
    if is_t30_ws:
        vision_enabled = True if vision_enabled_override is None else bool(vision_enabled_override)
        geo_grid_mode: Optional[str] = "on"
    else:
        vision_enabled = bool(vision_enabled_override) if vision_enabled_override is not None else (bool(orch_cfg.get("vision_enabled", True)) and cfg_va_enabled)
        geo_grid_mode = str(orch_cfg.get("geo_grid_enabled")).strip().lower() if orch_cfg.get("geo_grid_enabled") else None
    return JobSpec(
        workspace_id=workspace_id, query=_format_industry_query(spec.get("search_term") or "", city), extract_limit=extract_limit,
        industry_key=industry_key, city=str(city or "").strip() or None, country_code=str(spec.get("country_code") or "US").strip().upper() or "US",
        top_n_cutoff=top_n_cutoff, context_refresh_every=max(1, int(orch_cfg.get("context_refresh_every") or 25)),
        vision_enabled=vision_enabled, run_outreach_prep=True, dry_run=bool(dry_run),
        orchestrator_mode=str(orchestrator_mode or "normal").strip() or "normal",
        geo_grid_mode=geo_grid_mode,
    )


def _call_hook(hook_fn: Callable[..., Any], **available_kwargs: Any) -> Any:
    sig = inspect.signature(hook_fn)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return hook_fn(**available_kwargs)
    return hook_fn(**{k: v for k, v in available_kwargs.items() if k in sig.parameters})


def _invoke_stage_hook(hooks: Optional[Dict[str, Callable[..., Any]]], name: str, result_keys: Tuple[str, ...], **kwargs: Any) -> Optional[int]:
    if not (hook_fn := (hooks or {}).get(name)):
        return None
    raw_res = _call_hook(hook_fn, **kwargs)
    if isinstance(raw_res, dict):
        for rk in result_keys:
            if rk in raw_res:
                val = raw_res[rk]
                return len(val or []) if isinstance(val, list) else int(val or 0)
        return 0
    return int(raw_res) if raw_res is not None else None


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
            row = conn.execute("SELECT COUNT(*) FROM leads WHERE test_30day_batch_id = ? AND industry_key = ?", (job_spec.batch_id, job_spec.industry_key)).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM leads WHERE run_id = ?", (run_id,)).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _tag_job_scraped_leads(db_path: str, run_id: int, max_id_before: int, job_spec: JobSpec, effective_cfg: Dict[str, Any]) -> None:
    country_code = str((effective_cfg.get("app") or {}).get("target_country") or job_spec.country_code or "US").strip().upper()
    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute("UPDATE leads SET run_id = ? WHERE id > ? AND run_id IS NULL", (run_id, max_id_before))
            for row in conn.execute("SELECT id, business_name, niche, industry_key, country_code, test_30day_batch_id FROM leads WHERE run_id = ?", (run_id,)).fetchall():
                ikey = str(row["industry_key"] or "").strip()
                if not ikey:
                    if job_spec.industry_key:
                        ikey = job_spec.industry_key
                    else:
                        detected = v4_classifier.classify_target_industry(row["niche"] or "", row["business_name"] or "", country_code, effective_cfg)
                        ikey = detected if detected and detected != "other" else (job_spec.industry_key or "")
                ccode = str(row["country_code"] or "").strip() or country_code
                batch_val = str(row["test_30day_batch_id"] or "").strip() or (job_spec.batch_id or "")
                conn.execute("UPDATE leads SET industry_key = NULLIF(?, ''), country_code = ?, test_30day_batch_id = NULLIF(?, ''), updated_at = CURRENT_TIMESTAMP WHERE id = ?", (ikey, ccode, batch_val, row["id"]))
    finally:
        conn.close()


def _fetch_job_leads(db_path: str, run_id: int, fallback_all_when_empty: bool = False, job_spec: Optional[JobSpec] = None) -> List[Dict[str, Any]]:
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute("SELECT * FROM leads WHERE test_30day_batch_id = ? AND industry_key = ? ORDER BY id ASC", (job_spec.batch_id, job_spec.industry_key)).fetchall() if (job_spec is not None and job_spec.batch_id and job_spec.industry_key) else []
        if not rows:
            rows = conn.execute("SELECT * FROM leads WHERE run_id = ? ORDER BY id ASC", (run_id,)).fetchall()
        if not rows and fallback_all_when_empty:
            rows = conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _stage_scrape(job_spec: JobSpec, effective_cfg: Dict[str, Any], ws: Dict[str, Any], run_id: int, hooks: Optional[Dict[str, Callable[..., Any]]] = None) -> int:
    max_id_before = _get_max_lead_id(ws["db_path"])
    if (hooked := _invoke_stage_hook(hooks, "scrape", ("scraped_count", "count"), effective_cfg=effective_cfg, config=effective_cfg, job_spec=job_spec, ws=ws, workspace=ws, run_id=run_id, db_path=ws["db_path"])) is not None:
        _tag_job_scraped_leads(ws["db_path"], run_id, max_id_before, job_spec, effective_cfg)
        return hooked

    candidates = [str(q).strip() for q in (job_spec.query_candidates or []) if str(q).strip()]
    if len(candidates) <= 1:
        raw_res = _run_coro_sync(lambda: c1_scraper.run_maps_scraper(effective_cfg, run_id=run_id))
        _tag_job_scraped_leads(ws["db_path"], run_id, max_id_before, job_spec, effective_cfg)
        return int(raw_res or 0)

    target_limit, total_raw = max(1, int(job_spec.extract_limit or 40)), 0
    for q_cand in candidates:
        if (cur := _count_scoped_leads(ws["db_path"], run_id, job_spec)) >= target_limit:
            break
        step_cfg = copy.deepcopy(effective_cfg)
        step_cfg.setdefault("scraper_c1", {}).update({"target_queries": [q_cand], "max_results_per_query": target_limit - cur})
        total_raw += int(_run_coro_sync(lambda sc=step_cfg: c1_scraper.run_maps_scraper(sc, run_id=run_id)) or 0)
        _tag_job_scraped_leads(ws["db_path"], run_id, max_id_before, job_spec, effective_cfg)
        max_id_before = _get_max_lead_id(ws["db_path"])
    return max(total_raw, _count_scoped_leads(ws["db_path"], run_id, job_spec))


def _stage_audit(job_spec: JobSpec, effective_cfg: Dict[str, Any], ws: Dict[str, Any], run_id: int, hooks: Optional[Dict[str, Callable[..., Any]]] = None) -> int:
    fallback_all = bool(hooks)
    if (hooks or {}).get("audit") is not None:
        leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
        hooked = _invoke_stage_hook(hooks, "audit", ("audited_count", "count"), effective_cfg=effective_cfg, config=effective_cfg, job_spec=job_spec, ws=ws, workspace=ws, run_id=run_id, db_path=ws["db_path"], screenshot_dir=ws["screenshot_dir"], screenshots_dir=ws["screenshot_dir"], context_refresh_every=job_spec.context_refresh_every, vision_enabled=job_spec.vision_enabled, leads=leads)
        if hooked is not None:
            return hooked

    auditor.process_no_website_leads(effective_cfg)
    _run_coro_sync(lambda: auditor.run_site_auditor(effective_cfg, screenshots_dir=ws["screenshot_dir"], context_refresh_every=job_spec.context_refresh_every, vision_enabled=job_spec.vision_enabled))
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    if unclassified := [l for l in leads if str(l.get("status") or "").lower() != "new" and not str(l.get("lead_lane") or "").strip()]:
        v4_classifier.reclassify_leads_v4_batch(unclassified, effective_cfg, db_path=ws["db_path"])
        leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    return sum(1 for l in leads if str(l.get("status") or "").lower() != "new" and (str(l.get("audit_json") or "").strip() or str(l.get("lead_lane") or "").strip()))


def _stage_vision(job_spec: JobSpec, effective_cfg: Dict[str, Any], ws: Dict[str, Any], run_id: int, hooks: Optional[Dict[str, Callable[..., Any]]] = None) -> int:
    if not job_spec.vision_enabled or not bool(visual_auditor.get_v4_visual_audit_cfg(effective_cfg).get("run_pre_cutoff", True)):
        return 0
    fallback_all = bool(hooks)
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec)
    if (hooked := _invoke_stage_hook(hooks, "vision", ("vision_audited_count", "succeeded"), effective_cfg=effective_cfg, config=effective_cfg, job_spec=job_spec, ws=ws, workspace=ws, run_id=run_id, db_path=ws["db_path"], screenshot_dir=ws["screenshot_dir"], leads=leads)) is not None:
        return hooked
    if not leads:
        return 0
    succeeded = int((visual_auditor.run_pre_cutoff_visual_batch(leads, effective_cfg, db_path=ws["db_path"]) or {}).get("succeeded", 0) or 0)
    if succeeded > 0:
        v4_classifier.reclassify_leads_v4_batch(_fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=fallback_all, job_spec=job_spec), effective_cfg, db_path=ws["db_path"])
    return succeeded


def _persist_option_b_cutoff(db_path: str, partition: Dict[str, List[Dict[str, Any]]]) -> None:
    """Persists Option-B Top-N selection flags without dropping no-site or quarantined leads."""
    conn = database.get_connection(db_path)
    try:
        with conn:
            for lead in (partition.get("selected") or []):
                conn.execute(f"UPDATE leads SET is_top10_selected = 1, status = CASE WHEN LOWER(COALESCE(status, '')) IN {_TERMINAL_STATUSES} THEN status ELSE 'outreach_ready' END, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (lead["id"],))
            for lead in (partition.get("separate_outreach") or []) + (partition.get("quarantined") or []):
                conn.execute("UPDATE leads SET is_top10_selected = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (lead["id"],))
            for lead in (partition.get("deprioritized") or []):
                conn.execute(f"UPDATE leads SET is_top10_selected = 0, status = CASE WHEN LOWER(COALESCE(status, '')) IN {_TERMINAL_STATUSES} THEN status ELSE 'deprioritized_cutoff' END, status_reason = COALESCE(NULLIF(TRIM(status_reason), ''), 'Did not clear Top-N cutoff'), updated_at = CURRENT_TIMESTAMP WHERE id = ?", (lead["id"],))
    finally:
        conn.close()


def _stage_cutoff(job_spec: JobSpec, effective_cfg: Dict[str, Any], ws: Dict[str, Any], run_id: int, hooks: Optional[Dict[str, Callable[..., Any]]] = None) -> int:
    if job_spec.top_n_cutoff is None or int(job_spec.top_n_cutoff) <= 0:
        return 0
    cap = int(job_spec.top_n_cutoff)
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=bool(hooks), job_spec=job_spec)
    if (hooked := _invoke_stage_hook(hooks, "cutoff", ("selected", "top_n_selected_count", "count"), effective_cfg=effective_cfg, config=effective_cfg, job_spec=job_spec, ws=ws, workspace=ws, run_id=run_id, db_path=ws["db_path"], top_n=cap, top_n_cutoff=cap, leads=leads)) is not None:
        return hooked
    if not leads:
        return 0
    partition = v4_classifier.select_v4_top_n(leads, top_n=cap, config=effective_cfg)
    _persist_option_b_cutoff(ws["db_path"], partition)
    return len(partition.get("selected") or [])


def _serialize_v4_outreach_envelope(res: Dict[str, Any]) -> str:
    model_used = res.get("model_used")
    return json.dumps({
        "ok": True, "blocked": False, "model": model_used or "deterministic_v4_fallback", "key_slot": "fallback",
        "generated_at": datetime.now(timezone.utc).isoformat(), "used_screenshot": False,
        "source": str(res.get("source") or "deterministic_v4_fallback"), "model_used": model_used,
        "validation_fallback_reasons": list(res.get("validation_fallback_reasons") or []),
        "lead_lane": res.get("lead_lane"), "opportunity_diagnosis": res.get("opportunity_diagnosis"),
        "channel_mode": res.get("channel_mode"), "pitches": res.get("pitch"),
    }, ensure_ascii=False)


def _stage_outreach_prep(job_spec: JobSpec, effective_cfg: Dict[str, Any], ws: Dict[str, Any], run_id: int, hooks: Optional[Dict[str, Callable[..., Any]]] = None) -> int:
    if not job_spec.run_outreach_prep:
        return 0
    leads = _fetch_job_leads(ws["db_path"], run_id, fallback_all_when_empty=bool(hooks), job_spec=job_spec)
    if (hooked := _invoke_stage_hook(hooks, "outreach", ("outreach_prepared_count", "count"), effective_cfg=effective_cfg, config=effective_cfg, job_spec=job_spec, ws=ws, workspace=ws, run_id=run_id, db_path=ws["db_path"], leads=leads)) is not None:
        return hooked
    if not leads:
        return 0

    has_cutoff, prepared = (job_spec.top_n_cutoff is not None and int(job_spec.top_n_cutoff) > 0), 0
    for lead in leads:
        if str(lead.get("ai_pitches_json") or "").strip():
            continue
        if has_cutoff and int(lead.get("is_top10_selected") or 0) != 1 and str(lead.get("lead_lane") or "").strip().lower() != "lane_no_site_or_broken":
            continue
        res = v4_outreach.generate_v4_outreach(lead, config=effective_cfg, allow_modern_override=False, require_contact=True, use_ai=False)
        if not res.get("blocked") and res.get("pitch"):
            database.update_lead_ai_pitches(int(lead["id"]), _serialize_v4_outreach_envelope(res), db_path=ws["db_path"])
            prepared += 1
    return prepared


def run_extraction_job(job_spec: JobSpec, config: Dict[str, Any], hooks: Optional[Dict[str, Callable[..., Any]]] = None) -> Dict[str, Any]:
    """Executes the unified v4 pipeline stages: Scrape -> Audit -> Vision -> Cutoff -> Outreach Prep."""
    effective_cfg, ws = build_job_effective_config(job_spec, config)
    base_result: Dict[str, Any] = {
        "status": "dry_run" if job_spec.dry_run else "completed", "workspace_id": ws["id"],
        "db_path": ws["db_path"], "screenshot_dir": ws["screenshot_dir"],
        "orchestrator_mode": job_spec.orchestrator_mode, "industry_key": job_spec.industry_key,
        "query": job_spec.query, "extract_limit": max(1, int(job_spec.extract_limit or 40)),
        "top_n_cutoff": job_spec.top_n_cutoff, "context_refresh_every": max(1, int(job_spec.context_refresh_every or 25)),
        "vision_enabled": bool(job_spec.vision_enabled), "scraped_count": 0, "audited_count": 0,
        "vision_audited_count": 0, "top_n_selected_count": 0, "outreach_prepared_count": 0, "errors": [],
    }
    if job_spec.dry_run:
        return base_result

    if db_dir := os.path.dirname(os.path.abspath(ws["db_path"])):
        os.makedirs(db_dir, exist_ok=True)
    os.makedirs(ws["screenshot_dir"], exist_ok=True)
    database.init_db(ws["db_path"])
    database.copy_nanpa_prefixes_if_empty(ws["db_path"], (config.get("app") or {}).get("db_path") if isinstance(config, dict) else None)

    run_id = database.create_run(
        run_type=job_spec.orchestrator_mode or "normal", query=job_spec.query,
        metadata={"workspace_id": ws["id"], "orchestrator_mode": job_spec.orchestrator_mode, "industry_key": job_spec.industry_key, "city": job_spec.city, "country_code": effective_cfg["app"]["target_country"]},
        db_path=ws["db_path"],
    )

    errors: List[str] = []
    for name, count_key, fn in (
        ("scrape", "scraped_count", _stage_scrape), ("audit", "audited_count", _stage_audit),
        ("vision", "vision_audited_count", _stage_vision), ("cutoff", "top_n_selected_count", _stage_cutoff),
        ("outreach", "outreach_prepared_count", _stage_outreach_prep),
    ):
        try:
            base_result[count_key] = int(fn(job_spec, effective_cfg, ws, run_id, hooks=hooks) or 0)
        except Exception as exc:
            logging.exception("Pipeline stage '%s' failed for job %s: %s", name, job_spec.query, exc)
            errors.append(f"{name}: {exc}")

    base_result["errors"] = errors
    if errors:
        base_result["status"] = "partial_error"
        database.fail_run(run_id, "; ".join(errors), db_path=ws["db_path"])
    else:
        base_result["status"] = "completed"
        final_leads = _fetch_job_leads(ws["db_path"], run_id, job_spec=job_spec)
        if final_leads:
            base_result["deprioritized_count"] = sum(1 for l in final_leads if str(l.get("status") or "").lower() == "deprioritized_cutoff")
            lane_summary: Dict[str, int] = {
                "total": len(final_leads), "lane_prime_rebuild": 0, "lane_conversion_fix": 0,
                "lane_no_site_or_broken": 0, "lane_skip_modern_or_locked": 0, "lane_quarantine_blocked": 0,
            }
            for row in final_leads:
                if (lv := str(row.get("lead_lane") or "").strip()) in lane_summary:
                    lane_summary[lv] += 1
            base_result["lane_counts"] = lane_summary
        else:
            base_result["deprioritized_count"], base_result["lane_counts"] = 0, None
        database.complete_run(
            run_id, harvested=base_result["scraped_count"], audited=base_result["audited_count"],
            ready=base_result["top_n_selected_count"] or base_result["outreach_prepared_count"], db_path=ws["db_path"],
        )
    return base_result
