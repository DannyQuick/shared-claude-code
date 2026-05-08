#!/usr/bin/env python3
"""Preflight checks for viral-scout runs."""

import argparse
import importlib
import shutil

import config

REQUIRED_IMPORTS = {
    "requests": "requests",
    "google.generativeai": "google-generativeai",
    "boto3": "boto3",
    "yt_dlp": "yt-dlp",
}

OPTIONAL_IMPORTS = {
    "langfuse": "langfuse",
}


def check_imports():
    missing = []
    for module, package in REQUIRED_IMPORTS.items():
        try:
            importlib.import_module(module)
        except Exception:
            missing.append(package)

    optional_missing = []
    for module, package in OPTIONAL_IMPORTS.items():
        try:
            importlib.import_module(module)
        except Exception:
            optional_missing.append(package)

    return missing, optional_missing


def check_binaries(skip_download=False):
    missing = []
    for binary in ("yt-dlp", "ffmpeg"):
        if not shutil.which(binary):
            missing.append(binary)

    if missing and skip_download:
        print("WARNING: --skip-download selected; missing video binaries are allowed:")
        for binary in missing:
            print(f"  - {binary}")
        print(
            "WARNING: screening, thumbnails, R2 video uploads, and video-aware "
            "Gemini analysis are degraded without downloads."
        )
        return []
    return missing


def run_preflight(skip_capture=False, skip_download=False):
    print("Preflight: checking Python packages")
    missing_imports, optional_missing = check_imports()
    if missing_imports:
        print("ERROR: Missing required Python packages:")
        for package in sorted(set(missing_imports)):
            print(f"  - {package}")
        print("Install with: python3 -m pip install -r ~/.claude/skills/viral-scout/requirements.txt")
        raise SystemExit(1)
    if optional_missing:
        print("WARNING: Optional package missing; Langfuse tracing will be disabled:")
        for package in sorted(set(optional_missing)):
            print(f"  - {package}")

    print("Preflight: checking credentials")
    config.validate_credentials(skip_capture=skip_capture, skip_download=skip_download)

    print("Preflight: checking system binaries")
    missing_binaries = check_binaries(skip_download=skip_download)
    if missing_binaries:
        print("ERROR: Missing required system binaries:")
        for binary in missing_binaries:
            print(f"  - {binary}")
        print("Install ffmpeg and yt-dlp, or rerun with --skip-download for degraded output.")
        raise SystemExit(1)

    if not config.LANGFUSE_PUBLIC_KEY or not config.LANGFUSE_SECRET_KEY:
        print("Langfuse credentials not configured; using bundled prompt files.")

    print("Preflight passed.")
    return True


def main():
    parser = argparse.ArgumentParser(description="Run viral-scout preflight checks")
    parser.add_argument("--skip-capture", action="store_true")
    parser.add_argument("--skip-download", action="store_true")
    args = parser.parse_args()
    run_preflight(skip_capture=args.skip_capture, skip_download=args.skip_download)


if __name__ == "__main__":
    main()
