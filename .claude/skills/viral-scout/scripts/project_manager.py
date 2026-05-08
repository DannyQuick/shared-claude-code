#!/usr/bin/env python3
"""CRUD library for viral_brief_projects and viral_brief_runs.

Uses Supabase REST API (requests + SUPABASE_HEADERS) - same pattern as the rest of the pipeline.
"""
from datetime import datetime, timezone

import requests
from config import SUPABASE_URL, SUPABASE_HEADERS

TABLE_PROJECTS = f"{SUPABASE_URL}/rest/v1/viral_brief_projects"
TABLE_RUNS = f"{SUPABASE_URL}/rest/v1/viral_brief_runs"


def create_project(name, slug, brand_brief, platforms=None):
    """Create a new project. Returns the created row. Raises on duplicate slug."""
    if platforms is None:
        platforms = {"instagram": {"keywords": []}}

    resp = requests.post(
        TABLE_PROJECTS,
        headers={**SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={
            "name": name,
            "slug": slug,
            "brand_brief": brand_brief,
            "platforms": platforms,
        },
        timeout=15,
    )
    if resp.status_code == 409:
        raise ValueError(f"Project with slug '{slug}' already exists")
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def get_project(slug):
    """Get a project by slug. Returns dict or None."""
    resp = requests.get(
        TABLE_PROJECTS,
        headers=SUPABASE_HEADERS,
        params={"slug": f"eq.{slug}", "limit": "1"},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def list_projects():
    """List all active projects, ordered by name."""
    resp = requests.get(
        TABLE_PROJECTS,
        headers=SUPABASE_HEADERS,
        params={"is_active": "eq.true", "order": "name.asc"},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def get_brand_context(slug):
    """Format a project's brand_brief into a readable text block for prompt injection."""
    project = get_project(slug)
    if not project:
        return None

    bb = project.get("brand_brief", {})
    icp = bb.get("icp", {})

    lines = []
    if bb.get("product_name"):
        desc = bb.get("product_description", "")
        lines.append(f"Product: {bb['product_name']}" + (f" - {desc}" if desc else ""))
    if bb.get("problem_solved"):
        lines.append(f"Problem: {bb['problem_solved']}")
    if icp:
        demo = icp.get("demographics", "")
        psych = icp.get("psychographics", "")
        summary = demo
        if psych:
            summary += f", {psych}" if summary else psych
        if summary:
            lines.append(f"ICP: {summary}")
        if icp.get("daily_frustrations"):
            lines.append(f"  - Daily frustrations: {icp['daily_frustrations']}")
        if icp.get("aspirations"):
            lines.append(f"  - Aspirations: {icp['aspirations']}")
        if icp.get("what_they_find_relatable"):
            lines.append(f"  - What they find relatable: {icp['what_they_find_relatable']}")
    if bb.get("company_positioning"):
        lines.append(f"Company Positioning: {bb['company_positioning']}")
    if bb.get("product_details"):
        lines.append(f"Product Details: {bb['product_details']}")
    if bb.get("content_voice"):
        lines.append(f"Content Voice: {bb['content_voice']}")
    if bb.get("competitive_context"):
        lines.append(f"Competitive Context: {bb['competitive_context']}")

    return "\n".join(lines)


def add_keywords(slug, new_keywords, platform="instagram"):
    """Add keywords to a project's platform config. Deduplicates. Returns dict with added/all."""
    project = get_project(slug)
    if not project:
        raise ValueError(f"Project '{slug}' not found")

    platforms = project.get("platforms", {})
    platform_config = platforms.get(platform, {"keywords": []})
    existing = platform_config.get("keywords", [])

    merged = list(existing)
    added = []
    for kw in new_keywords:
        if kw not in merged:
            merged.append(kw)
            added.append(kw)

    if not added:
        return {"project": project, "added": [], "all_keywords": existing}

    platform_config["keywords"] = merged
    platforms[platform] = platform_config

    resp = requests.patch(
        f"{TABLE_PROJECTS}?slug=eq.{slug}",
        headers={**SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={"platforms": platforms},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    updated = rows[0] if rows else project

    return {"project": updated, "added": added, "all_keywords": merged}


def create_run(project_id, platform, keyword, week_id):
    """Create a new pipeline run. Returns the created row."""
    resp = requests.post(
        TABLE_RUNS,
        headers={**SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={
            "project_id": project_id,
            "platform": platform,
            "keyword": keyword,
            "week_id": week_id,
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def complete_run(run_id, strategic_analysis, dashboard_url):
    """Mark a run as complete with results."""
    resp = requests.patch(
        f"{TABLE_RUNS}?id=eq.{run_id}",
        headers={**SUPABASE_HEADERS, "Prefer": "return=representation"},
        json={
            "status": "complete",
            "strategic_analysis": strategic_analysis,
            "dashboard_url": dashboard_url,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


def get_previous_run(project_id, keyword):
    """Get the most recent completed run for a project+keyword (for week-over-week)."""
    resp = requests.get(
        TABLE_RUNS,
        headers=SUPABASE_HEADERS,
        params={
            "project_id": f"eq.{project_id}",
            "keyword": f"eq.{keyword}",
            "status": "eq.complete",
            "order": "created_at.desc",
            "limit": "1",
        },
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None
