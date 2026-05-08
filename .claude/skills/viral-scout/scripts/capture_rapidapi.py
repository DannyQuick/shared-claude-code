#!/usr/bin/env python3
"""
Phase 1, Method C: RapidAPI keyword search → urls.txt

Fetches Instagram reels by keyword using /v2/reels_by_keyword endpoint.
No device required. Produces same urls.txt output as Method A/B.

Usage:
    python3 capture_rapidapi.py --keyword "kettlebell workout" --output-dir runs/kettlebell-workout
    python3 capture_rapidapi.py --keyword "home gym" --max-pages 10
"""

import argparse
import json
import time
import urllib.parse
from pathlib import Path

import requests

from config import RAPIDAPI_KEY, require_key

RAPIDAPI_HOST = "real-time-instagram-scraper-api1.p.rapidapi.com"
RAPIDAPI_HEADERS = {
    "x-rapidapi-key": RAPIDAPI_KEY,
    "x-rapidapi-host": RAPIDAPI_HOST,
}

MAX_PAGES_DEFAULT = 20
DELAY_BETWEEN_PAGES = 0.5  # seconds


def collect_urls_by_keyword(
    keyword: str,
    output_dir: Path,
    max_pages: int = MAX_PAGES_DEFAULT,
    dedupe: bool = True,
) -> list[str]:
    """
    Fetch reel URLs for a keyword via RapidAPI /v2/reels_by_keyword.

    Resumes from existing urls.txt if present (idempotent).
    Writes urls.txt every page (crash-safe).
    Also writes rapidapi_raw.jsonl and rapidapi_meta.json for debugging.

    Returns list of reel URLs.
    """
    require_key("RAPIDAPI_KEY", RAPIDAPI_KEY)

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    urls_file = output_dir / "urls.txt"
    raw_file = output_dir / "rapidapi_raw.jsonl"
    meta_file = output_dir / "rapidapi_meta.json"

    # Resume: load existing URLs
    existing_urls = []
    existing_shortcodes = set()
    if urls_file.exists():
        with open(urls_file) as f:
            existing_urls = [l.strip() for l in f if l.strip()]
        existing_shortcodes = {
            u.split("/reel/")[1].rstrip("/")
            for u in existing_urls
            if "/reel/" in u
        }
        print(f"  Resuming: {len(existing_urls)} existing URLs loaded")

    all_urls = list(existing_urls)
    encoded_query = urllib.parse.quote(keyword)

    pages_fetched = 0
    total_clips_seen = 0
    total_skipped_invalid = 0
    had_errors = False
    stop_reason = "max_pages"

    pagination_token = None

    print(f"\n🔍 Collecting reels for: '{keyword}'")
    print(f"   Host: {RAPIDAPI_HOST}")
    print(f"   Max pages: {max_pages}")

    for page_num in range(1, max_pages + 1):

        # Build URL
        if pagination_token:
            url = f"https://{RAPIDAPI_HOST}/v2/reels_by_keyword?query={encoded_query}&pagination_token={pagination_token}"
        else:
            url = f"https://{RAPIDAPI_HOST}/v2/reels_by_keyword?query={encoded_query}"

        # Fetch with retry
        page_data = None
        for attempt in range(3):
            try:
                resp = requests.get(url, headers=RAPIDAPI_HEADERS, timeout=30)

                if resp.status_code == 200:
                    page_data = resp.json()
                    break
                elif resp.status_code == 429:
                    wait = 2 ** (attempt + 1)
                    print(f"  ⚠️  Rate limited (429), waiting {wait}s...")
                    time.sleep(wait)
                else:
                    print(f"  ⚠️  HTTP {resp.status_code} on page {page_num}, attempt {attempt+1}/3")
                    time.sleep(2 ** attempt)

            except Exception as e:
                print(f"  ⚠️  Request error on page {page_num}, attempt {attempt+1}/3: {e}")
                time.sleep(2 ** attempt)

        if not page_data:
            print(f"  ❌ Failed to fetch page {page_num} after 3 attempts — stopping")
            had_errors = True
            stop_reason = "fetch_error"
            break

        # Append raw response for debugging
        with open(raw_file, "a") as f:
            f.write(json.dumps({"page": page_num, "query": keyword, "data": page_data}) + "\n")

        # Check for API-level errors
        msg = page_data.get("message", "")
        if isinstance(msg, str):
            if "No results found" in msg:
                print(f"  ℹ️  No results found for '{keyword}' — stopping")
                stop_reason = "no_results"
                break
            if "not allowed to paginate further" in msg:
                print(f"  ℹ️  API pagination cap reached at page {page_num} — stopping")
                stop_reason = "pagination_cap"
                break
            if "Please try again later" in msg or "String length must be between" in msg:
                print(f"  ⚠️  API error: {msg} — stopping")
                had_errors = True
                stop_reason = "api_error"
                break

        # Validate response structure
        data = page_data.get("data", {})
        if not data or "clips" not in data:
            print(f"  ⚠️  No clips in page {page_num} response — stopping")
            had_errors = True
            stop_reason = "bad_structure"
            break

        clips = data.get("clips", [])
        total_clips_seen += len(clips)

        # Extract URLs from clips
        page_new = 0
        page_invalid = 0
        for clip in clips:
            media = clip.get("media", {})
            code = media.get("code", "")

            # Validate shortcode (must be 11 chars)
            if not code or len(code) != 11:
                # Fallback: convert pk to shortcode
                pk = media.get("pk")
                if pk:
                    code = _pk_to_shortcode(int(pk))
                if not code or len(code) != 11:
                    page_invalid += 1
                    total_skipped_invalid += 1
                    continue

            # Dedupe
            if dedupe and code in existing_shortcodes:
                continue

            reel_url = f"https://www.instagram.com/reel/{code}/"
            all_urls.append(reel_url)
            existing_shortcodes.add(code)
            page_new += 1

        # Flush to disk every page
        _write_urls(urls_file, all_urls)

        pages_fetched += 1
        print(f"  📄 Page {page_num}: {len(clips)} clips, +{page_new} new URLs "
              f"(total: {len(all_urls)}, invalid: {page_invalid})")

        # Check pagination
        has_more = data.get("has_more", False)
        pagination_token = data.get("pagination_token")

        if not has_more or not pagination_token:
            stop_reason = "exhausted"
            print(f"  ✅ No more pages")
            break

        time.sleep(DELAY_BETWEEN_PAGES)

    # Write metadata
    meta = {
        "keyword": keyword,
        "pages_fetched": pages_fetched,
        "total_clips_seen": total_clips_seen,
        "total_urls": len(all_urls),
        "skipped_invalid_shortcodes": total_skipped_invalid,
        "had_errors": had_errors,
        "stop_reason": stop_reason,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with open(meta_file, "w") as f:
        json.dump(meta, f, indent=2)

    print(f"\n✅ Collection complete:")
    print(f"   Pages fetched: {pages_fetched}")
    print(f"   Total URLs: {len(all_urls)}")
    print(f"   Stop reason: {stop_reason}")
    print(f"   Output: {urls_file}")

    return all_urls


def _write_urls(path: Path, urls: list[str]):
    """Write URL list to file, one per line."""
    with open(path, "w") as f:
        for url in urls:
            f.write(url + "\n")


def _pk_to_shortcode(pk: int) -> str:
    """Convert Instagram media PK (19-digit int) to 11-char shortcode."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    shortcode = ""
    while pk > 0:
        pk, remainder = divmod(pk, 64)
        shortcode = alphabet[remainder] + shortcode
    return shortcode


def main():
    parser = argparse.ArgumentParser(description="Collect Instagram reel URLs by keyword via RapidAPI")
    parser.add_argument("--keyword", required=True, help="Search keyword")
    parser.add_argument("--output-dir", help="Output directory (default: runs/<keyword-slug>)")
    parser.add_argument("--max-pages", type=int, default=MAX_PAGES_DEFAULT, help="Max pages to fetch")
    parser.add_argument("--no-dedupe", action="store_true", help="Disable deduplication")
    args = parser.parse_args()

    if args.output_dir:
        output_dir = Path(args.output_dir)
    else:
        slug = args.keyword.lower().replace(" ", "-")
        output_dir = Path(__file__).parent / "runs" / slug

    urls = collect_urls_by_keyword(
        keyword=args.keyword,
        output_dir=output_dir,
        max_pages=args.max_pages,
        dedupe=not args.no_dedupe,
    )

    print(f"\n📋 Sample URLs:")
    for url in urls[:5]:
        print(f"   {url}")
    if len(urls) > 5:
        print(f"   ... and {len(urls) - 5} more")


if __name__ == "__main__":
    main()
