---
name: viral-scout
description: Run the self-contained viral scouting pipeline for Instagram Reels: RapidAPI capture, Phase 2 enrichment and Gemini analysis, Phase 3 strategic synthesis, and Kiko product DB persistence. Use when the user says /viral-scout, asks to scout viral formats, run viral content intelligence, resume a viral scout run, or process existing reels into the Kiko scouting product.
user_invocable: true
---

# /viral-scout

Run one command from any repo to capture Instagram Reels for one or more keywords, analyze them, save per-reel results and strategic analysis to the Kiko product DB, then mark the product scouting run completed.

## Entrypoint

```bash
python3 ~/.claude/skills/viral-scout/scripts/run.py --project PROJECT_SLUG --keywords "keyword one, keyword two"
```

## Arguments

- `--project`: required project slug. Must exist in the pipeline Supabase `viral_brief_projects` table.
- `--keywords`: required comma-separated keyword list.
- `--skip-capture`: use an existing `urls.txt` in the run directory.
- `--skip-download`: skip video downloads, ffmpeg thumbnails, and R2 uploads. This degrades screening and video-aware analysis.
- `--max-pages`: RapidAPI pages per keyword. Default: `20`.
- `--runs-root`: local state root. Default: `/tmp/viral-scout-runs/`.
- `--resume-run-id`: explicit product `scouting_runs.id` to resume.
- `--resume-dir`: explicit keyword run directory to resume. Must contain `run_manifest.json` or be paired with `--resume-run-id`.

## Common Commands

Normal run:

```bash
python3 ~/.claude/skills/viral-scout/scripts/run.py --project agree --keywords "corporate comedy"
```

Multiple additive keyword runs:

```bash
python3 ~/.claude/skills/viral-scout/scripts/run.py --project agree --keywords "corporate comedy,wfh life"
```

Resume an interrupted run:

```bash
python3 ~/.claude/skills/viral-scout/scripts/run.py --project agree --keywords "corporate comedy" --resume-run-id RUN_ID
```

Resume from a known directory:

```bash
python3 ~/.claude/skills/viral-scout/scripts/run.py --project agree --keywords "corporate comedy" --resume-dir /tmp/viral-scout-runs/agree/RUN_ID/corporate-comedy
```

Process existing URLs:

```bash
python3 ~/.claude/skills/viral-scout/scripts/run.py --project agree --keywords "corporate comedy" --skip-capture --resume-dir /tmp/viral-scout-runs/agree/RUN_ID/corporate-comedy
```

Fast degraded run without downloads:

```bash
python3 ~/.claude/skills/viral-scout/scripts/run.py --project agree --keywords "corporate comedy" --skip-download
```

## Workflow

The Python entrypoint handles the full lifecycle:

1. Run preflight checks for Python packages, credentials, and binaries.
2. Load the project and brand context from pipeline Supabase.
3. Create a new product `scouting_runs` row by default. Fresh invocations are additive.
4. Capture URLs via RapidAPI unless `--skip-capture` is set.
5. Run Phase 2: download, relevance screening, media enrichment, high-performer flagging, creator enrichment, corpus expansion, thumbnails/R2 upload, Gemini per-reel analysis.
6. Write per-reel rows to product `scouting_results`.
7. Run Phase 3 strategic synthesis with bundled prompt fallback if Langfuse is unavailable.
8. Write `strategic_analysis_v4.json` to product `scouting_runs.strategic_analysis`.
9. Mark `scouting_runs.status='completed'` only after per-reel rows and strategic analysis are persisted.

## Local State

Run directories use:

```text
/tmp/viral-scout-runs/{project_slug}/{run_id}/{keyword_slug}/
```

Checkpoint files:

```text
urls.txt
screened.json
enriched.json
flagged.json
gemini_analyses.json
creators.json
expanded.json
pipeline_output.json
strategic_analysis_v4.json
run_manifest.json
```

On explicit resume, completed steps are skipped based on these files.

## Credentials

Loaded from `~/.credentials/secrets.env` or the shell environment.

Required for normal runs:

```text
RAPIDAPI_KEY
GEMINI_API_KEY
SUPABASE_URL
SUPABASE_KEY
KIKO_SUPABASE_URL
KIKO_SUPABASE_SERVICE_KEY
R2_ACCESS_KEY_ID
R2_SECRET_ACCESS_KEY
R2_ENDPOINT
R2_SCOUTING_BUCKET
R2_SCOUTING_PUBLIC_URL
```

Optional:

```text
LANGFUSE_IG_SCOUTING_PUBLIC_KEY
LANGFUSE_IG_SCOUTING_SECRET_KEY
```

If Langfuse is not configured or prompt fetch fails, the skill uses bundled prompt files from `prompts/`.

## Error Handling

- Missing credentials or packages fail fast in preflight.
- Missing `yt-dlp` or `ffmpeg` fails normal runs. With `--skip-download`, the run proceeds with a degradation warning.
- Individual reel failures are skipped and checkpoint files preserve progress.
- Phase 3 failure leaves the product run non-completed or failed; completion is not triggered.
- Duplicate normal invocations create new product runs. Reuse is explicit through `--resume-run-id` or `--resume-dir`.
