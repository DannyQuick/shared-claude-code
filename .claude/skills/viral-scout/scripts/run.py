#!/usr/bin/env python3
"""Unified viral-scout entrypoint: capture -> Phase 2 -> Phase 3 -> product DB."""

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

from preflight import run_preflight

DEFAULT_RUNS_ROOT = Path("/tmp/viral-scout-runs")


def slugify(value):
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "run"


def current_iso_week():
    year, week, _ = date.today().isocalendar()
    return f"{year}-W{week:02d}"


def parse_keywords(raw):
    return [k.strip() for k in raw.split(",") if k.strip()]


def load_manifest(path):
    manifest_path = Path(path) / "run_manifest.json"
    if not manifest_path.exists():
        return {}
    return json.loads(manifest_path.read_text())


def write_manifest(run_dir, manifest):
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest, indent=2, default=str))


def read_json_file(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text())


def write_json_file(path, data):
    path = Path(path)
    path.write_text(json.dumps(data, indent=2, default=str))


def resolve_product_project(project_slug):
    from project_manager import get_project as get_pipeline_project
    from product_db import get_or_create_project

    pipeline_project = get_pipeline_project(project_slug)
    if not pipeline_project:
        raise ValueError(f"Pipeline project not found: {project_slug}")

    instagram_config = (pipeline_project.get("platforms") or {}).get("instagram", {})
    platforms = instagram_config.get("keywords") or ["instagram"]
    product_project = get_or_create_project(
        slug=project_slug,
        name=pipeline_project.get("name", project_slug),
        brand_brief=pipeline_project.get("brand_brief", {}),
        platforms=platforms,
    )
    if not product_project:
        raise ValueError(f"Could not create/find product scouting_project for {project_slug}")
    return pipeline_project, product_project


def prepare_run(args, product_project, keyword):
    from product_db import create_scouting_run, start_scouting_run

    runs_root = Path(args.runs_root)
    project_slug = args.project
    keyword_slug = slugify(keyword)
    week_id = current_iso_week()

    manifest = {}
    if args.resume_dir:
        resume_dir = Path(args.resume_dir)
        manifest = load_manifest(resume_dir)
        run_id = args.resume_run_id or manifest.get("run_id")
        if not run_id:
            raise ValueError("--resume-dir requires run_manifest.json or --resume-run-id")
        start_scouting_run(run_id, week_id=week_id)
        return run_id, resume_dir, week_id

    if args.resume_run_id:
        run_id = args.resume_run_id
        start_scouting_run(run_id, week_id=week_id)
        run_dir = runs_root / project_slug / str(run_id) / keyword_slug
        return run_id, run_dir, week_id

    run_record = create_scouting_run(product_project["id"], "instagram", keyword, week_id)
    run_id = run_record["id"]
    run_dir = runs_root / project_slug / str(run_id) / keyword_slug
    return run_id, run_dir, week_id


def run_keyword(args, product_project, keyword, brand_context):
    from analysis import run_analysis
    from capture_rapidapi import collect_urls_by_keyword
    from phase2 import run_phase2
    from product_db import (
        complete_scouting_run,
        fail_scouting_run,
        save_scouting_results,
        save_strategic_analysis,
    )

    run_id, run_dir, week_id = prepare_run(args, product_project, keyword)
    run_dir.mkdir(parents=True, exist_ok=True)
    write_manifest(
        run_dir,
        {
            "project_slug": args.project,
            "project_id": product_project["id"],
            "run_id": run_id,
            "keyword": keyword,
            "keyword_slug": slugify(keyword),
            "week_id": week_id,
            "run_dir": str(run_dir),
        },
    )

    print(f"\n{'=' * 72}")
    print(f"Keyword: {keyword}")
    print(f"Run ID: {run_id}")
    print(f"Run dir: {run_dir}")
    print(f"{'=' * 72}")

    try:
        if not args.skip_capture:
            collect_urls_by_keyword(keyword, run_dir, max_pages=args.max_pages)
        else:
            urls_file = run_dir / "urls.txt"
            if not urls_file.exists():
                raise FileNotFoundError(f"--skip-capture requires existing {urls_file}")
            print(f"Skipping capture; using {urls_file}")

        phase2 = run_phase2(
            keyword=keyword,
            runs_dir=run_dir,
            skip_download=args.skip_download,
            brand_context=brand_context,
        )

        results_marker = run_dir / "product_results_saved.json"
        existing_results_marker = read_json_file(results_marker, default={})
        if existing_results_marker.get("run_id") == str(run_id):
            saved = existing_results_marker.get("saved_rows", 0)
            print(f"\nSkipping product row insert; already saved {saved} rows for this run")
        else:
            flagged_scs = [r.get("shortcode") for r in phase2["flagged"] if r.get("shortcode")]
            saved = save_scouting_results(
                run_id=run_id,
                project_id=product_project["id"],
                keyword=keyword,
                enriched=phase2["enriched"],
                analyses=phase2["analyses"],
                flagged_scs=flagged_scs,
                creators=phase2["creators"],
            )
            write_json_file(results_marker, {"run_id": str(run_id), "saved_rows": saved})
            print(f"\nSaved {saved} per-reel rows to product DB")

        strategic = run_analysis(
            keyword=keyword,
            runs_dir=run_dir,
            brand_context=brand_context,
            project_slug=args.project,
        )
        save_strategic_analysis(run_id, strategic)
        write_json_file(run_dir / "product_strategic_saved.json", {"run_id": str(run_id), "saved": True})
        print("Saved strategic analysis to product DB")

        complete_scouting_run(run_id)
        print("Marked product scouting_run completed")

        return {
            "keyword": keyword,
            "status": "completed",
            "run_id": str(run_id),
            "run_dir": str(run_dir),
            "saved_rows": saved,
            "analyzed": len(phase2["analyses"]),
            "strategic_analysis": str(run_dir / "strategic_analysis_v4.json"),
        }
    except Exception as exc:
        try:
            fail_scouting_run(run_id, str(exc))
        except Exception:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(description="Run the self-contained viral scout pipeline")
    parser.add_argument("--project", required=True, help="Pipeline/product project slug")
    parser.add_argument("--keywords", required=True, help="Comma-separated keywords")
    parser.add_argument("--skip-capture", action="store_true", help="Use existing urls.txt")
    parser.add_argument("--skip-download", action="store_true", help="Skip video downloads and R2 uploads")
    parser.add_argument("--max-pages", type=int, default=20, help="RapidAPI pages per keyword")
    parser.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT), help="Root for local run state")
    parser.add_argument("--resume-run-id", default="", help="Explicit product scouting_runs.id to resume")
    parser.add_argument("--resume-dir", default="", help="Explicit keyword run directory to resume")
    args = parser.parse_args()

    run_preflight(skip_capture=args.skip_capture, skip_download=args.skip_download)

    from project_manager import get_brand_context

    keywords = parse_keywords(args.keywords)
    if not keywords:
        print("ERROR: --keywords did not contain any keywords")
        return 1

    pipeline_project, product_project = resolve_product_project(args.project)
    brand_context = get_brand_context(args.project) or ""

    print(f"Project: {pipeline_project.get('name', args.project)} ({args.project})")
    print(f"Keywords: {', '.join(keywords)}")
    print(f"Runs root: {args.runs_root}")

    results = []
    for keyword in keywords:
        run_id = None
        try:
            result = run_keyword(args, product_project, keyword, brand_context)
            results.append(result)
        except Exception as exc:
            print(f"\nERROR for '{keyword}': {exc}")
            try:
                from product_db import fail_scouting_run

                if args.resume_run_id:
                    run_id = args.resume_run_id
                elif args.resume_dir:
                    run_id = load_manifest(args.resume_dir).get("run_id")
                if run_id:
                    fail_scouting_run(run_id, str(exc))
            except Exception:
                pass
            results.append({"keyword": keyword, "status": "failed", "error": str(exc)})

    print(f"\n{'=' * 72}")
    print("Summary")
    print(f"{'=' * 72}")
    for result in results:
        if result["status"] == "completed":
            print(
                f"{result['keyword']}: completed, run {result['run_id']}, "
                f"{result['saved_rows']} rows, {result['analyzed']} analyses"
            )
        else:
            print(f"{result['keyword']}: failed - {result.get('error', '')}")

    return 0 if all(r["status"] == "completed" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
