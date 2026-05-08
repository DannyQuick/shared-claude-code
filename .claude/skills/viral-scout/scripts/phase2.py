#!/usr/bin/env python3
"""
Full Phase 2+3 pipeline for a keyword run.
Usage: python3.13 run_phase2.py --keyword suno
"""
import argparse, json, os, sys, time, warnings, statistics, subprocess
from pathlib import Path
from datetime import datetime, timezone

warnings.filterwarnings("ignore")

import requests
import google.generativeai as genai
from config import (
    RAPIDAPI_KEY, RAPIDAPI_HEADERS, GEMINI_API_KEY as GEMINI_KEY,
    SUPABASE_URL, SUPABASE_KEY, require_key,
    GEMINI_SCREENING_MODEL, GEMINI_DEEP_MODEL,
)
from langfuse_helper import compile_prompt, get_langfuse
import r2_storage

GEMINI_PROMPT_FALLBACK = """Analyze this Instagram Reel for a brand looking to understand what content works in this niche.

Reel data:
- Shortcode: {shortcode}
- Creator: @{username}
- Plays: {plays}
- Likes: {likes}
- Comments: {comments}
- Engagement rate: {engagement}%

Return a JSON object with these exact fields:
- content_type, topic, hook_type, hook_description, production_quality, has_face, has_text_overlay, has_voiceover, music_type, call_to_action, brand_mention, language, content_angle, engagement_driver, replicability_score, key_insight, estimated_effort, target_audience"""

require_key("GEMINI_API_KEY", GEMINI_KEY)
require_key("RAPIDAPI_KEY", RAPIDAPI_KEY)
genai.configure(api_key=GEMINI_KEY)
gemini_screening_model = genai.GenerativeModel(GEMINI_SCREENING_MODEL)
gemini_deep_model = genai.GenerativeModel(GEMINI_DEEP_MODEL)
gemini_model = gemini_deep_model  # backward compat


class _NoopContext:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _NoopLangfuse:
    def start_as_current_span(self, *args, **kwargs):
        return _NoopContext()

    def start_as_current_observation(self, *args, **kwargs):
        return _NoopContext()

    def update_current_generation(self, *args, **kwargs):
        return None

    def flush(self):
        return None


lf = get_langfuse() or _NoopLangfuse()

RELEVANCE_FALLBACK = 'Determine if this video is relevant to "{keyword}" niche. Return JSON: {{"topic_summary":"...","relevance_score":1-3,"relevance_reason":"..."}}. 3=perfect fit, 2=adjacent, 1=not relevant.'

def load_json(path):
    if path.exists():
        with open(path) as f: return json.load(f)
    return []

def save_json(data, path):
    with open(path, 'w') as f: json.dump(data, f, indent=2, default=str)


def gemini_text_call(prompt, model=GEMINI_DEEP_MODEL, timeout=180):
    """Bounded Gemini text call using REST so Phase 2 cannot hang forever."""
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}",
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 4096},
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    text = (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [{}])[0]
        .get("text", "")
    )
    usage_raw = data.get("usageMetadata", {})
    usage = {
        "input": usage_raw.get("promptTokenCount", 0),
        "output": usage_raw.get("candidatesTokenCount", 0),
        "total": usage_raw.get("totalTokenCount", 0),
    }
    return text, usage

def _pick_metric(data, metrics, key):
    """Return metric from top-level or nested metrics, preserving 0 vs None."""
    v = data.get(key)
    if v is not None:
        return v
    return metrics.get(key)

def step3_enrich(urls, run_dir):
    """Step 3: RapidAPI enrichment (only relevant reels)."""
    out = run_dir / "enriched.json"
    existing = load_json(out)
    done_scs = {e.get("shortcode") for e in existing}
    
    print(f"\n📊 Step 3: Enriching {len(urls)} URLs ({len(existing)} already done)")
    
    for i, url in enumerate(urls):
        sc = url.split("/reel/")[1].rstrip("/")
        if sc in done_scs:
            continue
        
        try:
            r = requests.get(
                "https://real-time-instagram-scraper-api1.p.rapidapi.com/v1/media_info",
                headers=RAPIDAPI_HEADERS, params={"code_or_id_or_url": sc}, timeout=15
            )
            data = r.json().get("data", {})
            if isinstance(data, dict) and "items" in data:
                data = data["items"][0] if data["items"] else {}
            elif isinstance(data, str) or isinstance(data, list):
                if isinstance(data, list): data = data[0] if data else {}
                else: data = {}
            
            metrics = data.get("metrics", {}) or {}
            raw_taken_at = data.get("taken_at")

            entry = {
                "shortcode": sc,
                "url": url,
                "play_count": data.get("play_count", 0),
                "like_count": data.get("like_count", 0),
                "comment_count": data.get("comment_count", 0),
                "share_count": _pick_metric(data, metrics, "share_count"),
                "save_count": _pick_metric(data, metrics, "save_count"),
                "username": data.get("user", {}).get("username", "unknown"),
                "user_id": data.get("user", {}).get("pk", ""),
                "caption": ((data.get("caption", {}) or {}).get("text", "") or "")[:500],
                "taken_at": raw_taken_at,
                "published_at": (
                    datetime.fromtimestamp(raw_taken_at, tz=timezone.utc).isoformat()
                    if raw_taken_at is not None else None
                ),
                "video_url": (data.get("video_versions", [{}])[0] if data.get("video_versions") else {}).get("url", ""),
                "thumbnail_url": data.get("image_versions2", {}).get("candidates", [{}])[0].get("url", "") if data.get("image_versions2") else "",
            }
            existing.append(entry)
            done_scs.add(sc)
            
            if len(existing) % 10 == 0:
                save_json(existing, out)
                print(f"  💾 {len(existing)}/{len(urls)} enriched")
            
            time.sleep(0.3)  # Rate limit
        except Exception as e:
            print(f"  ⚠️ {sc}: {e}")
            continue
    
    save_json(existing, out)
    print(f"  ✅ Enriched: {len(existing)} reels")
    return existing

def step1_download_all(urls, run_dir):
    """Step 1: Download ALL videos for relevance screening."""
    vids_dir = run_dir / "videos"
    vids_dir.mkdir(exist_ok=True)

    print(f"\n📊 Step 1: Downloading ALL {len(urls)} videos")
    downloaded = 0

    for i, url in enumerate(urls):
        sc = url.split("/reel/")[1].rstrip("/").split("?")[0]
        out_path = vids_dir / f"{sc}.mp4"
        if out_path.exists():
            downloaded += 1
            continue

        try:
            result = subprocess.run(
                ["yt-dlp", "-q", "--no-warnings", "-o", str(out_path), url],
                capture_output=True, text=True, timeout=30
            )
            if out_path.exists():
                downloaded += 1
            if (i + 1) % 10 == 0:
                print(f"  {downloaded}/{len(urls)} downloaded")
        except Exception as e:
            print(f"  {sc}: {e}")

        time.sleep(0.5)

    print(f"  Downloaded: {downloaded}/{len(urls)} videos")
    return downloaded


def step2_relevance_screening(urls, run_dir, keyword):
    """Step 2: Screen ALL reels for relevance using Gemini 2.5 Flash (video-only, no enrichment data)."""
    out = run_dir / "screened.json"
    vids_dir = run_dir / "videos"
    existing = load_json(out)
    done_scs = {e.get("shortcode") for e in existing}

    all_scs = []
    for url in urls:
        sc = url.split("/reel/")[1].rstrip("/").split("?")[0]
        all_scs.append({"shortcode": sc, "url": url})

    todo = [s for s in all_scs if s["shortcode"] not in done_scs]
    print(f"\n📊 Step 2: Relevance screening on {len(todo)} reels ({len(existing)} already done)")

    with lf.start_as_current_span(
        name=f"{keyword}-relevance-screening",
        metadata={"project": "ig-scouting", "keyword": keyword, "count": len(todo)}
    ):
        for i, item in enumerate(todo):
            sc = item["shortcode"]
            vid_path = vids_dir / f"{sc}.mp4"
            if not vid_path.exists():
                existing.append({"shortcode": sc, "relevance_score": 0, "relevance_reason": "no video"})
                continue

            template_vars = {
                "keyword": keyword,
            }
            prompt = compile_prompt("relevance-screening", template_vars, label="production")
            if not prompt:
                prompt = RELEVANCE_FALLBACK.format(keyword=keyword)

            with lf.start_as_current_observation(
                name="relevance-screening", as_type="generation",
                model=GEMINI_SCREENING_MODEL, input=prompt,
                metadata={"shortcode": sc, "keyword": keyword}
            ):
                try:
                    video_file = genai.upload_file(str(vid_path), mime_type="video/mp4")
                    time.sleep(3)
                    response = gemini_screening_model.generate_content(
                        [video_file, prompt],
                        request_options={"timeout": 120},
                    )
                    text = response.text if hasattr(response, 'text') else str(response)

                    usage = {}
                    if hasattr(response, 'usage_metadata'):
                        um = response.usage_metadata
                        usage = {"input": getattr(um, 'prompt_token_count', 0), "output": getattr(um, 'candidates_token_count', 0)}
                    lf.update_current_generation(output=text[:300], usage_details=usage)

                    clean = text.strip()
                    if clean.startswith("```"): clean = clean.split("\n", 1)[1].rsplit("```", 1)[0]
                    screening = json.loads(clean)
                    screening["shortcode"] = sc
                    existing.append(screening)
                except Exception as e:
                    lf.update_current_generation(output={"error": str(e)}, level="ERROR")
                    existing.append({"shortcode": sc, "relevance_score": 0, "error": str(e)})

            if (i + 1) % 10 == 0:
                save_json(existing, out)
                print(f"  {len(existing)} screened")
            time.sleep(0.5)

    save_json(existing, out)
    lf.flush()

    # Score distribution
    dist = {3: 0, 2: 0, 1: 0, 0: 0}
    for e in existing:
        s = e.get("relevance_score", 0)
        dist[s] = dist.get(s, 0) + 1
    print(f"  Screened: {len(existing)}, Distribution: 3={dist[3]}, 2={dist[2]}, 1={dist[1]}, unknown={dist[0]}")

    # Return relevant shortcodes
    relevant_scs = {e["shortcode"] for e in existing if e.get("relevance_score", 0) >= 2}
    return relevant_scs, existing


def step4_flag(enriched, run_dir):
    """Step 4: Flag high performers."""
    out = run_dir / "flagged.json"
    
    plays = [e["play_count"] for e in enriched if e["play_count"] > 0]
    if not plays:
        print("  ⚠️ No play counts, flagging all")
        save_json(enriched, out)
        return enriched
    
    median_plays = statistics.median(plays)
    
    flagged = []
    for e in enriched:
        engagement = (e["like_count"] / max(e["play_count"], 1)) * 100
        if e["play_count"] > median_plays or engagement > 2.0:
            e["engagement_rate"] = round(engagement, 2)
            e["flag_reason"] = "high_plays" if e["play_count"] > median_plays else "high_engagement"
            flagged.append(e)
    
    save_json(flagged, out)
    print(f"\n📊 Step 4: Flagged {len(flagged)}/{len(enriched)} reels (median plays: {median_plays:,.0f})")
    return flagged

def step5_thumbnails(flagged, run_dir):
    """Step 5: Generate thumbnails with ffmpeg."""
    vids_dir = run_dir / "videos"
    thumbs_dir = run_dir / "thumbs"
    thumbs_dir.mkdir(exist_ok=True)
    
    print(f"\n📊 Step 5: Generating thumbnails")
    generated = 0
    
    for reel in flagged:
        sc = reel["shortcode"]
        vid = vids_dir / f"{sc}.mp4"
        thumb = thumbs_dir / f"{sc}.jpg"
        if thumb.exists():
            generated += 1
            continue
        if not vid.exists():
            continue
        
        try:
            subprocess.run(
                ["ffmpeg", "-i", str(vid), "-ss", "0.5", "-vframes", "1", "-q:v", "2", str(thumb)],
                capture_output=True, timeout=10
            )
            if thumb.exists():
                generated += 1
        except: pass
    
    print(f"  ✅ Thumbnails: {generated}")
    return generated

def step6_upload(run_dir, keyword):
    """Step 6: Upload thumbnails and videos to Cloudflare R2."""
    print(f"\n📊 Step 6: Uploading media to R2")
    thumbs = r2_storage.upload_thumbs(run_dir / "thumbs", keyword)
    videos = r2_storage.upload_videos(run_dir / "videos", keyword)
    print(f"  ✅ Uploaded: {thumbs} thumbnails, {videos} videos")
    return thumbs

def step7_gemini(flagged, run_dir, keyword, brand=""):
    """Step 7: Gemini video analysis with Langfuse tracing and per-reel-analysis-v4 prompt."""
    out = run_dir / "gemini_analyses.json"
    existing = load_json(out)
    done_scs = {e.get("shortcode") for e in existing}

    # Load creator data for creator_avg_plays lookup
    creators_file = run_dir / "creators.json"
    creators = load_json(creators_file)
    creator_avg_plays = {}
    # Build a mapping of username -> avg plays from enriched data
    enriched_file = run_dir / "enriched.json"
    enriched = load_json(enriched_file)
    plays_by_creator = {}
    for e in enriched:
        u = e.get("username", "")
        if u and e.get("play_count", 0) > 0:
            plays_by_creator.setdefault(u, []).append(e["play_count"])
    for u, plays_list in plays_by_creator.items():
        creator_avg_plays[u] = int(sum(plays_list) / len(plays_list))

    todo = [r for r in flagged if r["shortcode"] not in done_scs]
    print(f"\n📊 Step 7: Gemini analysis on {len(todo)} reels ({len(existing)} already done)")

    total_tokens = 0

    with lf.start_as_current_span(
        name=f"{keyword}-gemini-analysis",
        metadata={"project": "ig-scouting", "keyword": keyword, "count": len(todo),
                  "prompt_name": "per-reel-analysis-v4", "brand": brand}
    ):
        for i, reel in enumerate(todo):
            sc = reel["shortcode"]
            engagement = round((reel["like_count"] / max(reel["play_count"], 1)) * 100, 2)
            avg_plays = creator_avg_plays.get(reel.get("username", ""), 0)

            template_vars = {
                "shortcode": sc,
                "username": reel.get("username", "unknown"),
                "plays": str(reel.get("play_count", 0)),
                "likes": str(reel.get("like_count", 0)),
                "comments": str(reel.get("comment_count", 0)),
                "engagement": str(engagement),
                "caption": reel.get("caption", "")[:200],
                "video_duration": str(reel.get("video_duration", 0)),
                "creator_avg_plays": str(avg_plays),
                "brand_context": brand or "",
            }

            # Try Langfuse prompt first, fall back to inline
            prompt = compile_prompt("per-reel-analysis-v4", template_vars, label="production")
            if not prompt:
                prompt = GEMINI_PROMPT_FALLBACK.format(**template_vars)

            prompt_source = "langfuse" if prompt != GEMINI_PROMPT_FALLBACK.format(**template_vars) else "fallback"

            with lf.start_as_current_observation(
                name="gemini-reel-analysis", as_type="generation",
                model=GEMINI_DEEP_MODEL, input=prompt,
                metadata={"shortcode": sc, "prompt_name": "per-reel-analysis-v4",
                          "prompt_source": prompt_source, "keyword": keyword,
                          "brand": brand}
            ):
                try:
                    text, usage = gemini_text_call(prompt, timeout=180)
                    total_tokens += usage.get("total", 0)
                    lf.update_current_generation(output=text[:500], usage_details=usage)

                    # Try to parse JSON from response
                    try:
                        clean = text.strip()
                        if clean.startswith("```"): clean = clean.split("\n", 1)[1].rsplit("```", 1)[0]
                        analysis = json.loads(clean)
                    except:
                        analysis = {"raw": text[:500]}

                    analysis["shortcode"] = sc
                    analysis["tokens"] = usage
                    analysis["prompt_source"] = prompt_source
                    existing.append(analysis)

                except Exception as e:
                    lf.update_current_generation(output={"error": str(e)}, level="ERROR")
                    existing.append({"shortcode": sc, "error": str(e)})

            if (i + 1) % 5 == 0:
                save_json(existing, out)
                print(f"  💾 {len(existing)} analyzed ({total_tokens} tokens)")

            time.sleep(0.3)

    save_json(existing, out)
    lf.flush()
    print(f"  ✅ Analyzed: {len(existing)} reels, {total_tokens} total tokens")
    return existing

def step8_creators(enriched, run_dir):
    """Step 8: Creator enrichment via RapidAPI."""
    out = run_dir / "creators.json"
    existing = load_json(out)
    done_users = {c.get("username") for c in existing}
    
    usernames = list(set(e.get("username") for e in enriched if e.get("username") and e["username"] != "unknown"))
    todo = [u for u in usernames if u not in done_users]
    
    print(f"\n📊 Step 8: Enriching {len(todo)} creators ({len(existing)} already done)")
    
    for i, username in enumerate(todo):
        try:
            r = requests.get(
                "https://real-time-instagram-scraper-api1.p.rapidapi.com/v1/user_info",
                headers=RAPIDAPI_HEADERS, params={"username_or_id": username}, timeout=15
            )
            data = r.json().get("data", {})
            if isinstance(data, str): data = {}
            
            bio = (data.get("biography", "") or "")[:300]
            creator = {
                "username": username,
                "full_name": data.get("full_name", ""),
                "follower_count": data.get("follower_count", 0),
                "followers": data.get("follower_count", 0),
                "following_count": data.get("following_count", 0),
                "media_count": data.get("media_count", 0),
                "biography": bio,
                "bio_text": bio,
                "external_url": data.get("external_url", ""),
                "public_email": data.get("public_email", ""),
                "is_verified": data.get("is_verified", False),
                "is_business": bool(
                    data.get("is_business_account") or data.get("is_professional_account")
                ),
                "category": data.get("category", ""),
                "account_category": data.get("category_name") or data.get("category", ""),
                "profile_pic_url": data.get("profile_pic_url_hd", data.get("profile_pic_url", "")),
            }
            existing.append(creator)
            
            if (i + 1) % 10 == 0:
                save_json(existing, out)
                print(f"  💾 {len(existing)}/{len(usernames)} creators")
            
            time.sleep(0.3)
        except Exception as e:
            print(f"  ⚠️ {username}: {e}")
    
    save_json(existing, out)
    print(f"  ✅ Creators: {len(existing)} ({sum(1 for c in existing if c.get('public_email'))} with emails)")
    return existing

MAX_EXPANDED_PER_CREATOR = 4

def step8b_expand_corpus(enriched, creators, run_dir, skip_download=False):
    """Step 8b: Fetch recent reels per creator to build a mini-corpus."""
    out = run_dir / "expanded.json"
    vids_dir = run_dir / "videos"
    vids_dir.mkdir(exist_ok=True)
    existing = load_json(out)

    existing_scs = {r.get("shortcode") for r in enriched} | {r.get("shortcode") for r in existing}
    done_users = {r.get("_expanded_from") for r in existing if r.get("_expanded_from")}

    usernames = [c.get("username") for c in creators if c.get("username") and c["username"] != "unknown"]
    todo = [u for u in usernames if u not in done_users]

    print(f"\n📊 Step 8b: Expanding corpus for {len(todo)} creators ({len(existing)} reels already expanded)")

    for i, username in enumerate(todo):
        try:
            # Use /v2/reels_by_keyword with username as query (no /v1/reels endpoint)
            r = requests.get(
                "https://real-time-instagram-scraper-api1.p.rapidapi.com/v2/reels_by_keyword",
                headers=RAPIDAPI_HEADERS,
                params={"query": username},
                timeout=15,
            )
            resp_data = r.json().get("data", {})
            clips = []
            if isinstance(resp_data, dict):
                clips = resp_data.get("clips", [])
            if not isinstance(clips, list):
                clips = []

            added = 0
            for clip in clips:
                if added >= MAX_EXPANDED_PER_CREATOR:
                    break

                item = clip.get("media", {}) if isinstance(clip, dict) else {}
                if not item:
                    continue

                # Filter to only reels by this creator
                clip_user = (item.get("user", {}) or {}).get("username", "")
                if clip_user != username:
                    continue

                sc = item.get("code") or item.get("shortcode", "")
                if not sc or sc in existing_scs:
                    continue

                metrics = item.get("metrics", {}) or {}
                raw_taken_at = item.get("taken_at")
                caption_obj = item.get("caption", {}) or {}
                caption_text = (caption_obj.get("text", "") if isinstance(caption_obj, dict) else str(caption_obj) or "")[:500]

                entry = {
                    "shortcode": sc,
                    "url": f"https://www.instagram.com/reel/{sc}/",
                    "play_count": item.get("play_count", 0),
                    "like_count": item.get("like_count", 0),
                    "comment_count": item.get("comment_count", 0),
                    "share_count": _pick_metric(item, metrics, "share_count"),
                    "save_count": _pick_metric(item, metrics, "save_count"),
                    "username": username,
                    "user_id": (item.get("user", {}) or {}).get("pk", ""),
                    "caption": caption_text,
                    "taken_at": raw_taken_at,
                    "published_at": (
                        datetime.fromtimestamp(raw_taken_at, tz=timezone.utc).isoformat()
                        if raw_taken_at is not None else None
                    ),
                    "video_url": (item.get("video_versions", [{}])[0] if item.get("video_versions") else {}).get("url", ""),
                    "thumbnail_url": (
                        item.get("image_versions2", {}).get("candidates", [{}])[0].get("url", "")
                        if item.get("image_versions2") else ""
                    ),
                    "source": "creator_expansion",
                    "_expanded_from": username,
                }

                # Download video for thumbnails and Gemini
                if not skip_download:
                    vid_path = vids_dir / f"{sc}.mp4"
                    if not vid_path.exists():
                        try:
                            subprocess.run(
                                ["yt-dlp", "-q", "--no-warnings", "-o", str(vid_path), entry["url"]],
                                capture_output=True, text=True, timeout=30,
                            )
                        except Exception:
                            pass

                existing.append(entry)
                existing_scs.add(sc)
                added += 1

            if (i + 1) % 5 == 0:
                save_json(existing, out)
                print(f"  💾 {len(existing)} expanded reels ({i + 1}/{len(todo)} creators)")

            time.sleep(0.3)
        except Exception as e:
            print(f"  ⚠️ {username}: {e}")

    save_json(existing, out)
    print(f"  ✅ Expanded corpus: {len(existing)} additional reels")
    return existing

def step8_strategic(gemini_analyses, enriched, run_dir, keyword):
    """Strategic analysis via Gemini."""
    out = run_dir / "strategic_analysis.json"
    
    print(f"\n📊 Step 8: Strategic analysis")
    
    # Prepare summary data
    valid = [a for a in gemini_analyses if "error" not in a]
    angles = {}
    for a in valid:
        angle = a.get("content_angle", a.get("content_type", "unknown"))
        if angle not in angles: angles[angle] = {"count": 0, "examples": []}
        angles[angle]["count"] += 1
        sc = a.get("shortcode", "")
        match = [e for e in enriched if e.get("shortcode") == sc]
        plays = match[0].get("play_count", 0) if match else 0
        angles[angle]["examples"].append({"shortcode": sc, "plays": plays, "insight": a.get("key_insight", "")})
    
    # Sort by count
    top_angles = sorted(angles.items(), key=lambda x: x[1]["count"], reverse=True)[:10]
    
    # Get top 10 by plays
    enriched_map = {e["shortcode"]: e for e in enriched}
    analysis_map = {a["shortcode"]: a for a in valid}
    
    top_10 = sorted(enriched, key=lambda x: x.get("play_count", 0), reverse=True)[:10]
    deep_dives = []
    for reel in top_10:
        sc = reel["shortcode"]
        a = analysis_map.get(sc, {})
        deep_dives.append({
            "shortcode": sc,
            "username": reel.get("username"),
            "plays": reel.get("play_count", 0),
            "likes": reel.get("like_count", 0),
            "content_angle": a.get("content_angle", ""),
            "hook_type": a.get("hook_type", ""),
            "hook_type_rich": a.get("hook_type_rich", ""),
            "replicability": a.get("replicability_score", 0),
            "key_insight": a.get("key_insight", ""),
            "replicable": a.get("estimated_effort", ""),
            "energy_tone": a.get("energy_tone", ""),
            "pacing": a.get("pacing", ""),
            "breakout_ratio": a.get("breakout_ratio", 0),
            "brand_relevance": a.get("brand_relevance", 0),
            "strategic_read": a.get("strategic_read", ""),
        })
    
    strategic = {
        "keyword": keyword,
        "generated_at": datetime.now().isoformat(),
        "total_reels": len(enriched),
        "total_analyzed": len(valid),
        "total_plays": sum(e.get("play_count", 0) for e in enriched),
        "content_angles": [{"angle": a, "count": d["count"], "top_example": max(d["examples"], key=lambda x: x["plays"]) if d["examples"] else None} for a, d in top_angles],
        "top_10_deep_dives": deep_dives,
        "cheat_sheet": {
            "best_hook_types": list(set(a.get("hook_type", "") for a in valid if a.get("hook_type")))[:5],
            "avg_replicability": round(statistics.mean([a.get("replicability_score", 5) for a in valid if isinstance(a.get("replicability_score"), (int, float))]), 1) if valid else 0,
            "top_ctas": list(set(a.get("call_to_action", "") for a in valid if a.get("call_to_action")))[:5],
            "languages": list(set(a.get("language", "") for a in valid if a.get("language")))[:5],
        }
    }
    
    save_json(strategic, out)
    print(f"  ✅ Strategic analysis complete: {len(top_angles)} angles, {len(deep_dives)} deep dives")
    return strategic

def step9_dashboard(enriched, analyses, strategic, run_dir, keyword, title):
    """Generate dashboard HTML and copy to Railway static dir for auto-deploy."""
    print(f"\n📊 Step 9: Generating dashboard")
    
    # Build pipeline_output.json (merged enriched + analyses)
    analysis_map = {a['shortcode']: a for a in analyses if 'shortcode' in a}
    output = []
    for e in enriched:
        sc = e['shortcode']
        a = analysis_map.get(sc, {})
        entry = {
            'shortcode': sc,
            'url': e.get('url', f'https://www.instagram.com/reel/{sc}/'),
            'play_count': e.get('play_count', 0),
            'like_count': e.get('like_count', 0),
            'comment_count': e.get('comment_count', 0),
            'username': e.get('username', ''),
            'caption': e.get('caption', ''),
            'engagement_rate': round((e.get('like_count',0) / max(e.get('play_count',1),1)) * 100, 2),
            'content_type': a.get('content_type', ''),
            'topic': a.get('topic', ''),
            'hook_type': a.get('hook_type', ''),
            'content_angle': a.get('content_angle', ''),
            'replicability_score': a.get('replicability_score', 0),
            'key_insight': a.get('key_insight', ''),
            'target_audience': a.get('target_audience', ''),
            'language': a.get('language', ''),
            'hook_type_rich': a.get('hook_type_rich', ''),
            'energy_tone': a.get('energy_tone', ''),
            'pacing': a.get('pacing', ''),
            'breakout_ratio': a.get('breakout_ratio', 0),
            'brand_relevance': a.get('brand_relevance', 0),
            'strategic_read': a.get('strategic_read', ''),
            'tu': f'{r2_storage.get_thumb_base_url(keyword)}{sc}.jpg',
        }
        output.append(entry)
    
    pipeline_out = run_dir / "pipeline_output.json"
    save_json(output, pipeline_out)
    
    # Run generate_dashboard.py
    gen_script = Path(__file__).parent / "generate_dashboard.py"
    dashboard_out = run_dir / "dashboard.html"
    
    try:
        result = subprocess.run([
            sys.executable, str(gen_script),
            "--data", str(pipeline_out),
            "--analysis", str(run_dir / "strategic_analysis.json"),
            "--title", title,
            "--subtitle", f"{len(enriched)} Reels Analyzed",
            "--thumb-base", r2_storage.get_thumb_base_url(keyword),
            "--vid-base", "",
            "--output", str(dashboard_out)
        ], capture_output=True, text=True, timeout=30)
        
        if dashboard_out.exists():
            print(f"  ✅ Dashboard: {dashboard_out} ({dashboard_out.stat().st_size:,} bytes)")
            
            # Auto-copy to Railway static dir
            static_dir = Path(__file__).parent / "../../kira/work/XBOOKMARKS/X Bookmarks Manager/app/static"
            static_dir = static_dir.resolve()
            if static_dir.exists():
                import shutil
                dest = static_dir / f"scouting-{keyword}.html"
                shutil.copy2(dashboard_out, dest)
                print(f"  📦 Copied to Railway static: {dest.name}")
            else:
                print(f"  ⚠️ Static dir not found, manual deploy needed")
        else:
            print(f"  ❌ Dashboard generation failed: {result.stderr[:200]}")
    except Exception as e:
        print(f"  ❌ Dashboard error: {e}")


def build_pipeline_output(enriched, analyses, run_dir, keyword):
    """Build the merged Phase 3 input file without generating a dashboard."""
    analysis_map = {a["shortcode"]: a for a in analyses if "shortcode" in a}
    output = []
    for e in enriched:
        sc = e["shortcode"]
        a = analysis_map.get(sc, {})
        entry = {
            "shortcode": sc,
            "url": e.get("url", f"https://www.instagram.com/reel/{sc}/"),
            "play_count": e.get("play_count", 0),
            "like_count": e.get("like_count", 0),
            "comment_count": e.get("comment_count", 0),
            "share_count": e.get("share_count"),
            "save_count": e.get("save_count"),
            "username": e.get("username", ""),
            "caption": e.get("caption", ""),
            "taken_at": e.get("taken_at"),
            "published_at": e.get("published_at"),
            "video_duration": e.get("video_duration", e.get("video_duration_seconds", 0)),
            "engagement_rate": round((e.get("like_count", 0) / max(e.get("play_count", 1), 1)) * 100, 2),
            "content_type": a.get("content_type", ""),
            "topic": a.get("topic", ""),
            "hook_text": a.get("hook_text", a.get("hook_description", "")),
            "hook_type": a.get("hook_type", ""),
            "content_angle": a.get("content_angle", ""),
            "visual_format": a.get("visual_format", ""),
            "production_quality": a.get("production_quality", 0),
            "replicability_score": a.get("replicability_score", a.get("replicability", 0)),
            "key_insight": a.get("key_insight", ""),
            "target_audience": a.get("target_audience", ""),
            "language": a.get("language", ""),
            "hook_type_rich": a.get("hook_type_rich", ""),
            "energy_tone": a.get("energy_tone", ""),
            "pacing": a.get("pacing", ""),
            "breakout_ratio": a.get("breakout_ratio", 0),
            "brand_relevance": a.get("brand_relevance", 0),
            "strategic_read": a.get("strategic_read", ""),
            "gemini_analysis": a,
            "tu": f"{r2_storage.get_thumb_base_url(keyword)}{sc}.jpg",
        }
        output.append(entry)

    pipeline_out = run_dir / "pipeline_output.json"
    save_json(output, pipeline_out)
    print(f"  ✅ Phase 3 input: {pipeline_out} ({len(output)} reels)")
    return pipeline_out


def run_phase2(keyword, runs_dir, skip_download=False, brand_context=""):
    """Run Phase 2 for a keyword run directory and preserve checkpoint behavior."""
    run_dir = Path(runs_dir)
    urls_file = run_dir / "urls.txt"
    if not urls_file.exists():
        raise FileNotFoundError(f"urls.txt not found: {urls_file}")

    with open(urls_file) as f:
        urls = [l.strip() for l in f if l.strip().startswith("http")]
    if not urls:
        raise ValueError(f"No URLs found in {urls_file}")

    print(f"\n--- Phase 2: {keyword} ({len(urls)} URLs) ---")
    run_dir.mkdir(parents=True, exist_ok=True)

    if not skip_download:
        step1_download_all(urls, run_dir)

    if skip_download:
        print(f"  Skipping download-dependent relevance screening; enriching all {len(urls)} URLs")
        enriched = step3_enrich(urls, run_dir)
    else:
        relevant_scs, screening_data = step2_relevance_screening(urls, run_dir, keyword)
        relevant_urls = [
            u for u in urls
            if u.split("/reel/")[1].rstrip("/").split("?")[0] in relevant_scs
        ]
        print(f"  {len(relevant_scs)} relevant reels (score >= 2)")
        enriched = step3_enrich(relevant_urls, run_dir)

        screening_map = {s["shortcode"]: s for s in screening_data}
        for e in enriched:
            sc = e.get("shortcode", "")
            if sc in screening_map:
                e["relevance_score"] = screening_map[sc].get("relevance_score", 0)
                e["topic_summary"] = screening_map[sc].get("topic_summary", "")
        save_json(enriched, run_dir / "enriched.json")

    flagged = step4_flag(enriched, run_dir)
    creators = step8_creators(enriched, run_dir)
    expanded = step8b_expand_corpus(enriched, creators, run_dir, skip_download=skip_download)
    if expanded:
        enriched.extend(expanded)
        save_json(enriched, run_dir / "enriched.json")
        flagged = step4_flag(enriched, run_dir)

    if not skip_download:
        step5_thumbnails(flagged, run_dir)
        step6_upload(run_dir, keyword)

    analyses = step7_gemini(flagged, run_dir, keyword, brand=brand_context)
    pipeline_output = build_pipeline_output(enriched, analyses, run_dir, keyword)

    return {
        "enriched": enriched,
        "flagged": flagged,
        "analyses": analyses,
        "creators": creators,
        "pipeline_output": str(pipeline_output),
        "paths": {
            "enriched": str(run_dir / "enriched.json"),
            "flagged": str(run_dir / "flagged.json"),
            "gemini_analyses": str(run_dir / "gemini_analyses.json"),
            "creators": str(run_dir / "creators.json"),
            "expanded": str(run_dir / "expanded.json"),
            "pipeline_output": str(pipeline_output),
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--keyword", required=True)
    parser.add_argument("--skip-download", action="store_true")
    parser.add_argument("--brand", default="", help="Brand context for per-reel analysis (e.g. 'Nike Running')")
    args = parser.parse_args()
    
    keyword = args.keyword.lower()
    run_dir = Path(__file__).parent / "runs" / keyword
    
    # Load URLs
    urls_file = run_dir / "urls.txt"
    with open(urls_file) as f:
        urls = [l.strip() for l in f if l.strip()]
    
    print(f"Phase 2+3 Pipeline: {args.keyword}")
    print(f"   {len(urls)} URLs from {urls_file}")
    print(f"   Output: {run_dir}")

    # Step 1: Download ALL videos
    if not args.skip_download:
        step1_download_all(urls, run_dir)

    # Step 2: Relevance screening (Gemini 2.5 Flash, video-only)
    relevant_scs, screening_data = step2_relevance_screening(urls, run_dir, keyword)
    print(f"   {len(relevant_scs)} relevant reels (score >= 2)")

    # Filter URLs to relevant only
    relevant_urls = [u for u in urls if u.split("/reel/")[1].rstrip("/").split("?")[0] in relevant_scs]

    # Step 3: Enrich relevant only (saves ~30% RapidAPI credits)
    enriched = step3_enrich(relevant_urls, run_dir)

    # Annotate enriched with screening data
    screening_map = {s["shortcode"]: s for s in screening_data}
    for e in enriched:
        sc = e.get("shortcode", "")
        if sc in screening_map:
            e["relevance_score"] = screening_map[sc].get("relevance_score", 0)
            e["topic_summary"] = screening_map[sc].get("topic_summary", "")

    # Step 4: Flag (initial pass on original reels)
    flagged = step4_flag(enriched, run_dir)

    # Step 8: Creators (moved before thumbnails so expansion can happen)
    creators = step8_creators(enriched, run_dir)

    # Step 8b: Expand corpus with recent reels per creator
    expanded = step8b_expand_corpus(enriched, creators, run_dir)
    if expanded:
        enriched.extend(expanded)
        save_json(enriched, run_dir / "enriched.json")
        # Re-flag with merged corpus so expanded reels enter step5/7
        flagged = step4_flag(enriched, run_dir)

    # Steps 5-6: Thumbnails + Upload
    if not args.skip_download:
        step5_thumbnails(flagged, run_dir)
        step6_upload(run_dir, keyword)

    # Step 7: Deep analysis (Gemini 2.5 Pro)
    analyses = step7_gemini(flagged, run_dir, keyword, brand=args.brand)

    # Phase 3 input for the standalone strategic analysis step.
    build_pipeline_output(enriched, analyses, run_dir, keyword)

    print(f"\nPhase 2 complete for '{args.keyword}'!")
    print(f"   Output: {run_dir}")

if __name__ == "__main__":
    main()
