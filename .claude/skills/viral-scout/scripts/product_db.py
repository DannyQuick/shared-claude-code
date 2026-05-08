#!/usr/bin/env python3
"""Client for the KikoProduct Supabase (oybjimermmfkhbgcisur).

Writes scouting data to the product DB where the auto-trigger chain fires:
  scouting_runs.status='completed' -> Edge Function -> POST /api/pipeline/process-run -> Gemini worker
"""
from datetime import datetime, timezone

import requests
from config import PRODUCT_SUPABASE_URL, PRODUCT_SUPABASE_HEADERS
import r2_storage

TABLE_PROJECTS = f"{PRODUCT_SUPABASE_URL}/rest/v1/scouting_projects"
TABLE_RUNS = f"{PRODUCT_SUPABASE_URL}/rest/v1/scouting_runs"
TABLE_RESULTS = f"{PRODUCT_SUPABASE_URL}/rest/v1/scouting_results"


def get_project(slug):
    """Get a scouting project by slug."""
    resp = requests.get(
        TABLE_PROJECTS,
        headers=PRODUCT_SUPABASE_HEADERS,
        params={"slug": f"eq.{slug}", "limit": "1"},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def get_or_create_project(slug, name=None, brand_brief=None, platforms=None):
    """Get project by slug, create if not found."""
    project = get_project(slug)
    if project:
        return project

    resp = requests.post(
        TABLE_PROJECTS,
        headers={**PRODUCT_SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={
            "name": name or slug,
            "slug": slug,
            "brand_brief": brand_brief or {},
            "platforms": platforms or ["instagram"],
            "is_active": True,
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def get_existing_run(project_id, keyword, week_id):
    """Check if a run already exists for this project+keyword+week.

    Also checks for pending runs with null week_id (pre-created runs).
    """
    # First check for runs matching this week
    resp = requests.get(
        TABLE_RUNS,
        headers=PRODUCT_SUPABASE_HEADERS,
        params={
            "project_id": f"eq.{project_id}",
            "keyword": f"eq.{keyword}",
            "week_id": f"eq.{week_id}",
            "order": "created_at.desc",
            "limit": "1",
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    if rows:
        return rows[0]

    # Fallback: check for pending runs with null week_id (pre-created)
    resp = requests.get(
        TABLE_RUNS,
        headers=PRODUCT_SUPABASE_HEADERS,
        params={
            "project_id": f"eq.{project_id}",
            "keyword": f"eq.{keyword}",
            "status": "eq.pending",
            "week_id": "is.null",
            "order": "created_at.desc",
            "limit": "1",
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def create_scouting_run(project_id, platform, keyword, week_id):
    """Create a new scouting run with status='running'."""
    resp = requests.post(
        TABLE_RUNS,
        headers={**PRODUCT_SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={
            "project_id": project_id,
            "platform": platform,
            "keyword": keyword,
            "week_id": week_id,
            "status": "running",
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def start_scouting_run(run_id, week_id=None):
    """Transition a pending run to running."""
    body = {"status": "running"}
    if week_id:
        body["week_id"] = week_id
    resp = requests.patch(
        f"{TABLE_RUNS}?id=eq.{run_id}",
        headers={**PRODUCT_SUPABASE_HEADERS, "Prefer": "return=representation"},
        json=body,
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def get_scouting_run(run_id):
    """Fetch one product scouting_run by id."""
    resp = requests.get(
        TABLE_RUNS,
        headers=PRODUCT_SUPABASE_HEADERS,
        params={"id": f"eq.{run_id}", "limit": "1"},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def save_strategic_analysis(run_id, analysis):
    """Persist Phase 3 strategic analysis on scouting_runs.strategic_analysis."""
    if not isinstance(analysis, dict):
        raise ValueError("strategic analysis must be a JSON object")

    resp = requests.patch(
        f"{TABLE_RUNS}?id=eq.{run_id}",
        headers={**PRODUCT_SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={"strategic_analysis": analysis},
        timeout=30,
    )
    resp.raise_for_status()
    rows = resp.json()
    if not rows:
        raise ValueError(f"scouting_run not found: {run_id}")
    return rows[0]


def complete_scouting_run(run_id):
    """Mark run as completed. THIS fires the auto-trigger chain."""
    run = get_scouting_run(run_id)
    if not run:
        raise ValueError(f"scouting_run not found: {run_id}")
    if not run.get("strategic_analysis"):
        raise ValueError("Refusing to complete scouting_run before strategic_analysis is persisted")

    resp = requests.patch(
        f"{TABLE_RUNS}?id=eq.{run_id}",
        headers={**PRODUCT_SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={
            "status": "completed",
            "completed_at": datetime.now(timezone.utc).isoformat(),
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def fail_scouting_run(run_id, error_msg):
    """Mark run as failed."""
    resp = requests.patch(
        f"{TABLE_RUNS}?id=eq.{run_id}",
        headers={**PRODUCT_SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={
            "status": "failed",
            "completed_at": datetime.now(timezone.utc).isoformat(),
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def _compute_composite_score(reel, gemini, creator):
    """Compute composite ranking score from engagement, velocity, and quality signals."""
    plays = reel.get("play_count", 0) or 0
    likes = reel.get("like_count", 0) or 0
    comments = reel.get("comment_count", 0) or 0
    followers = creator.get("followers", creator.get("follower_count", 0)) or 0
    production_quality = gemini.get("production_quality", 0) or 0
    outlier_score = reel.get("outlier_score", 0) or 0

    # Velocity: engagement per day since publish
    total_engagement = plays + (likes * 10) + (comments * 20)
    published_at = reel.get("published_at")
    if published_at:
        try:
            pub_dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
            days_old = max((datetime.now(timezone.utc) - pub_dt).days, 1)
            velocity_score = total_engagement / days_old
        except (ValueError, TypeError):
            velocity_score = 0
    else:
        velocity_score = 0

    # Size-adjusted: engagement relative to creator's audience
    if followers > 0:
        size_adjusted_score = (likes + comments * 5) / followers * 100
    else:
        size_adjusted_score = 0

    return round(
        outlier_score * 20
        + min(velocity_score / 10000, 30)
        + min(size_adjusted_score, 30)
        + production_quality * 2,
        2,
    )


def _validate_scouting_row(row):
    """Validate required fields before insert. Returns (ok, reason)."""
    if not row.get("reel_shortcode"):
        return False, "missing reel_shortcode"
    if not row.get("reel_url", "").startswith("https://"):
        return False, "invalid reel_url"
    if not row.get("username"):
        return False, "missing username"
    if not row.get("video_storage_path"):
        return False, "missing video_storage_path"
    return True, ""


def save_scouting_results(run_id, project_id, keyword, enriched, analyses=None, flagged_scs=None, creators=None):
    """Bulk insert enriched reel data into scouting_results.

    Maps phase 2 output fields to the product DB schema.
    """
    existing_resp = requests.get(
        TABLE_RESULTS,
        headers=PRODUCT_SUPABASE_HEADERS,
        params={"run_id": f"eq.{run_id}", "select": "id"},
        timeout=30,
    )
    existing_resp.raise_for_status()
    existing_rows = existing_resp.json()
    if existing_rows:
        print(f"  Product DB already has {len(existing_rows)} rows for run {run_id}; skipping insert")
        return len(existing_rows)

    analysis_map = {}
    if analyses:
        analysis_map = {a.get("shortcode"): a for a in analyses if a.get("shortcode")}

    creator_map = {}
    if creators:
        creator_map = {c.get("username"): c for c in creators}

    flagged_set = set(flagged_scs or [])

    video_base = r2_storage.get_video_base_url(keyword)
    thumb_base = r2_storage.get_thumb_base_url(keyword)

    rows = []
    skipped = 0
    for reel in enriched:
        sc = reel.get("shortcode", "")
        username = reel.get("username", "")
        gemini = analysis_map.get(sc, {})
        creator = creator_map.get(username, {})

        row = {
            "run_id": str(run_id),
            "project_id": str(project_id),
            "keyword": keyword,
            "platform": "instagram",
            "reel_url": reel.get("url", f"https://www.instagram.com/reel/{sc}/"),
            "reel_shortcode": sc,
            "username": username,
            "profile_url": f"https://www.instagram.com/{username}/" if username else "",
            "play_count": reel.get("play_count", 0),
            "like_count": reel.get("like_count", 0),
            "comment_count": reel.get("comment_count", 0),
            "share_count": reel.get("share_count"),
            "save_count": reel.get("save_count"),
            "published_at": reel.get("published_at"),
            "caption": reel.get("caption", ""),
            "is_high_performer": sc in flagged_set,
            "video_storage_path": f"{video_base}{sc}.mp4",
            "thumbnail_url": f"{thumb_base}{sc}.jpg",
            "video_duration_seconds": reel.get("video_duration", None),
            "gemini_status": "completed" if gemini else "pending",
            "gemini_analysis": gemini if gemini else None,
            "hook_text": gemini.get("hook_text", gemini.get("hook_description", "")),
            "hook_type": gemini.get("hook_type", ""),
            "visual_format": gemini.get("visual_format", ""),
            "why_viral": gemini.get("why_viral", ""),
            "creator_stats": creator if creator else None,
            "composite_score": _compute_composite_score(reel, gemini, creator),
        }

        ok, reason = _validate_scouting_row(row)
        if not ok:
            print(f"  WARNING: Skipping {sc}: {reason}")
            skipped += 1
            continue

        rows.append(row)

    if skipped:
        print(f"  Skipped {skipped} rows that failed validation")

    if not rows:
        return 0

    # Bulk insert (Supabase REST API supports arrays)
    resp = requests.post(
        TABLE_RESULTS,
        headers={**PRODUCT_SUPABASE_HEADERS, "Prefer": "return=minimal"},
        json=rows,
        timeout=60,
    )
    resp.raise_for_status()
    return len(rows)
