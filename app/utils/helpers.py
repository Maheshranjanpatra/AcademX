import boto3
import time
import os
import subprocess
import tempfile
from pathlib import Path
from shutil import which as shutil_which
from botocore.config import Config as BotoConfig
from flask import current_app
from app.utils.validators import YOUTUBE_ID_RE


def detect_material_type(file_storage):
    filename = (file_storage.filename or "").lower()
    extension = os.path.splitext(filename)[1].lstrip(".")
    if extension == "jpeg":
        extension = "jpg"
    if extension in {"pdf", "jpg", "png", "docx"}:
        return extension

    content_type = (file_storage.mimetype or "").lower()
    mapping = {
        "application/pdf": "pdf",
        "image/jpeg": "jpg",
        "image/png": "png",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    }
    return mapping.get(content_type)


def get_b2_client():
    return boto3.client(
        "s3",
        endpoint_url=current_app.config["B2_ENDPOINT"],
        aws_access_key_id=current_app.config["B2_KEY_ID"],
        aws_secret_access_key=current_app.config["B2_APPLICATION_KEY"],
        config=BotoConfig(signature_version="s3v4"),
        region_name=current_app.config["B2_REGION"],
    )


def convert_docx_to_pdf(file_storage, subfolder):
    """Convert a DOCX using LibreOffice and upload the generated PDF."""
    if detect_material_type(file_storage) != "docx" or not shutil_which("libreoffice"):
        return None

    file_storage.seek(0)
    with tempfile.TemporaryDirectory(prefix="academx-docx-") as temp_dir:
        source = Path(temp_dir) / "source.docx"
        source.write_bytes(file_storage.read())
        try:
            subprocess.run(
                ["libreoffice", "--headless", "--convert-to", "pdf", "--outdir", temp_dir, str(source)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        converted = Path(temp_dir) / "source.pdf"
        if not converted.exists():
            return None

        from werkzeug.datastructures import FileStorage
        converted_storage = FileStorage(
            stream=converted.open("rb"),
            filename="preview.pdf",
            content_type="application/pdf",
        )
        return save_file(converted_storage, subfolder)

def save_file(file_storage, subfolder):
    """Upload file to Backblaze B2 (S3-compatible).
    Returns a presigned public URL that expires in 7 days.
    (Regenerated on each page load for security.)"""
    s3 = get_b2_client()
    def _no_expect(params, **kwargs):
        params["headers"].pop("Expect", None)
    s3.meta.events.register("before-call.s3", _no_expect)

    bucket = current_app.config["B2_BUCKET_NAME"]

    # Build unique key
    filename = file_storage.filename or "file"
    safe_name = "".join(
        c if c.isalnum() or c in "._-" else "_" for c in filename
    )
    key = f"nymora/{subfolder}/{int(time.time())}_{safe_name}"

    file_storage.seek(0)

    s3.upload_fileobj(
        file_storage,
        bucket,
        key,
        ExtraArgs={
            "ContentType": file_storage.content_type or "application/octet-stream"
        },
    )

    return key

def extract_youtube_id(value):
    """Extracts an 11-char YouTube ID from a raw ID or full URL. Returns None if not found."""
    if not value:
        return None
    match = YOUTUBE_ID_RE.search(value)
    return match.group(1) if match else None

def get_streak_animation(streak):
    """Maps a Streak object's state to the dashboard animation filename.
    Returns None if nothing should play this load."""
    if streak is None:
        return None
    if streak.egg_stage == "hatched":
        return "egg_hatch.mp4"
    elif streak.egg_stage == "cracking":
        return "egg_crack.mp4"
    elif streak.current_streak == 1:
        return "lay_egg.mp4"
    return None


def format_duration(seconds):
    if not seconds:
        return ""
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def youtube_thumbnail_url(youtube_id, quality="hqdefault"):
    if not youtube_id:
        return None
    return f"https://img.youtube.com/vi/{youtube_id}/{quality}.jpg"


def register_template_filters(app):
    app.jinja_env.filters["format_duration"] = format_duration
    app.jinja_env.filters["youtube_thumbnail"] = youtube_thumbnail_url

def get_progress_animation(done, total):
    """Maps playlist completion % to an animation filename (no extension)."""
    if total <= 0 or done <= 0:
        return None
    pct = (done / total) * 100
    if pct >= 100:
        return "egg_hatch"
    elif pct >= 67:
        return "egg_crack_02"
    elif pct >= 34:
        return "egg_crack_01"
    else:
        return "lay_egg"


def get_animation_copy(stage, done=None, total=None):
    """Title + message text for a given animation stage."""
    copy = {
        "lay_egg": ("A New Egg!", "You've started this playlist — your egg is laid."),
        "egg_crack_01": ("It's Cracking!", "Great progress — the egg is starting to crack."),
        "egg_crack_02": ("Almost There!", "The egg is cracking hard — you're close to hatching it."),
        "egg_hatch": ("Playlist Complete!", "Your egg hatched and flew away. Well done!"),
        "warning": ("A Snake is Circling...", "You missed yesterday. Complete a video today or your egg is gone."),
        "killed": ("Your Egg Was Lost", "The snake got to it. Your streak has reset — start a new egg today."),
    }
    title, message = copy.get(stage, ("", ""))
    if done is not None and total is not None and stage in ("lay_egg", "egg_crack_01", "egg_crack_02", "egg_hatch"):
        message += f" ({done}/{total} videos watched)"
    return title, message

def get_file_url(key, expires_in=900):
    """Generate a presigned URL for a B2 file.
    Default expiry: 7 days (604800 seconds)."""
    if not key:
        return None

    if key.startswith("http://") or key.startswith("https://"):
        return key

    s3 = get_b2_client()

    try:
        url = s3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": current_app.config["B2_BUCKET_NAME"],
                "Key": key,
            },
            ExpiresIn=expires_in,
        )
        return url
    except Exception:
        return None
