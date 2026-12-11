"""Lean v4 Lead Pipeline Dashboard — FastAPI + Jinja2 + HTMX."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from core import (
    auditor,
    auditor_gate0,
    database,
    email_sender,
    v4_classifier,
    v4_operations,
    v4_outreach,
    v4_preflight,
    workspaces,
)

PROJECT_ROOT = Path(__file__).resolve().parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
STATIC_DIR = PROJECT_ROOT / "static"
CONFIG_PATH = PROJECT_ROOT / "config.json"

VALID_LANES = (
    ("all", "All Leads", "0"),
    ("lane_prime_rebuild", "Prime Rebuild", "1"),
    ("lane_conversion_fix", "Conversion Fix", "2"),
    ("lane_no_site_or_broken", "No Site / Broken", "3"),
    ("lane_quarantine_blocked", "Quarantined", "4"),
)
STATUS_TABS = (
    ("all", "All"),
    ("outreach_ready", "Outreach Ready"),
    ("contacted", "Contacted"),
    ("replied", "Replied"),
    ("deferred", "Deferred"),
    ("missing_info", "Missing Info"),
    ("disqualified", "Disqualified"),
    ("new", "New"),
)
VALID_DEAL_STAGES = ("none", "interested", "replied", "call_booked", "proposal_sent", "won", "lost")
DAILY_GOAL_TARGET = 25
_MAJOR_FU_CHANNELS = ("email", "whatsapp", "facebook", "linkedin")


def _load_cfg() -> Dict[str, Any]:
    if CONFIG_PATH.is_file():
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return database.get_default_config()


def _external_url(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if not val.startswith(("http://", "https://")) and "." in val and " " not in val:
        val = "https://" + val
    parsed = urllib.parse.urlparse(val)
    return val if parsed.scheme in ("http", "https") and parsed.netloc else ""


def _wa_digits(raw: Any) -> str:
    return re.sub(r"\D", "", str(raw or ""))


def _short_json(val: Any) -> Dict[str, Any]:
    return v4_classifier.safe_parse_json_dict(val)


def _resolve_req_ws(request: Request, cfg: Dict[str, Any], explicit_ws: Optional[str] = None) -> Dict[str, Any]:
    cand = (
        str(explicit_ws or "").strip()
        or str(request.cookies.get("active_workspace") or "").strip()
        or os.environ.get("LEAD_PIPELINE_WORKSPACE", "").strip()
        or "normal"
    )
    try:
        return workspaces.resolve_workspace(cand, cfg)
    except Exception:
        return workspaces.resolve_workspace("normal", cfg)


def _ensure_ws_db(ws: Dict[str, Any]) -> str:
    db_path = ws["db_path"]
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    database.init_db(db_path)
    return db_path


def _hx_redirect(url: str, ws_cookie: Optional[str] = None) -> HTMLResponse:
    resp = HTMLResponse("", status_code=200, headers={"HX-Redirect": url})
    if ws_cookie is not None:
        resp.set_cookie("active_workspace", ws_cookie, httponly=True, samesite="lax")
    return resp


# ---------------------------------------------------------------------------
# Parameterized SQL Helpers (Dashboard-Specific Queries & Writes)
# ---------------------------------------------------------------------------

def _append_common_filters(
    clauses: List[str],
    params: List[Any],
    *,
    country: str = "ALL",
    industry: str = "ALL",
    channel: str = "all",
    top_n: str = "all",
    search: str = "",
    prefix: str = "",
) -> None:
    p = f"{prefix}." if prefix else ""
    if country and country != "ALL":
        clauses.append(f"UPPER(COALESCE({p}country_code, '')) = ?")
        params.append(country.upper())
    if industry and industry != "ALL":
        clauses.append(f"COALESCE({p}industry_key, '') = ?")
        params.append(industry)
    if top_n == "top10":
        clauses.append(f"COALESCE({p}is_top10_selected, 0) = 1")
    if channel == "email":
        clauses.append(f"(TRIM(COALESCE({p}dm_email, '')) != '' OR TRIM(COALESCE({p}generic_email, '')) != '')")
    elif channel == "whatsapp":
        clauses.append(f"(TRIM(COALESCE({p}whatsapp_url, '')) != '' OR (UPPER(COALESCE({p}country_code, '')) = 'IN' AND TRIM(COALESCE({p}clean_phone, {p}phone, '')) != ''))")
    elif channel == "form":
        clauses.append(f"TRIM(COALESCE({p}form_url, '')) != ''")
    if search.strip():
        like = f"%{search.strip()}%"
        clauses.append(f"({p}business_name LIKE ? OR {p}city LIKE ? OR {p}niche LIKE ? OR {p}clean_domain LIKE ?)")
        params.extend([like, like, like, like])


def _query_lane_counts(db_path: str, country: str = "ALL", industry: str = "ALL") -> Dict[str, int]:
    counts: Dict[str, int] = {k: 0 for k, _, _ in VALID_LANES}
    clauses, params = ["1=1"], []
    _append_common_filters(clauses, params, country=country, industry=industry)
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT COALESCE(NULLIF(TRIM(lead_lane), ''), 'unclassified') AS lane, COUNT(*) AS cnt FROM leads WHERE {' AND '.join(clauses)} GROUP BY lane",
            params,
        ).fetchall()
        total = 0
        for r in rows:
            lane, cnt = str(r["lane"]), int(r["cnt"] or 0)
            total += cnt
            if lane in counts:
                counts[lane] = cnt
        counts["all"] = total
    finally:
        conn.close()
    return counts


def _query_status_counts(db_path: str, country: str = "ALL") -> Dict[str, int]:
    counts: Dict[str, int] = {k: 0 for k, _ in STATUS_TABS}
    clauses, params = ["1=1"], []
    _append_common_filters(clauses, params, country=country)
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT LOWER(COALESCE(NULLIF(TRIM(status), ''), 'new')) AS st, COUNT(*) AS cnt FROM leads WHERE {' AND '.join(clauses)} GROUP BY st",
            params,
        ).fetchall()
        total = 0
        for r in rows:
            st, cnt = str(r["st"]), int(r["cnt"] or 0)
            total += cnt
            if st in counts:
                counts[st] = cnt
        counts["all"] = total
    finally:
        conn.close()
    return counts


def _query_done_today(db_path: str) -> int:
    conn = database.get_connection(db_path)
    try:
        row = conn.execute("SELECT COUNT(DISTINCT lead_id) AS cnt FROM outreach_log WHERE date(sent_at) = date('now')").fetchone()
        return int(row["cnt"] or 0) if row else 0
    finally:
        conn.close()


def _query_daily_email_counts(db_path: str) -> Dict[str, int]:
    conn = database.get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT LOWER(COALESCE(sender_account, '')) AS sa, COUNT(*) AS cnt FROM outreach_log WHERE channel = 'email' AND outcome = 'sent' AND date(sent_at) = date('now') GROUP BY sa"
        ).fetchall()
        return {str(r["sa"]): int(r["cnt"] or 0) for r in rows if r["sa"]}
    finally:
        conn.close()


def _hydrate_lead_row(row: Dict[str, Any], channels_map: Dict[int, List[Dict[str, Any]]], cfg: Dict[str, Any]) -> Dict[str, Any]:
    lead = dict(row)
    lid = int(lead["id"])
    lead["audit_data"] = _short_json(lead.get("audit_json"))
    lead["score_breakdown"] = _short_json(lead.get("v4_score_breakdown_json"))
    lead["visual_data"] = _short_json(lead.get("visual_breakdown_json"))
    lead["pitches"] = _short_json(lead.get("ai_pitches_json"))
    lead["faults"] = []
    try:
        raw_f = json.loads(lead.get("business_faults_json") or "[]")
        if isinstance(raw_f, list):
            lead["faults"] = [str(x) for x in raw_f if x]
    except Exception:
        pass
    lead["outreach_events"] = channels_map.get(lid, [])
    lead["contact_emails"] = email_sender.collect_lead_emails(lead)
    lead["best_email"] = lead["contact_emails"][0] if lead["contact_emails"] else ""
    lead["wa_digits"] = _wa_digits(lead.get("whatsapp_url") or lead.get("clean_phone") or lead.get("phone"))
    lead["safe_website_url"] = _external_url(lead.get("website_url"))
    lead["safe_maps_url"] = _external_url(lead.get("maps_url"))
    lead["safe_form_url"] = _external_url(lead.get("form_url"))
    lead["eligibility"] = auditor_gate0.is_contact_eligible(lead, cfg)
    return lead


def _run_paginated_leads(
    db_path: str, cfg: Dict[str, Any], where_sql: str, params: List[Any], order_sql: str, page: int, per_page: int
) -> Dict[str, Any]:
    conn = database.get_connection(db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM leads WHERE {where_sql}", params).fetchone()[0] or 0)
        total_pages = max(1, (total + per_page - 1) // per_page)
        eff_page = max(1, min(page, total_pages))
        offset = (eff_page - 1) * per_page
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM leads WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                [*params, per_page, offset],
            ).fetchall()
        ]
        ch_map = database.get_contacted_channels_map(conn.cursor(), [int(r["id"]) for r in rows]) if rows else {}
    finally:
        conn.close()
    return {
        "leads": [_hydrate_lead_row(r, ch_map, cfg) for r in rows],
        "total": total,
        "page": eff_page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def _query_queue_leads(
    db_path: str, cfg: Dict[str, Any], *, lane: str = "all", country: str = "ALL", industry: str = "ALL",
    channel: str = "all", top_n: str = "all", search: str = "", page: int = 1, per_page: int = 24,
) -> Dict[str, Any]:
    clauses = ["COALESCE(status, 'new') NOT IN ('skipped', 'contacted', 'archived')"]
    params: List[Any] = []
    if lane and lane != "all":
        clauses.append("lead_lane = ?")
        params.append(lane)
    else:
        clauses.append("COALESCE(lead_lane, '') NOT IN ('lane_skip_modern_or_locked', 'lane_quarantine_blocked')")
    _append_common_filters(clauses, params, country=country, industry=industry, channel=channel, top_n=top_n, search=search)
    order_sql = "COALESCE(is_top10_selected, 0) DESC, COALESCE(deal_opportunity_score, priority_score, 0) DESC, COALESCE(review_count, 0) DESC, id ASC"
    return _run_paginated_leads(db_path, cfg, " AND ".join(clauses), params, order_sql, page, per_page)


def _query_leads_directory(
    db_path: str, cfg: Dict[str, Any], *, search: str = "", lane: str = "all", country: str = "ALL",
    industry: str = "ALL", channel: str = "all", top_n: str = "all", status: str = "all", page: int = 1, per_page: int = 50,
) -> Dict[str, Any]:
    clauses, params = ["1=1"], []
    if lane and lane != "all":
        clauses.append("lead_lane = ?")
        params.append(lane)
    if status and status != "all":
        clauses.append("LOWER(COALESCE(NULLIF(TRIM(status), ''), 'new')) = ?")
        params.append(status.lower())
    _append_common_filters(clauses, params, country=country, industry=industry, channel=channel, top_n=top_n, search=search)
    order_sql = "COALESCE(deal_opportunity_score, priority_score, 0) DESC, id DESC"
    return _run_paginated_leads(db_path, cfg, " AND ".join(clauses), params, order_sql, page, per_page)


def _query_contacted_directory(
    db_path: str, cfg: Dict[str, Any], *, search: str = "", channel: str = "all", country: str = "ALL", page: int = 1, per_page: int = 50,
) -> Dict[str, Any]:
    join_latest = "LEFT JOIN outreach_log o ON o.id = (SELECT o2.id FROM outreach_log o2 WHERE o2.lead_id = l.id ORDER BY o2.sent_at DESC, o2.id DESC LIMIT 1)"
    clauses, params = ["l.status = 'contacted'"], []
    if country and country != "ALL":
        clauses.append("UPPER(COALESCE(l.country_code, '')) = ?")
        params.append(country.upper())
    if channel and channel.lower() != "all":
        clauses.append("EXISTS (SELECT 1 FROM outreach_log oc WHERE oc.lead_id = l.id AND LOWER(oc.channel) = ?)")
        params.append(channel.lower())
    if raw_s := search.strip():
        like = f"%{raw_s}%"
        id_sql = "l.id = ? OR " if raw_s.lstrip("#").isdigit() else ""
        if id_sql:
            params.append(int(raw_s.lstrip("#")))
        clauses.append(f"({id_sql}l.business_name LIKE ? OR l.city LIKE ? OR l.clean_domain LIKE ? OR l.phone LIKE ? OR l.dm_name LIKE ? OR o.notes LIKE ?)")
        params.extend([like] * 6)

    where_sql = " AND ".join(clauses)
    conn = database.get_connection(db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM leads l {join_latest} WHERE {where_sql}", params).fetchone()[0] or 0)
        total_pages = max(1, (total + per_page - 1) // per_page)
        eff_page = max(1, min(page, total_pages))
        offset = (eff_page - 1) * per_page
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT l.*, COALESCE(o.channel, 'unknown') AS last_channel, COALESCE(o.sent_at, l.updated_at) AS contacted_at, "
                f"o.notes AS contact_notes, o.outcome AS contact_outcome "
                f"FROM leads l {join_latest} WHERE {where_sql} ORDER BY contacted_at DESC, l.updated_at DESC LIMIT ? OFFSET ?",
                [*params, per_page, offset],
            ).fetchall()
        ]
        ch_map = database.get_contacted_channels_map(conn.cursor(), [int(r["id"]) for r in rows]) if rows else {}
    finally:
        conn.close()

    hydrated = []
    for r in rows:
        item = _hydrate_lead_row(r, ch_map, cfg)
        if not item["outreach_events"] and r.get("last_channel") and r["last_channel"] != "unknown":
            item["outreach_events"] = [{"channel": str(r["last_channel"]).lower(), "last_sent_at": r.get("contacted_at"), "touch_count": 1, "has_replied": False}]
        hydrated.append(item)
    return {"leads": hydrated, "total": total, "page": eff_page, "per_page": per_page, "total_pages": total_pages}


def _update_deal_cols(db_path: str, lead_id: int, *, deal_stage: Optional[str] = None, deal_value: Optional[float] = None) -> None:
    sets, params = ["updated_at = CURRENT_TIMESTAMP"], []
    if deal_stage is not None:
        sets.append("deal_stage = ?")
        params.append(deal_stage)
    if deal_value is not None:
        sets.append("deal_value = ?")
        params.append(deal_value)
    if len(sets) == 1:
        return
    params.append(lead_id)
    conn = database.get_connection(db_path)
    try:
        with conn:
            conn.execute(f"UPDATE leads SET {', '.join(sets)} WHERE id = ?", params)
    finally:
        conn.close()


def _delete_outreach_entry(db_path: str, lead_id: int, log_id: int) -> bool:
    conn = database.get_connection(db_path)
    try:
        with conn:
            return conn.execute("DELETE FROM outreach_log WHERE id = ? AND lead_id = ?", (log_id, lead_id)).rowcount > 0
    finally:
        conn.close()


def _load_hydrated_lead(db_path: str, lead_id: int, cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    raw = database.get_lead_by_id(lead_id, db_path=db_path)
    if not raw:
        raise HTTPException(status_code=404, detail=f"Lead #{lead_id} not found.")
    conn = database.get_connection(db_path)
    try:
        ch_map = database.get_contacted_channels_map(conn.cursor(), [lead_id])
    finally:
        conn.close()
    return _hydrate_lead_row(raw, ch_map, cfg), database.get_lead_outreach_history(lead_id, db_path=db_path)


def _resolve_screenshot_path(ws: Dict[str, Any], raw_rel: Optional[str]) -> Optional[Path]:
    text = str(raw_rel or "").strip()
    if not text:
        return None
    shot_root, data_root = Path(ws["screenshot_dir"]).resolve(), (PROJECT_ROOT / "data").resolve()
    cand = Path(text)
    if not cand.is_absolute():
        in_ws = (shot_root / cand.name).resolve()
        cand = in_ws if in_ws.is_file() else (PROJECT_ROOT / cand).resolve()
    else:
        cand = cand.resolve()
    try:
        return cand if (cand.is_relative_to(shot_root) or cand.is_relative_to(data_root)) and cand.is_file() else None
    except ValueError:
        return None


def _ai_controls(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out_cfg = v4_outreach.get_v4_outreach_cfg(cfg)
    keys = v4_outreach.load_gemini_api_keys(cfg)
    return {"models": list(out_cfg.get("models") or []), "key_options": [{"slot": f"key_{i + 1}", "label": f"Key {i + 1} (...{k[-4:]})"} for i, k in enumerate(keys)]}


def _resolve_followup_event_name(raw_event: str, current_stage: int) -> str:
    ev = re.sub(r"[\s\-]+", "_", str(raw_event or "").strip().lower()).strip("_")
    if ev in ("sent", "followup_sent"):
        return "followup_1_sent" if int(current_stage or 0) == 0 else "followup_2_sent"
    if ev in ("stop", "opt_out", "optout"):
        return "opted_out"
    return ev


def _base_context(
    request: Request, cfg: Dict[str, Any], ws: Dict[str, Any],
    *, active_nav: str = "queue", lane: str = "all", country: str = "ALL", industry: str = "ALL",
) -> Dict[str, Any]:
    db_path = _ensure_ws_db(ws)
    all_ws = workspaces.list_workspaces(cfg, include_temp=True)
    lane_counts = _query_lane_counts(db_path, country=country, industry=industry)
    due_today = v4_operations.count_followups_due_today(db_path=db_path, config=cfg)
    done_today = _query_done_today(db_path)
    return {
        "active_nav": active_nav,
        "ws": ws,
        "workspaces": all_ws,
        "lane": lane,
        "lanes": VALID_LANES,
        "lane_counts": lane_counts,
        "country": country,
        "industry": industry,
        "industries": workspaces.get_enabled_industries(cfg),
        "due_today_count": due_today,
        "done_today": done_today,
        "daily_goal": DAILY_GOAL_TARGET,
        "goal_pct": min(100, int((done_today / max(1, DAILY_GOAL_TARGET)) * 100)),
        "ai_controls": _ai_controls(cfg),
        "deal_stages": VALID_DEAL_STAGES,
    }


def _card_context(
    cfg: Dict[str, Any], active_ws: Dict[str, Any], lead_id: int,
    *, card_context: str = "overlay", flash_msg: Optional[str] = None, flash_err: Optional[str] = None,
) -> Dict[str, Any]:
    lead, history = _load_hydrated_lead(active_ws["db_path"], lead_id, cfg)
    return {
        "lead": lead, "history": history, "ws": active_ws, "ai_controls": _ai_controls(cfg),
        "deal_stages": VALID_DEAL_STAGES, "card_context": card_context, "flash_msg": flash_msg, "flash_err": flash_err,
    }


# ---------------------------------------------------------------------------
# FastAPI App + Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    cfg = _load_cfg()
    email_sender.load_local_env()
    try:
        _ensure_ws_db(workspaces.resolve_workspace(os.environ.get("LEAD_PIPELINE_WORKSPACE") or "normal", cfg))
    except Exception:
        pass
    yield


app = FastAPI(title="Lead Pipeline v4 Dashboard", lifespan=lifespan)
STATIC_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["external_url"] = _external_url
templates.env.filters["wa_digits"] = _wa_digits


def _render(request: Request, name: str, context: Dict[str, Any], *, status_code: int = 200, headers: Optional[Dict[str, str]] = None) -> HTMLResponse:
    return templates.TemplateResponse(request, name, context, status_code=status_code, headers=headers)


# ---------------------------------------------------------------------------
# Health & Workspace Routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health(request: Request, ws: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    stats = database.get_pipeline_stats(db_path=_ensure_ws_db(active_ws))
    return {"ok": True, "status": "ok", "workspace": active_ws["id"], "wal": True, "total_leads": stats.get("total", 0)}


@app.get("/api/health")
@app.get("/api/v4/health")
async def api_health(request: Request, ws: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    report = v4_preflight.run_v4_preflight(cfg, db_path=_ensure_ws_db(active_ws))
    return {"ok": bool(report.get("ok")), "workspace": active_ws["id"], "preflight": report}


@app.post("/workspace/switch")
async def switch_workspace(request: Request, workspace_id: str = Form(...), next_url: str = Form("/")):
    cfg = _load_cfg()
    resolved = workspaces.resolve_workspace(workspace_id.strip(), cfg)
    _ensure_ws_db(resolved)
    target = next_url if next_url.startswith("/") else "/"
    if request.headers.get("HX-Request"):
        return _hx_redirect(target, ws_cookie=resolved["id"])
    resp = RedirectResponse(target, status_code=303)
    resp.set_cookie("active_workspace", resolved["id"], httponly=True, samesite="lax")
    return resp


@app.post("/workspace/save-temp")
async def save_temp_workspace(request: Request, new_name: str = Form(...), workspace_id: Optional[str] = Form(None)):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, workspace_id)
    try:
        saved = workspaces.save_temp_sandbox(active_ws["id"], new_name.strip(), cfg)
    except (ValueError, FileExistsError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    target = f"/?ws={urllib.parse.quote(saved['id'])}"
    if request.headers.get("HX-Request"):
        return _hx_redirect(target, ws_cookie=saved["id"])
    resp = RedirectResponse(target, status_code=303)
    resp.set_cookie("active_workspace", saved["id"], httponly=True, samesite="lax")
    return resp


@app.post("/workspace/merge-to-normal")
async def merge_to_normal(request: Request, workspace_id: Optional[str] = Form(None)):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, workspace_id)
    try:
        summary = workspaces.merge_workspace_into_normal(active_ws["id"], cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if request.headers.get("HX-Request"):
        return _hx_redirect("/?ws=normal", ws_cookie="normal")
    return JSONResponse({"ok": True, "summary": summary})


def _erase_page_extra(cfg: Dict[str, Any], ws_list: List[Dict[str, Any]]) -> Dict[str, Any]:
    erase_env = str(workspaces.get_workspaces_cfg(cfg).get("erase_password_env") or "DB_ERASE_PASSWORD").strip()
    ws_counts: Dict[str, int] = {}
    for item in ws_list:
        cnt = 0
        if os.path.isfile(item["db_path"]):
            try:
                conn = database.get_connection(item["db_path"])
                try:
                    cnt = int(conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] or 0)
                finally:
                    conn.close()
            except Exception:
                cnt = 0
        ws_counts[item["id"]] = cnt
    return {
        "erase_env": erase_env,
        "erase_pw_configured": bool(os.environ.get(erase_env, "").strip()),
        "ws_counts": ws_counts,
    }


@app.get("/workspace/erase", response_class=HTMLResponse)
async def erase_workspace_page(request: Request, ws: Optional[str] = None, msg: Optional[str] = None, err: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    ctx = _base_context(request, cfg, active_ws, active_nav="erase")
    ctx.update(_erase_page_extra(cfg, ctx["workspaces"]))
    ctx.update({"flash_msg": msg, "flash_err": err})
    return _render(request, "workspace_erase.html", ctx)


@app.post("/workspace/erase")
async def erase_workspace_submit(
    request: Request,
    workspace_id: str = Form(...),
    password: str = Form(...),
    confirmation_text: str = Form(...),
    create_backup: Optional[str] = Form(None),
):
    cfg = _load_cfg()
    target_id = workspace_id.strip()
    active_ws = _resolve_req_ws(request, cfg, target_id)
    do_backup: Optional[bool] = None if create_backup is None else (create_backup in ("1", "true", "on", "yes"))
    try:
        res = workspaces.erase_workspace_database(target_id, password, confirmation_text, cfg, create_backup=do_backup)
    except Exception as exc:
        ctx = _base_context(request, cfg, active_ws, active_nav="erase")
        ctx.update(_erase_page_extra(cfg, ctx["workspaces"]))
        ctx.update({"flash_msg": None, "flash_err": str(exc)})
        return _render(request, "workspace_erase.html", ctx, status_code=400)

    if not res.get("erased"):
        reason = str(res.get("error") or "erase_refused")
        code = 403 if reason in ("invalid_password", "erase_password_not_configured", "password_required") else 400
        hint = f" (Expected: {res['expected_confirmation']})" if res.get("expected_confirmation") else ""
        ctx = _base_context(request, cfg, active_ws, active_nav="erase")
        ctx.update(_erase_page_extra(cfg, ctx["workspaces"]))
        ctx.update({"flash_msg": None, "flash_err": f"Erase blocked ({reason}){hint}."})
        return _render(request, "workspace_erase.html", ctx, status_code=code)

    msg = urllib.parse.quote(f"Erased workspace '{res['workspace_id']}' cleanly.")
    return RedirectResponse(f"/workspace/erase?ws={urllib.parse.quote(active_ws['id'])}&msg={msg}", status_code=303)


# ---------------------------------------------------------------------------
# Main Page Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def queue_page(
    request: Request, ws: Optional[str] = None, lane: str = "all", country: str = "ALL",
    industry: str = "ALL", channel: str = "all", top_n: str = "all", q: str = "", page: int = Query(1, ge=1),
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    ctx = _base_context(request, cfg, active_ws, active_nav="queue", lane=lane, country=country, industry=industry)
    queue_data = _query_queue_leads(
        active_ws["db_path"], cfg, lane=lane, country=country, industry=industry, channel=channel, top_n=top_n, search=q, page=page
    )
    ctx.update({"leads": queue_data["leads"], "pagination": queue_data, "channel": channel, "top_n": top_n, "q": q})
    if request.headers.get("HX-Target") == "queue-results":
        return _render(request, "partials/_queue_results.html", ctx)
    return _render(request, "queue.html", ctx)


@app.get("/followups", response_class=HTMLResponse)
async def followups_page(
    request: Request, ws: Optional[str] = None, country: str = "ALL", channel: str = "all",
    page: int = Query(1, ge=1), followup_notice: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    ctx = _base_context(request, cfg, active_ws, active_nav="followups", country=country)
    due_all = v4_operations.get_followups_due_today(db_path=active_ws["db_path"], config=cfg)
    if country != "ALL":
        due_all = [d for d in due_all if str(d.get("country_code") or "").upper() == country.upper()]

    channel_counts: Dict[str, int] = {"all": len(due_all), "email": 0, "whatsapp": 0, "facebook": 0, "linkedin": 0, "other": 0}
    filtered: List[Dict[str, Any]] = []
    req_ch = channel.strip().lower() or "all"
    for item in due_all:
        ch_low = str(item.get("followup_channel") or "other").strip().lower()
        bucket = ch_low if ch_low in _MAJOR_FU_CHANNELS else "other"
        channel_counts[bucket] += 1
        if req_ch == "all" or req_ch == bucket or req_ch == ch_low:
            filtered.append(item)

    per_page = 24
    total = len(filtered)
    total_pages = max(1, (total + per_page - 1) // per_page)
    eff_page = max(1, min(page, total_pages))
    page_slice = filtered[(eff_page - 1) * per_page : eff_page * per_page]

    hydrated_due: List[Dict[str, Any]] = []
    if page_slice:
        conn = database.get_connection(active_ws["db_path"])
        try:
            ch_map = database.get_contacted_channels_map(conn.cursor(), [int(r["id"]) for r in page_slice])
        finally:
            conn.close()
        for r in page_slice:
            item = _hydrate_lead_row(r, ch_map, cfg)
            item["due_followup_number"] = r.get("due_followup_number", 1)
            item["recommended_outreach_tab"] = r.get("recommended_outreach_tab", "followup1")
            item["outreach_history"] = database.get_lead_outreach_history(int(r["id"]), db_path=active_ws["db_path"])
            hydrated_due.append(item)

    ctx.update({
        "due_leads": hydrated_due,
        "total_due": total,
        "today_iso": date.today().isoformat(),
        "channel": req_ch,
        "channel_counts": channel_counts,
        "followup_notice": followup_notice,
        "card_context": "followup",
        "pagination": {"total": total, "page": eff_page, "per_page": per_page, "total_pages": total_pages},
    })
    return _render(request, "followups.html", ctx)


@app.get("/contacted", response_class=HTMLResponse)
async def contacted_page(
    request: Request, ws: Optional[str] = None, country: str = "ALL", q: str = "", channel: str = "all",
    view: str = "table", page: int = Query(1, ge=1),
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    ctx = _base_context(request, cfg, active_ws, active_nav="contacted", country=country)
    data = _query_contacted_directory(active_ws["db_path"], cfg, search=q, channel=channel, country=country, page=page, per_page=50)
    stats = database.get_contacted_stats(db_path=active_ws["db_path"], cfg=cfg)
    ctx.update({
        "contacted_leads": data["leads"],
        "pagination": data,
        "total": data["total"],
        "q": q,
        "channel": channel.lower(),
        "view": view if view in ("table", "grid") else "table",
        "stats": stats,
    })
    return _render(request, "contacted.html", ctx)


@app.get("/leads", response_class=HTMLResponse)
async def leads_directory_page(
    request: Request, ws: Optional[str] = None, q: str = "", lane: str = "all", country: str = "ALL",
    industry: str = "ALL", channel: str = "all", top_n: str = "all", status: str = "all", view: str = "table",
    page: int = Query(1, ge=1),
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    ctx = _base_context(request, cfg, active_ws, active_nav="leads", lane=lane, country=country, industry=industry)
    data = _query_leads_directory(
        active_ws["db_path"], cfg, search=q, lane=lane, country=country, industry=industry,
        channel=channel, top_n=top_n, status=status, page=page, per_page=50,
    )
    ctx.update({
        "leads": data["leads"],
        "pagination": data,
        "q": q,
        "channel": channel,
        "top_n": top_n,
        "status": status,
        "status_tabs": STATUS_TABS,
        "status_counts": _query_status_counts(active_ws["db_path"], country=country),
        "view": view if view in ("table", "grid") else "table",
    })
    return _render(request, "leads_table.html", ctx)


@app.get("/analytics", response_class=HTMLResponse)
async def analytics_page(request: Request, ws: Optional[str] = None, days: Optional[int] = None, country: str = "ALL"):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    ctx = _base_context(request, cfg, active_ws, active_nav="analytics", country=country)
    reg = workspaces.get_industries_registry(cfg)
    ctx["analytics"] = v4_operations.compute_v4_analytics(db_path=active_ws["db_path"], days=days, config=cfg)
    ctx["days"] = days
    ctx["industry_labels"] = {k: (v.get("label") or k) for k, v in reg.items()}
    ctx["industry_countries"] = {k: (v.get("country_code") or "") for k, v in reg.items()}
    return _render(request, "analytics.html", ctx)


# ---------------------------------------------------------------------------
# JSON Telemetry & Screenshot Media
# ---------------------------------------------------------------------------

@app.get("/api/v4/lanes")
async def api_v4_lanes(request: Request, ws: Optional[str] = None, country: str = "ALL", industry: str = "ALL"):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    return {
        "ok": True,
        "workspace": active_ws["id"],
        "lanes": _query_lane_counts(db_path, country=country, industry=industry),
        "due_today": v4_operations.count_followups_due_today(db_path=db_path, config=cfg),
    }


@app.get("/partials/sidebar-lanes", response_class=HTMLResponse)
async def sidebar_lanes_partial(request: Request, ws: Optional[str] = None, lane: str = "all", country: str = "ALL", industry: str = "ALL"):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    return _render(request, "partials/_sidebar_lanes.html", _base_context(request, cfg, active_ws, lane=lane, country=country, industry=industry))


@app.get("/api/v4/analytics")
async def api_v4_analytics(request: Request, ws: Optional[str] = None, days: Optional[int] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    return {"ok": True, "workspace": active_ws["id"], "analytics": v4_operations.compute_v4_analytics(db_path=_ensure_ws_db(active_ws), days=days, config=cfg)}


@app.get("/api/v4/followups/today")
async def api_v4_followups_today(request: Request, ws: Optional[str] = None, channel: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    items = v4_operations.get_followups_due_today(db_path=_ensure_ws_db(active_ws), channel=channel, config=cfg)
    return {"ok": True, "workspace": active_ws["id"], "count": len(items), "leads": items}


@app.get("/leads/{lead_id}/screenshot")
async def serve_mobile_screenshot(lead_id: int, request: Request, ws: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    lead = database.get_lead_by_id(lead_id, db_path=_ensure_ws_db(active_ws))
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found.")
    path = _resolve_screenshot_path(active_ws, lead.get("screenshot_path"))
    if not path:
        raise HTTPException(status_code=404, detail="Screenshot not available.")
    return FileResponse(path)


@app.get("/leads/{lead_id}/desktop-screenshot")
async def serve_desktop_screenshot(lead_id: int, request: Request, ws: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    lead = database.get_lead_by_id(lead_id, db_path=_ensure_ws_db(active_ws))
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found.")
    path = _resolve_screenshot_path(active_ws, lead.get("desktop_screenshot_path"))
    if not path:
        raise HTTPException(status_code=404, detail="Desktop screenshot not available.")
    return FileResponse(path)


# ---------------------------------------------------------------------------
# Lead Card, Editing, Re-Audit & Triage Routes (HTMX)
# ---------------------------------------------------------------------------

@app.get("/api/leads/{lead_id}/card", response_class=HTMLResponse)
@app.get("/leads/{lead_id}/card", response_class=HTMLResponse)
async def get_lead_card(lead_id: int, request: Request, ws: Optional[str] = None, context: str = "overlay"):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    _ensure_ws_db(active_ws)
    return _render(request, "partials/lead_card.html", _card_context(cfg, active_ws, lead_id, card_context=context))


@app.get("/leads/{lead_id}/edit", response_class=HTMLResponse)
async def get_lead_edit_form(lead_id: int, request: Request, ws: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    lead, _ = _load_hydrated_lead(_ensure_ws_db(active_ws), lead_id, cfg)
    return _render(request, "partials/_lead_edit_form.html", {"lead": lead, "ws": active_ws})


@app.post("/leads/{lead_id}/update", response_class=HTMLResponse)
async def update_lead_details(lead_id: int, request: Request, ws: Optional[str] = None, context: str = "overlay"):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    existing = database.get_lead_by_id(lead_id, db_path=db_path)
    if not existing:
        raise HTTPException(status_code=404, detail="Lead not found.")

    form = await request.form()
    updates: Dict[str, Any] = {}
    if "business_name" in form:
        updates["business_name"] = v4_classifier.sanitize_text(form.get("business_name")) or existing.get("business_name")
    for k in ("dm_name", "dm_title", "manual_notes"):
        if k in form:
            updates[k] = v4_classifier.sanitize_text(form.get(k))
    for k in ("dm_email", "generic_email"):
        if k in form:
            updates[k] = v4_classifier.sanitize_email(form.get(k))
    for k in ("website_url", "whatsapp_url", "form_url", "facebook_url", "instagram_url", "linkedin_url"):
        if k in form:
            updates[k] = v4_classifier.sanitize_url(form.get(k))
    if "website_url" in updates:
        dom = urllib.parse.urlparse(updates["website_url"] or "").netloc.lower().removeprefix("www.")
        updates["clean_domain"] = dom or None
    if "phone" in form:
        raw_phone = str(form.get("phone") or "").strip()
        updates["phone"] = raw_phone or None
        clean_ph = v4_classifier.sanitize_phone(raw_phone)
        updates["clean_phone"] = clean_ph
        updates["line_type"] = auditor_gate0.classify_phone_line(clean_ph, db_path=db_path) if clean_ph else None

    database.update_lead_fields(lead_id, updates, db_path=db_path)
    return _render(request, "partials/lead_card.html", _card_context(cfg, active_ws, lead_id, card_context=context, flash_msg="Lead details updated."), headers={"HX-Trigger": "lanesUpdated"})


@app.post("/leads/{lead_id}/status", response_class=HTMLResponse)
async def update_lead_status_route(
    lead_id: int, request: Request, status: str = Form(...), status_reason: str = Form(""), deferred_until: str = Form(""), ws: Optional[str] = None, context: str = "overlay",
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    clean_status = status.strip().lower()
    fields: Dict[str, Any] = {"status": clean_status, "status_reason": status_reason.strip() or None}
    fields["deferred_until"] = deferred_until.strip() if deferred_until.strip() else (None if clean_status != "deferred" else None)
    database.update_lead_fields(lead_id, fields, db_path=db_path)
    return _render(request, "partials/lead_card.html", _card_context(cfg, active_ws, lead_id, card_context=context, flash_msg=f"Status updated to '{clean_status}'."), headers={"HX-Trigger": "lanesUpdated"})


@app.post("/api/leads/{lead_id}/action")
async def lead_action_route(
    lead_id: int, request: Request, action: str = Form(...), reason: str = Form(""),
    deferred_until: str = Form(""), context: str = Form("overlay"), ws: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    clean_act = action.strip().lower()
    status_map = {"contacted": "contacted", "skip": "skipped", "skipped": "skipped", "defer": "deferred", "deferred": "deferred", "new": "new", "replied": "replied", "disqualify": "disqualified", "disqualified": "disqualified"}
    clean_status = status_map.get(clean_act, clean_act)
    database.update_lead_fields(lead_id, {"status": clean_status, "status_reason": reason.strip() or None, "deferred_until": deferred_until.strip() or None}, db_path=db_path)
    if clean_status == "replied":
        v4_operations.record_lead_outreach_event(lead_id, "replied", config=cfg, db_path=db_path)
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": True, "lead_id": lead_id, "status": clean_status})
    return _render(request, "partials/lead_card.html", _card_context(cfg, active_ws, lead_id, card_context=context, flash_msg=f"Action applied ({clean_status})."), headers={"HX-Trigger": "lanesUpdated"})


@app.post("/leads/{lead_id}/reaudit", response_class=HTMLResponse)
async def reaudit_lead_route(lead_id: int, request: Request, ws: Optional[str] = None, context: str = "overlay"):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    res = await asyncio.to_thread(
        auditor.reaudit_single_lead, lead_id, cfg=cfg, db_path=_ensure_ws_db(active_ws),
        screenshots_dir=active_ws["screenshot_dir"], include_visual_breakdown=True, bypass_visual_gate=True,
    )
    msg = "Re-audit complete." if res.get("ok") else None
    err = None if res.get("ok") else (res.get("error") or "Re-audit failed.")
    return _render(request, "partials/lead_card.html", _card_context(cfg, active_ws, lead_id, card_context=context, flash_msg=msg, flash_err=err), headers={"HX-Trigger": "lanesUpdated"})


# ---------------------------------------------------------------------------
# Outreach Pitch Generation, Editing & Email Sending
# ---------------------------------------------------------------------------

@app.post("/leads/{lead_id}/generate-pitch")
async def generate_pitch_route(
    lead_id: int, request: Request, preferred_model: str = Form(""), preferred_key_slot: str = Form("auto"),
    allow_modern_override: str = Form("0"), ws: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found.")

    res = await asyncio.to_thread(
        v4_outreach.generate_ai_pitches_for_lead, lead, cfg=cfg, preferred_model=preferred_model or None,
        preferred_key_slot=preferred_key_slot or None, allow_modern_override=allow_modern_override in ("1", "true", "on", "yes"), require_contact=False,
    )
    if res.get("ok") and res.get("pitches"):
        payload = {**res["pitches"], "model_used": res.get("model"), "key_slot": res.get("key_slot"), "source": res.get("source"), "generated_at": res.get("generated_at")}
        database.update_lead_ai_pitches(lead_id, json.dumps(payload), db_path=db_path)

    if "application/json" in (request.headers.get("accept") or "").lower():
        if not res.get("ok"):
            return JSONResponse({"ok": False, "error": res.get("error") or "Pitch blocked"}, status_code=400)
        return JSONResponse({"ok": True, "dm_text": (res.get("pitches") or {}).get("initial_dm_sms") or "", "model": res.get("model")})

    hydrated, _ = _load_hydrated_lead(db_path, lead_id, cfg)
    return _render(request, "partials/_pitch_tabs.html", {
        "lead": hydrated, "ws": active_ws, "ai_controls": _ai_controls(cfg),
        "pitch_msg": f"Generated via {res.get('model')}." if res.get("ok") else None,
        "pitch_err": None if res.get("ok") else res.get("error"),
        "can_override_modern": bool(res.get("can_override")),
    })


@app.post("/leads/{lead_id}/save-pitch", response_class=HTMLResponse)
async def save_pitch_route(
    lead_id: int, request: Request, subject: str = Form(""), body: str = Form(""), followup_1: str = Form(""),
    followup_2: str = Form(""), initial_dm_sms: str = Form(""), ws: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    lead = database.get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found.")

    pitches = _short_json(lead.get("ai_pitches_json"))
    email_obj = dict(pitches.get("initial_email") or {})
    if subject.strip():
        email_obj["subject"] = subject.strip()
        email_obj["subject_options"] = ([subject.strip()] + [o for o in (email_obj.get("subject_options") or []) if o != subject.strip()])[:3]
    if body.strip():
        email_obj["body"] = body.strip()
    pitches["initial_email"] = email_obj
    for k, v in (("followup_1", followup_1), ("followup_2", followup_2), ("initial_dm_sms", initial_dm_sms)):
        if v.strip():
            pitches[k] = v.strip()

    database.update_lead_ai_pitches(lead_id, json.dumps(pitches), db_path=db_path)
    hydrated, _ = _load_hydrated_lead(db_path, lead_id, cfg)
    return _render(request, "partials/_pitch_tabs.html", {"lead": hydrated, "ws": active_ws, "ai_controls": _ai_controls(cfg), "pitch_msg": "Saved custom pitch edits."})


@app.get("/leads/{lead_id}/email-modal", response_class=HTMLResponse)
async def get_email_modal(lead_id: int, request: Request, ws: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    lead, _ = _load_hydrated_lead(db_path, lead_id, cfg)
    sender_cfg = cfg.get("v3_email_sender") or {}
    pitches = lead.get("pitches") or {}
    initial_email = pitches.get("initial_email") or {}
    default_subject = str(initial_email.get("subject") or f"Quick website idea for {lead.get('business_name') or 'your team'}").strip()
    default_body = email_sender.append_email_signature(str(initial_email.get("body") or ""), str(sender_cfg.get("signature") or email_sender.DEFAULT_EMAIL_SIGNATURE))
    return _render(request, "partials/_email_confirm_modal.html", {
        "lead": lead, "ws": active_ws, "accounts": email_sender.load_smtp_accounts(cfg), "daily_counts": _query_daily_email_counts(db_path),
        "max_daily": int(sender_cfg.get("max_daily_sends_per_account", 40)), "default_subject": default_subject, "default_body": default_body,
        "subject_options": initial_email.get("subject_options") or ([default_subject] if default_subject else []),
        "max_attachments": int(sender_cfg.get("max_attachments", 3)), "max_total_mb": float(sender_cfg.get("max_total_attachment_mb", 10)),
    })


@app.post("/leads/{lead_id}/send-email", response_class=HTMLResponse)
async def send_email_route(
    lead_id: int, request: Request, to_email: str = Form(...), sender_email: str = Form(""), subject: str = Form(...),
    body: str = Form(...), allow_duplicate: str = Form("0"), files: List[UploadFile] = File(default=[]), ws: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    lead, _ = _load_hydrated_lead(db_path, lead_id, cfg)
    sender_cfg = cfg.get("v3_email_sender") or {}
    accounts, daily_counts = email_sender.load_smtp_accounts(cfg), _query_daily_email_counts(db_path)
    max_daily = int(sender_cfg.get("max_daily_sends_per_account", 40))

    def _modal_err(err_msg: str, dup_warn: bool = False) -> HTMLResponse:
        return _render(request, "partials/_email_confirm_modal.html", {
            "lead": lead, "ws": active_ws, "accounts": accounts, "daily_counts": daily_counts, "max_daily": max_daily,
            "default_subject": subject, "default_body": body, "selected_to": to_email, "selected_sender": sender_email,
            "subject_options": (lead.get("pitches") or {}).get("initial_email", {}).get("subject_options") or [],
            "modal_error": err_msg, "duplicate_cooldown": dup_warn,
            "max_attachments": int(sender_cfg.get("max_attachments", 3)), "max_total_mb": float(sender_cfg.get("max_total_attachment_mb", 10)),
        })

    if not active_ws.get("allow_live_send", True):
        return _modal_err("Sandbox workspace blocks live email delivery. Merge into Normal workspace to send.")
    try:
        clean_to = email_sender.validate_recipient_email(to_email, sender_cfg)
        account = email_sender.select_smtp_account_by_email(accounts, sender_email or None, daily_counts, max_daily)
        if not account:
            return _modal_err("No available SMTP sender account (missing credentials or daily cap reached).")
    except email_sender.EmailSendError as exc:
        return _modal_err(str(exc))

    attachments: List[Tuple[str, bytes, str]] = [(f.filename, await f.read(), f.content_type or "application/octet-stream") for f in (files or []) if f and f.filename]
    allow_dup = allow_duplicate in ("1", "true", "on", "yes")
    try:
        send_res = await asyncio.to_thread(
            email_sender.send_plain_text_email, account, clean_to, subject.strip(), body.strip(),
            timeout_seconds=int(sender_cfg.get("smtp_timeout_seconds", 20)), dry_run=bool(sender_cfg.get("dry_run", False)),
            attachments=attachments or None, max_attachments=int(sender_cfg.get("max_attachments", 3)),
            max_total_mb=float(sender_cfg.get("max_total_attachment_mb", 10.0)), lead_id=lead_id, db_path=db_path,
            cooldown_hours=int(sender_cfg.get("duplicate_cooldown_hours", 24)), allow_duplicate=allow_dup, config=cfg, lead=lead,
        )
    except email_sender.EmailSendError as exc:
        return _modal_err(str(exc))

    if not send_res.get("ok"):
        return _modal_err(send_res.get("error") or "Send failed.", dup_warn=bool(send_res.get("duplicate_cooldown")))

    database.log_outreach(
        lead_id=lead_id, channel="email", outcome="sent", message_sent=f"Subject: {subject.strip()}\n\n{send_res.get('signed_body') or body.strip()}",
        cfg=cfg, db_path=db_path, recipient_email=send_res.get("recipient_email"), sender_account=send_res.get("sender_email"),
        bypass_burst_dedup=allow_dup, sent_by=send_res.get("sent_by") or "local",
    )
    return _render(
        request, "partials/lead_card.html",
        _card_context(cfg, active_ws, lead_id, flash_msg=f"Email sent to {clean_to} via {send_res.get('sender_email')}."),
        headers={"HX-Trigger": "emailSent, lanesUpdated"},
    )


# ---------------------------------------------------------------------------
# Outreach Logging, Deal Lifecycle & Follow-Up Routes
# ---------------------------------------------------------------------------

@app.post("/leads/{lead_id}/log-outreach", response_class=HTMLResponse)
async def log_outreach_route(
    lead_id: int, request: Request, channel: str = Form(...), outcome: str = Form("sent"),
    message_sent: str = Form(""), notes: str = Form(""), ws: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    clean_ch, clean_out = channel.strip().lower(), outcome.strip().lower()
    database.log_outreach(lead_id=lead_id, channel=clean_ch, outcome=clean_out, message_sent=message_sent.strip() or None, notes=notes.strip() or None, cfg=cfg, db_path=db_path)
    if clean_out == "sent":
        v4_operations.record_lead_outreach_event(lead_id, "initial_outreach", channel=clean_ch, config=cfg, db_path=db_path)
    elif clean_out in ("replied", "booked"):
        v4_operations.record_lead_outreach_event(lead_id, "replied", channel=clean_ch, config=cfg, db_path=db_path)

    lead, history = _load_hydrated_lead(db_path, lead_id, cfg)
    return _render(request, "partials/_deal_lifecycle.html", {"lead": lead, "history": history, "ws": active_ws, "deal_stages": VALID_DEAL_STAGES, "deal_msg": f"Logged {clean_ch} ({clean_out})."}, headers={"HX-Trigger": "lanesUpdated"})


@app.delete("/leads/{lead_id}/outreach/{log_id}", response_class=HTMLResponse)
async def delete_outreach_log_route(lead_id: int, log_id: int, request: Request, ws: Optional[str] = None):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    _delete_outreach_entry(db_path, lead_id, log_id)
    lead, history = _load_hydrated_lead(db_path, lead_id, cfg)
    return _render(request, "partials/_deal_lifecycle.html", {"lead": lead, "history": history, "ws": active_ws, "deal_stages": VALID_DEAL_STAGES, "deal_msg": "Outreach entry removed."}, headers={"HX-Trigger": "lanesUpdated"})


@app.post("/leads/{lead_id}/deal-stage", response_class=HTMLResponse)
async def update_deal_stage_route(
    lead_id: int, request: Request, deal_stage: str = Form("none"), deal_value: str = Form(""), manual_notes: str = Form(""), ws: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    clean_stage = deal_stage.strip().lower()
    if clean_stage not in VALID_DEAL_STAGES:
        clean_stage = "none"
    parsed_val: Optional[float] = None
    if deal_value.strip():
        try:
            parsed_val = max(0.0, float(deal_value.strip().replace(",", "").replace("$", "")))
        except ValueError:
            parsed_val = None
    _update_deal_cols(db_path, lead_id, deal_stage=clean_stage, deal_value=parsed_val)
    database.update_lead_fields(lead_id, {"manual_notes": manual_notes.strip() or None}, db_path=db_path)
    if clean_stage in ("replied", "interested", "call_booked", "won"):
        v4_operations.record_lead_outreach_event(lead_id, "replied", config=cfg, db_path=db_path)
    elif clean_stage == "lost":
        v4_operations.record_lead_outreach_event(lead_id, "opted_out", config=cfg, db_path=db_path)

    lead, history = _load_hydrated_lead(db_path, lead_id, cfg)
    return _render(request, "partials/_deal_lifecycle.html", {"lead": lead, "history": history, "ws": active_ws, "deal_stages": VALID_DEAL_STAGES, "deal_msg": f"Deal stage saved ({clean_stage})."}, headers={"HX-Trigger": "lanesUpdated"})


@app.post("/leads/{lead_id}/followup-event", response_class=HTMLResponse)
@app.post("/leads/{lead_id}/followup", response_class=HTMLResponse)
async def update_followup_event_route(
    lead_id: int, request: Request, event: Optional[str] = Form(None), action: Optional[str] = Form(None),
    channel: str = Form(""), context: str = Form("deal"), ws: Optional[str] = None,
):
    cfg = _load_cfg()
    active_ws = _resolve_req_ws(request, cfg, ws)
    db_path = _ensure_ws_db(active_ws)
    existing = database.get_lead_by_id(lead_id, db_path=db_path)
    if not existing:
        raise HTTPException(status_code=404, detail="Lead not found.")

    resolved_ev = _resolve_followup_event_name(event or action or "opted_out", int(existing.get("followup_stage") or 0))
    eff_ch = channel.strip().lower() or str(existing.get("followup_channel") or "email").strip().lower()
    v4_operations.record_lead_outreach_event(lead_id, resolved_ev, channel=eff_ch, config=cfg, db_path=db_path)
    if resolved_ev in ("followup_1_sent", "followup_2_sent"):
        database.log_outreach(lead_id=lead_id, channel=eff_ch, outcome="sent", notes=f"Follow-up ({resolved_ev})", cfg=cfg, db_path=db_path)
    elif resolved_ev in ("replied", "bounced", "opted_out", "disqualified"):
        database.update_lead_fields(lead_id, {"status": resolved_ev}, db_path=db_path)

    if context == "followup":
        label = existing.get("business_name") or f"Lead #{lead_id}"
        return HTMLResponse(
            f'<div class="alert alert-ok" style="margin:0;">Recorded <strong>{resolved_ev.replace("_", " ")}</strong> for {label}.</div>',
            headers={"HX-Trigger": "lanesUpdated"},
        )
    lead, history = _load_hydrated_lead(db_path, lead_id, cfg)
    return _render(request, "partials/_deal_lifecycle.html", {"lead": lead, "history": history, "ws": active_ws, "deal_stages": VALID_DEAL_STAGES, "deal_msg": f"Follow-up updated ({resolved_ev})."}, headers={"HX-Trigger": "lanesUpdated"})


if __name__ == "__main__":
    _cfg = _load_cfg()
    mu = _cfg.get("multi_user") or {}
    uvicorn.run("dashboard:app", host=os.environ.get("DASHBOARD_HOST") or str(mu.get("host") or "127.0.0.1"), port=int(os.environ.get("DASHBOARD_PORT") or mu.get("port") or 8000), reload=False)
