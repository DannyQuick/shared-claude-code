#!/usr/bin/env python3
"""Shared configuration and credential loading for all pipeline modules."""
import os

# Load credentials from the universal secrets file. Do not load repo-relative .env
# files; this skill is designed to run from any checkout.
SECRETS_PATH = os.path.expanduser("~/.credentials/secrets.env")

for _p in [SECRETS_PATH]:
    if os.path.exists(_p):
        with open(_p) as _f:
            for _line in _f:
                _line = _line.strip()
                if _line.startswith("#") or "=" not in _line:
                    continue
                k, v = _line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"')
                os.environ.setdefault(k, v)

# API keys - loaded from environment only, never hardcoded
RAPIDAPI_KEY = os.environ.get("RAPIDAPI_KEY", "")
RAPIDAPI_HOST = "real-time-instagram-scraper-api1.p.rapidapi.com"
RAPIDAPI_HEADERS = {
    "x-rapidapi-key": RAPIDAPI_KEY,
    "x-rapidapi-host": RAPIDAPI_HOST,
}

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-2.0-flash"  # legacy, kept for backward compat
GEMINI_SCREENING_MODEL = "gemini-2.5-flash"
GEMINI_DEEP_MODEL = "gemini-2.5-pro"

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
SUPABASE_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
}

# Cloudflare R2 (Kiko Scouting)
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_ENDPOINT = os.environ.get("R2_ENDPOINT", "")
R2_BUCKET = os.environ.get("R2_SCOUTING_BUCKET", "")
R2_PUBLIC_URL = os.environ.get("R2_SCOUTING_PUBLIC_URL", "")

# Langfuse (IG Scouting project)
# Map project-specific keys to the standard env vars the Langfuse SDK expects
LANGFUSE_PUBLIC_KEY = os.environ.get("LANGFUSE_IG_SCOUTING_PUBLIC_KEY", os.environ.get("LANGFUSE_PUBLIC_KEY", ""))
LANGFUSE_SECRET_KEY = os.environ.get("LANGFUSE_IG_SCOUTING_SECRET_KEY", os.environ.get("LANGFUSE_SECRET_KEY", ""))
LANGFUSE_HOST = os.environ.get("LANGFUSE_BASE_URL", "https://us.cloud.langfuse.com")

# Set standard env vars so Langfuse SDK auto-init works (e.g. Langfuse() with no args)
if LANGFUSE_PUBLIC_KEY:
    os.environ["LANGFUSE_PUBLIC_KEY"] = LANGFUSE_PUBLIC_KEY
if LANGFUSE_SECRET_KEY:
    os.environ["LANGFUSE_SECRET_KEY"] = LANGFUSE_SECRET_KEY
if LANGFUSE_HOST:
    os.environ["LANGFUSE_HOST"] = LANGFUSE_HOST

# Perplexity (ICP research)
PERPLEXITY_API_KEY = os.environ.get("PERPLEXITY_API_KEY", "")

# Product Supabase (KikoProduct app - oybjimermmfkhbgcisur)
PRODUCT_SUPABASE_URL = os.environ.get("KIKO_SUPABASE_URL", "")
PRODUCT_SUPABASE_KEY = os.environ.get("KIKO_SUPABASE_SERVICE_KEY", "")
PRODUCT_SUPABASE_HEADERS = {
    "apikey": PRODUCT_SUPABASE_KEY,
    "Authorization": f"Bearer {PRODUCT_SUPABASE_KEY}",
    "Content-Type": "application/json",
}

def require_key(name, value):
    """Validate a required key is present, exit with helpful message if not."""
    if not value:
        print(f"ERROR: {name} not set.")
        print(f"Add it to ~/.credentials/secrets.env or export {name}=...")
        raise SystemExit(1)


BASE_REQUIRED_KEYS = {
    "GEMINI_API_KEY": GEMINI_API_KEY,
    "SUPABASE_URL": SUPABASE_URL,
    "SUPABASE_KEY": SUPABASE_KEY,
    "KIKO_SUPABASE_URL": PRODUCT_SUPABASE_URL,
    "KIKO_SUPABASE_SERVICE_KEY": PRODUCT_SUPABASE_KEY,
}

RAPIDAPI_REQUIRED_KEYS = {
    "RAPIDAPI_KEY": RAPIDAPI_KEY,
}

R2_REQUIRED_KEYS = {
    "R2_ACCESS_KEY_ID": R2_ACCESS_KEY_ID,
    "R2_SECRET_ACCESS_KEY": R2_SECRET_ACCESS_KEY,
    "R2_ENDPOINT": R2_ENDPOINT,
    "R2_SCOUTING_BUCKET": R2_BUCKET,
    "R2_SCOUTING_PUBLIC_URL": R2_PUBLIC_URL,
}


def required_credentials(skip_capture=False, skip_download=False):
    """Return the credential names required for this run mode."""
    required = dict(BASE_REQUIRED_KEYS)
    if not skip_capture:
        required.update(RAPIDAPI_REQUIRED_KEYS)

    # Phase 2 enrichment and creator expansion use RapidAPI even when capture is
    # skipped, unless all relevant checkpoints already exist. Keep this strict
    # because the orchestrator cannot know that safely at preflight time.
    if skip_capture:
        required.update(RAPIDAPI_REQUIRED_KEYS)

    if not skip_download:
        required.update(R2_REQUIRED_KEYS)
    return required


def missing_credentials(skip_capture=False, skip_download=False):
    """Return missing credential names for this run mode without exposing values."""
    return [
        name
        for name, value in required_credentials(skip_capture, skip_download).items()
        if not value
    ]


def validate_credentials(skip_capture=False, skip_download=False):
    """Raise SystemExit if required credentials for the selected mode are missing."""
    missing = missing_credentials(skip_capture=skip_capture, skip_download=skip_download)
    if missing:
        print("ERROR: Missing required credentials:")
        for name in missing:
            print(f"  - {name}")
        print(f"Add them to {SECRETS_PATH} or export them in the shell.")
        raise SystemExit(1)
    return True


if __name__ == "__main__":
    validate_credentials()
    print("All required credentials are present.")
