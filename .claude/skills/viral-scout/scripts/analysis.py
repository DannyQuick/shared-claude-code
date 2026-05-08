#!/usr/bin/env python3
"""
Generate v4 strategic analysis using the 3-round aggregation pipeline.

Round 1 (parallel): Market Landscape, Content Archetypes, Creator Recommendations
Round 2 (parallel, depends on R1): Content Playbook, Emerging Trends, Hook Library, Production Playbook
Round 3 (sequential, depends on all): Strategic Synthesis

All prompts fetched from Langfuse. Falls back to local prompt files if Langfuse unavailable.
All calls traced to Langfuse with generation metadata.
"""

import argparse
import json
import os
import re
import requests
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from langfuse_helper import get_langfuse, compile_prompt, flush as lf_flush
from config import GEMINI_API_KEY, GEMINI_DEEP_MODEL, require_key

require_key("GEMINI_API_KEY", GEMINI_API_KEY)

GEMINI_MODEL = GEMINI_DEEP_MODEL
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


def fetch_reels_from_supabase(keyword):
    """Fetch reel data from Supabase scouting_results table."""
    from config import SUPABASE_URL, SUPABASE_HEADERS
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/scouting_results",
        headers=SUPABASE_HEADERS,
        params={
            "keyword": f"eq.{keyword}",
            "order": "composite_score.desc",
        },
        timeout=30,
    )
    resp.raise_for_status()
    rows = resp.json()
    for row in rows:
        if "reel_shortcode" in row and "shortcode" not in row:
            row["shortcode"] = row["reel_shortcode"]
        ga = row.get("gemini_analysis")
        if isinstance(ga, str):
            try:
                row["gemini_analysis"] = json.loads(ga) if ga else {}
            except json.JSONDecodeError:
                row["gemini_analysis"] = {}
        cs = row.get("creator_stats")
        if isinstance(cs, str):
            try:
                row["creator_stats"] = json.loads(cs) if cs else {}
            except json.JSONDecodeError:
                row["creator_stats"] = {}
    return rows


def extract_json(text):
    text = text.strip()
    # Strip markdown code fences - handle ```json wrapped responses
    # First try: extract content between outermost code fences (greedy)
    fence_match = re.search(r'```\w*\s*\n([\s\S]*)\n\s*```\s*$', text)
    if fence_match:
        text = fence_match.group(1).strip()
    else:
        # Fallback: strip leading/trailing fences
        text = re.sub(r'^\s*```\w*\s*\n?', '', text)
        text = re.sub(r'\n?```\s*$', '', text)
        text = text.strip()
    # Try direct parse first
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Parse the first valid JSON object/array and ignore trailing prose or fences.
    decoder = json.JSONDecoder()
    for start_char in ("{", "["):
        start = text.find(start_char)
        if start == -1:
            continue
        try:
            parsed, _ = decoder.raw_decode(text[start:])
            return parsed
        except json.JSONDecodeError:
            pass
    # Clean common model artifacts and retry.
    cleaned = re.sub(r",\s*([}\]])", r"\1", text)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    # Fall back to regex extraction - find outermost JSON object
    match = re.search(r'\{[\s\S]*\}', text)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass
    match = re.search(r'\[[\s\S]*\]', text)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass
    return None


def load_local_prompt(name):
    path = PROMPTS_DIR / f"{name}.txt"
    if path.exists():
        return path.read_text()
    return None


def build_prompt(prompt_name, variables):
    """Fetch prompt from Langfuse and compile, falling back to local file."""
    compiled = compile_prompt(prompt_name, variables)
    if compiled:
        return compiled

    template = load_local_prompt(prompt_name)
    if not template:
        print(f"  [warn] No prompt found for '{prompt_name}' (Langfuse or local)")
        return None

    for key, val in variables.items():
        template = template.replace("{{" + key + "}}", str(val))
    return template


def gemini_call(prompt_text, parent_span, prompt_name, max_tokens=8000):
    """Call Gemini via REST API with Langfuse tracing.

    Args:
        parent_span: A LangfuseSpan (from start_as_current_span) or None.
    """
    gen = None
    if parent_span:
        try:
            gen = parent_span.start_observation(
                as_type="generation",
                name=prompt_name,
                model=GEMINI_MODEL,
                input=prompt_text[:3000],
                metadata={"prompt_name": prompt_name, "project": "ig-scouting"},
            )
        except Exception:
            gen = None

    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}",
        json={
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {"temperature": 0.3, "maxOutputTokens": max_tokens},
        },
        timeout=180,
    )

    if resp.status_code == 200:
        text = (
            resp.json()
            .get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        if gen:
            try:
                usage = resp.json().get("usageMetadata", {})
                gen.end(
                    output=text[:2000],
                    usage_details={
                        "input": usage.get("promptTokenCount", 0),
                        "output": usage.get("candidatesTokenCount", 0),
                    },
                )
            except Exception:
                pass
        return text

    error_msg = f"Gemini error {resp.status_code}: {resp.text[:300]}"
    print(f"  [error] {prompt_name}: {error_msg}")
    if gen:
        try:
            gen.end(output=error_msg, level="ERROR")
        except Exception:
            pass
    return ""


def run_prompt(prompt_name, variables, trace, max_tokens=8000):
    """Build prompt, call Gemini, parse JSON result."""
    prompt_text = build_prompt(prompt_name, variables)
    if not prompt_text:
        return None

    raw = gemini_call(prompt_text, trace, prompt_name, max_tokens=max_tokens)
    if not raw:
        return None

    parsed = extract_json(raw)
    if parsed is None:
        print(f"  [warn] Failed to parse JSON from '{prompt_name}' response")
        print(f"  Raw (first 300 chars): {raw[:300]}")
    return parsed


def _gemini_dict(reel):
    """Normalize gemini_analysis to a dict, handling JSON strings and lists."""
    g = reel.get("gemini_analysis", {})
    if isinstance(g, str):
        try:
            g = json.loads(g) if g else {}
        except json.JSONDecodeError:
            g = {}
    if isinstance(g, list):
        g = g[0] if g else {}
    if not isinstance(g, dict):
        g = {}
    return g


def _field(reel, g, name, default=""):
    """Read from reel root first (Supabase flat cols), fall back to gemini_analysis dict."""
    val = reel.get(name)
    if val is not None and val != "" and val != 0:
        return val
    return g.get(name, default)


def build_reel_summary(reel):
    """Build a compact summary dict for a single reel (used by content-archetypes)."""
    g = _gemini_dict(reel)

    return {
        "shortcode": reel.get("shortcode", reel.get("reel_shortcode", "")),
        "username": reel.get("username", ""),
        "plays": reel.get("play_count", 0) or 0,
        "likes": reel.get("like_count", 0) or 0,
        "comments": reel.get("comment_count", 0) or 0,
        "caption": (reel.get("caption", "") or "")[:200],
        "video_duration": reel.get("video_duration", 0),
        "hook_text": _field(reel, g, "hook_text"),
        "hook_type": _field(reel, g, "hook_type"),
        "hook_type_rich": _field(reel, g, "hook_type_rich", g.get("hook_subcategory", "")),
        "hook_description": _field(reel, g, "hook_description", g.get("hook_to_payoff", "")),
        "visual_format": _field(reel, g, "visual_format"),
        "audio_type": _field(reel, g, "audio_type"),
        "production_quality": _field(reel, g, "production_quality", 0),
        "energy_tone": _field(reel, g, "energy_tone"),
        "pacing": _field(reel, g, "pacing"),
        "strategic_read": _field(reel, g, "strategic_read", g.get("why_viral", "")),
        "content_strategy_tags": _field(reel, g, "content_strategy_tags", []),
        "replicability_score": _field(reel, g, "replicability_score", 0),
        "has_face": _field(reel, g, "has_face", None),
        "has_text_overlay": _field(reel, g, "has_text_overlay", None),
        "has_voiceover": _field(reel, g, "has_voiceover", None),
    }


def build_creator_data(reels, creators_list):
    """Aggregate per-creator stats from reels and creator metadata."""
    creator_stats = {}
    for r in reels:
        u = r.get("username", "")
        if not u:
            continue
        if u not in creator_stats:
            creator_stats[u] = {
                "username": u,
                "reels": [],
                "total_plays": 0,
                "total_likes": 0,
            }
        creator_stats[u]["reels"].append(r)
        creator_stats[u]["total_plays"] += r.get("play_count", 0) or 0
        creator_stats[u]["total_likes"] += r.get("like_count", 0) or 0

    creator_meta = {c["username"]: c for c in creators_list}

    result = []
    for u, stats in creator_stats.items():
        meta = creator_meta.get(u, {})
        reel_count = len(stats["reels"])
        avg_views = stats["total_plays"] // max(reel_count, 1)

        top_reels = sorted(stats["reels"], key=lambda x: x.get("play_count", 0) or 0, reverse=True)
        top_reel = top_reels[0] if top_reels else {}
        top_reel_summaries = []
        for tr in top_reels[:3]:
            g = _gemini_dict(tr)
            top_reel_summaries.append({
                "shortcode": tr.get("shortcode", tr.get("reel_shortcode", "")),
                "plays": tr.get("play_count", 0) or 0,
                "hook": _field(tr, g, "hook_text"),
                "category": _field(tr, g, "content_type", g.get("visual_format", "")),
            })

        result.append({
            "username": u,
            "follower_count": meta.get("follower_count", 0),
            "following_count": meta.get("following_count", 0),
            "media_count": meta.get("media_count", 0),
            "biography": (meta.get("biography", "") or "")[:200],
            "is_verified": meta.get("is_verified", False),
            "category": meta.get("category", ""),
            "profile_pic_url": meta.get("profile_pic_url", ""),
            "reel_count": reel_count,
            "total_plays": stats["total_plays"],
            "avg_views": avg_views,
            "total_likes": stats["total_likes"],
            "top_reel_shortcode": top_reel.get("shortcode", ""),
            "top_reel_plays": top_reel.get("play_count", 0) or 0,
            "top_reels": top_reel_summaries,
        })

    result.sort(key=lambda x: x["total_plays"], reverse=True)
    return result


def build_top_performers_summary(reels, n=10):
    """Build top N performers summary for market-landscape prompt."""
    sorted_reels = sorted(reels, key=lambda x: x.get("play_count", 0) or 0, reverse=True)[:n]
    summaries = []
    for r in sorted_reels:
        g = _gemini_dict(r)
        summaries.append({
            "shortcode": r.get("shortcode", r.get("reel_shortcode", "")),
            "username": r.get("username", ""),
            "plays": r.get("play_count", 0) or 0,
            "likes": r.get("like_count", 0) or 0,
            "comments": r.get("comment_count", 0) or 0,
            "duration": r.get("video_duration", 0),
            "hook": _field(r, g, "hook_text"),
            "format": _field(r, g, "visual_format"),
            "caption": (r.get("caption", "") or "")[:150],
        })
    return summaries


def build_top_hooks(reels, n=10):
    """Extract top hooks from best-performing reels."""
    sorted_reels = sorted(reels, key=lambda x: x.get("play_count", 0) or 0, reverse=True)[:n]
    hooks = []
    for r in sorted_reels:
        g = _gemini_dict(r)
        hooks.append({
            "shortcode": r.get("shortcode", r.get("reel_shortcode", "")),
            "username": r.get("username", ""),
            "plays": r.get("play_count", 0) or 0,
            "hook_text": _field(r, g, "hook_text"),
            "hook_type": _field(r, g, "hook_type"),
            "hook_type_rich": _field(r, g, "hook_type_rich", g.get("hook_subcategory", "")),
            "hook_description": _field(r, g, "hook_description", g.get("hook_to_payoff", "")),
        })
    return hooks


def build_top_performers_production(reels, n=10):
    """Build top performers with production details for production-playbook and hook-library."""
    sorted_reels = sorted(reels, key=lambda x: x.get("play_count", 0) or 0, reverse=True)[:n]
    result = []
    for r in sorted_reels:
        g = _gemini_dict(r)
        result.append({
            "shortcode": r.get("shortcode", r.get("reel_shortcode", "")),
            "username": r.get("username", ""),
            "plays": r.get("play_count", 0) or 0,
            "likes": r.get("like_count", 0) or 0,
            "video_duration": r.get("video_duration", 0),
            "hook_text": _field(r, g, "hook_text"),
            "hook_type": _field(r, g, "hook_type"),
            "hook_type_rich": _field(r, g, "hook_type_rich", g.get("hook_subcategory", "")),
            "hook_description": _field(r, g, "hook_description", g.get("hook_to_payoff", "")),
            "production_quality": _field(r, g, "production_quality", 0),
            "has_face": _field(r, g, "has_face", None),
            "has_text_overlay": _field(r, g, "has_text_overlay", None),
            "has_voiceover": _field(r, g, "has_voiceover", None),
            "energy_tone": _field(r, g, "energy_tone"),
            "pacing": _field(r, g, "pacing"),
            "visual_format": _field(r, g, "visual_format"),
        })
    return result


def truncate_json(obj, max_chars=200000):
    """Serialize to JSON and truncate if too long, keeping valid structure."""
    s = json.dumps(obj, ensure_ascii=False)
    if len(s) <= max_chars:
        return s
    return s[:max_chars] + "... (truncated)"


def run_analysis_from_files(keyword, data_path, creators_path, brand_context, out_path=None, project_slug=None, use_supabase=False):
    """Run the full 3-round strategic analysis pipeline.

    Args:
        keyword: Niche keyword (e.g. 'ai-filmmaking')
        data_path: Path to pipeline_output.json (fallback when not using Supabase)
        creators_path: Path to creators.json
        brand_context: Formatted brand context string (from project_manager or bare brand name)
        out_path: Output path (default: strategic_analysis_v4.json next to data_path)
        project_slug: Optional project slug for metadata tracking
        use_supabase: If True, fetch reels from Supabase instead of local JSON

    Returns:
        dict: The full analysis output with all 8 sections
    """
    creators_path = Path(creators_path)
    if not creators_path.exists():
        print(f"ERROR: Creators file not found: {creators_path}")
        raise SystemExit(1)

    if use_supabase:
        print(f"Fetching reels from Supabase for keyword '{keyword}'...")
        reels = fetch_reels_from_supabase(keyword)
        if not reels:
            print("ERROR: No reels returned from Supabase. Falling back to local JSON.")
            use_supabase = False

    if not use_supabase:
        data_path = Path(data_path)
        if not data_path.exists():
            print(f"ERROR: Data file not found: {data_path}")
            raise SystemExit(1)
        reels = json.loads(data_path.read_text())

    if out_path is None:
        if use_supabase:
            out_path = Path(f"runs/{keyword}/strategic_analysis_v4.json")
        else:
            out_path = Path(data_path).parent / "strategic_analysis_v4.json"
    else:
        out_path = Path(out_path)

    creators_list = json.loads(creators_path.read_text())

    print(f"Loaded {len(reels)} reels, {len(creators_list)} creators")
    print(f"Keyword: {keyword} | Brand context: {brand_context[:80] if brand_context else 'N/A'}...")

    lf = get_langfuse()
    trace = None
    trace_metadata = {
        "project": "ig-scouting",
        "keyword": keyword,
        "brand_context": (brand_context or "")[:200],
        "num_reels": len(reels),
        "num_creators": len(creators_list),
    }
    if project_slug:
        trace_metadata["project_slug"] = project_slug
    _trace_cm = None
    if lf:
        try:
            _trace_cm = lf.start_as_current_span(name="strategic-analysis-v4", metadata=trace_metadata)
            trace = _trace_cm.__enter__()
        except Exception as e:
            print(f"  [warn] Failed to create Langfuse trace: {e}")

    total_plays = sum(r.get("play_count", 0) or 0 for r in reels)
    unique_creators = list({r.get("username", "") for r in reels if r.get("username")})
    reel_summaries = [build_reel_summary(r) for r in reels]
    top_performers_summary = build_top_performers_summary(reels)
    creator_data = build_creator_data(reels, creators_list)
    top_hooks = build_top_hooks(reels)
    top_performers_prod = build_top_performers_production(reels)

    dates = []
    for r in reels:
        ts = r.get("taken_at") or r.get("timestamp") or r.get("date")
        if ts:
            dates.append(str(ts))
    date_range = f"{min(dates)} to {max(dates)}" if dates else "unknown"

    recent_reels = sorted(reels, key=lambda x: x.get("taken_at", x.get("timestamp", x.get("date", ""))), reverse=True)[:15]
    recent_summaries = [build_reel_summary(r) for r in recent_reels]

    bc = brand_context or ""

    results = {}

    # =========================================================================
    # ROUND 1 - parallel
    # =========================================================================
    print("\n--- Round 1 (parallel) ---")
    r1_prompts = {
        "market-landscape": {
            "keyword": keyword,
            "brand_context": bc,
            "num_reels": str(len(reels)),
            "total_plays": str(total_plays),
            "total_creators": str(len(unique_creators)),
            "date_range": date_range,
            "top_performers_summary": truncate_json(top_performers_summary),
        },
        "content-archetypes": {
            "keyword": keyword,
            "brand_context": bc,
            "num_reels": str(len(reels)),
            "reel_summaries": truncate_json(reel_summaries),
        },
        "creator-recommendations": {
            "keyword": keyword,
            "brand_context": bc,
            "creator_data": truncate_json(creator_data),
        },
    }

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {}
        for name, variables in r1_prompts.items():
            f = pool.submit(run_prompt, name, variables, trace, 16000)
            futures[f] = name

        for f in as_completed(futures):
            name = futures[f]
            try:
                result = f.result()
                if result is not None:
                    results[name] = result
                    print(f"  OK  {name}")
                else:
                    print(f"  FAIL {name} (no result)")
            except Exception as e:
                print(f"  FAIL {name}: {e}")

    time.sleep(1)

    # =========================================================================
    # ROUND 2 - parallel, uses Round 1 outputs
    # =========================================================================
    print("\n--- Round 2 (parallel, depends on R1) ---")

    archetypes_json = truncate_json(results.get("content-archetypes", []))
    landscape_narrative = ""
    landscape_data = results.get("market-landscape", {})
    if isinstance(landscape_data, dict):
        landscape_narrative = landscape_data.get("landscape_narrative", json.dumps(landscape_data))
    else:
        landscape_narrative = json.dumps(landscape_data)

    r2_prompts = {
        "content-playbook": {
            "keyword": keyword,
            "brand_context": bc,
            "archetypes": archetypes_json,
            "top_hooks": truncate_json(top_hooks),
        },
        "emerging-trends": {
            "keyword": keyword,
            "brand_context": bc,
            "landscape_narrative": landscape_narrative[:6000],
            "recent_reels": truncate_json(recent_summaries),
        },
        "hook-library": {
            "keyword": keyword,
            "brand_context": bc,
            "archetypes": archetypes_json,
            "top_performers": truncate_json(top_performers_prod),
        },
        "production-playbook": {
            "keyword": keyword,
            "brand_context": bc,
            "archetypes": archetypes_json,
            "top_performers": truncate_json(top_performers_prod),
        },
    }

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {}
        for name, variables in r2_prompts.items():
            f = pool.submit(run_prompt, name, variables, trace, 16000)
            futures[f] = name

        for f in as_completed(futures):
            name = futures[f]
            try:
                result = f.result()
                if result is not None:
                    results[name] = result
                    print(f"  OK  {name}")
                else:
                    print(f"  FAIL {name} (no result)")
            except Exception as e:
                print(f"  FAIL {name}: {e}")

    time.sleep(1)

    # =========================================================================
    # ROUND 3 - sequential, uses all prior outputs
    # =========================================================================
    print("\n--- Round 3 (strategic synthesis) ---")

    r3_variables = {
        "keyword": keyword,
        "brand_context": bc,
        "landscape": truncate_json(results.get("market-landscape", {})),
        "archetypes": truncate_json(results.get("content-archetypes", [])),
        "playbook": truncate_json(results.get("content-playbook", [])),
        "creators": truncate_json(results.get("creator-recommendations", {})),
        "trends": truncate_json(results.get("emerging-trends", [])),
        "hooks": truncate_json(results.get("hook-library", [])),
        "production": truncate_json(results.get("production-playbook", {})),
    }

    synthesis = run_prompt("strategic-synthesis", r3_variables, trace, max_tokens=16000)
    if synthesis is not None:
        results["strategic-synthesis"] = synthesis
        print(f"  OK  strategic-synthesis")
    else:
        print(f"  FAIL strategic-synthesis (no result)")

    # =========================================================================
    # Assemble output
    # =========================================================================
    metadata = {
        "keyword": keyword,
        "brand_context": bc if bc else None,
        "num_reels": len(reels),
        "num_creators": len(unique_creators),
        "total_plays": total_plays,
        "date_range": date_range,
        "pipeline_version": "v4",
    }
    if project_slug:
        metadata["project_slug"] = project_slug

    output = {
        "metadata": metadata,
        "market_landscape": results.get("market-landscape", {}),
        "content_archetypes": results.get("content-archetypes", []),
        "creator_recommendations": results.get("creator-recommendations", {}),
        "content_playbook": results.get("content-playbook", []),
        "emerging_trends": results.get("emerging-trends", []),
        "hook_library": results.get("hook-library", []),
        "production_playbook": results.get("production-playbook", {}),
        "strategic_synthesis": results.get("strategic-synthesis", {}),
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, indent=2, ensure_ascii=False))

    sections_ok = sum(1 for k in [
        "market_landscape", "content_archetypes", "creator_recommendations",
        "content_playbook", "emerging_trends", "hook_library",
        "production_playbook", "strategic_synthesis",
    ] if output[k])

    print(f"\nDone: {out_path}")
    print(f"  {sections_ok}/8 sections completed successfully")

    if trace:
        try:
            trace.update(
                output={
                    "sections_completed": sections_ok,
                    "output_path": str(out_path),
                },
            )
        except Exception:
            pass
    if _trace_cm:
        try:
            _trace_cm.__exit__(None, None, None)
        except Exception:
            pass
    lf_flush()

    if sections_ok < 8:
        raise RuntimeError(f"Strategic analysis incomplete: {sections_ok}/8 sections completed")

    return output


def run_analysis(keyword, runs_dir, brand_context, project_slug=None):
    """Skill-facing API: run Phase 3 from a keyword run directory."""
    runs_dir = Path(runs_dir)
    data_path = runs_dir / "pipeline_output.json"
    creators_path = runs_dir / "creators.json"
    out_path = runs_dir / "strategic_analysis_v4.json"
    return run_analysis_from_files(
        keyword=keyword,
        data_path=data_path,
        creators_path=creators_path,
        brand_context=brand_context,
        out_path=out_path,
        project_slug=project_slug,
        use_supabase=False,
    )


def main():
    parser = argparse.ArgumentParser(description="Generate v4 strategic analysis")
    parser.add_argument("--keyword", required=True, help="Niche keyword (e.g. ai-filmmaking)")
    parser.add_argument("--data", default="", help="Path to pipeline_output.json (not needed with --supabase)")
    parser.add_argument("--supabase", action="store_true", help="Fetch reels from Supabase instead of local JSON")
    parser.add_argument("--creators", required=True, help="Path to creators.json")
    parser.add_argument("--brand", default="", help="Optional brand name (backward compat)")
    parser.add_argument("--project", default="", help="Project slug - loads full brand context from Supabase")
    parser.add_argument("--out", default="", help="Output path (default: strategic_analysis_v4.json next to --data)")
    args = parser.parse_args()

    if not args.supabase and not args.data:
        parser.error("Either --data or --supabase is required")

    if args.project:
        from project_manager import get_brand_context
        brand_context = get_brand_context(args.project)
        if not brand_context:
            print(f"WARNING: No brand context found for project '{args.project}', proceeding without")
            brand_context = ""
    elif args.brand:
        brand_context = f"Product: {args.brand}"
    else:
        brand_context = ""

    out_path = args.out if args.out else None

    run_analysis_from_files(
        keyword=args.keyword,
        data_path=args.data,
        creators_path=args.creators,
        brand_context=brand_context,
        out_path=out_path,
        project_slug=args.project or None,
        use_supabase=args.supabase,
    )


if __name__ == "__main__":
    main()
