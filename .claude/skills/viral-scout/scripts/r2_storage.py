#!/usr/bin/env python3
"""R2 storage module for scouting pipeline - uploads thumbnails and videos to Cloudflare R2."""

import os
from pathlib import Path

import boto3

import config

R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_ENDPOINT = os.environ.get("R2_ENDPOINT", "")
R2_BUCKET = os.environ.get("R2_SCOUTING_BUCKET", "")
R2_PUBLIC_URL = os.environ.get("R2_SCOUTING_PUBLIC_URL", "")


def _client():
    config.require_key("R2_ACCESS_KEY_ID", R2_ACCESS_KEY_ID)
    config.require_key("R2_SECRET_ACCESS_KEY", R2_SECRET_ACCESS_KEY)
    config.require_key("R2_ENDPOINT", R2_ENDPOINT)
    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
    )


def upload_file(local_path, r2_key, content_type=None):
    """Upload a single file to R2. Returns the public URL."""
    s3 = _client()
    extra = {}
    if content_type:
        extra["ContentType"] = content_type
    s3.upload_file(str(local_path), R2_BUCKET, r2_key, ExtraArgs=extra)
    return f"{R2_PUBLIC_URL}/{r2_key}"


def upload_thumbs(thumbs_dir, keyword):
    """Upload all .jpg thumbnails from a directory to R2 at {keyword}/thumbs/."""
    thumbs_dir = Path(thumbs_dir)
    if not thumbs_dir.exists():
        return 0
    s3 = _client()
    uploaded = 0
    for thumb in sorted(thumbs_dir.glob("*.jpg")):
        r2_key = f"{keyword}/thumbs/{thumb.name}"
        try:
            s3.upload_file(str(thumb), R2_BUCKET, r2_key, ExtraArgs={"ContentType": "image/jpeg"})
            uploaded += 1
        except Exception as e:
            print(f"  Failed to upload {thumb.name}: {e}")
    print(f"  Uploaded {uploaded} thumbnails to R2")
    return uploaded


def upload_videos(videos_dir, keyword):
    """Upload all .mp4 videos from a directory to R2 at {keyword}/videos/."""
    videos_dir = Path(videos_dir)
    if not videos_dir.exists():
        return 0
    s3 = _client()
    uploaded = 0
    for video in sorted(videos_dir.glob("*.mp4")):
        r2_key = f"{keyword}/videos/{video.name}"
        try:
            s3.upload_file(str(video), R2_BUCKET, r2_key, ExtraArgs={"ContentType": "video/mp4"})
            uploaded += 1
        except Exception as e:
            print(f"  Failed to upload {video.name}: {e}")
    print(f"  Uploaded {uploaded} videos to R2")
    return uploaded


def upload_avatars(avatars_dir, keyword):
    """Upload avatar images to R2 at {keyword}/avatars/."""
    avatars_dir = Path(avatars_dir)
    if not avatars_dir.exists():
        return 0
    s3 = _client()
    uploaded = 0
    for avatar in sorted(avatars_dir.glob("*.jpg")):
        r2_key = f"{keyword}/avatars/{avatar.name}"
        try:
            s3.upload_file(str(avatar), R2_BUCKET, r2_key, ExtraArgs={"ContentType": "image/jpeg"})
            uploaded += 1
        except Exception as e:
            print(f"  Failed to upload {avatar.name}: {e}")
    print(f"  Uploaded {uploaded} avatars to R2")
    return uploaded


def get_thumb_base_url(keyword):
    """Return the public base URL for thumbnails of a keyword."""
    return f"{R2_PUBLIC_URL}/{keyword}/thumbs/"


def get_video_base_url(keyword):
    """Return the public base URL for videos of a keyword."""
    return f"{R2_PUBLIC_URL}/{keyword}/videos/"


def get_avatar_base_url(keyword):
    """Return the public base URL for avatars of a keyword."""
    return f"{R2_PUBLIC_URL}/{keyword}/avatars/"


if __name__ == "__main__":
    import sys
    keyword = sys.argv[1] if len(sys.argv) > 1 else "test"
    print(f"Thumb base: {get_thumb_base_url(keyword)}")
    print(f"Video base: {get_video_base_url(keyword)}")
    print(f"Bucket: {R2_BUCKET}")
    print(f"Endpoint: {R2_ENDPOINT}")
