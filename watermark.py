"""One-time watermarking of study materials already stored in Backblaze B2."""
import argparse
import hashlib
import io
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from botocore.exceptions import ClientError
from docx import Document
from PIL import Image, ImageOps
from pypdf import PdfReader
from sqlalchemy import or_
from werkzeug.datastructures import FileStorage

from app import create_app
from app.extensions import db
from app.models.material import Material
from app.utils.helpers import detect_material_type, get_b2_client, watermark_material

MARKER = "academx-watermarked"
KEPT_HEADERS = ("ContentType", "ContentDisposition", "ContentEncoding", "CacheControl", "Metadata")
log = logging.getLogger("watermark_existing")


def parse_cutoff(value):
    """Return naive UTC, matching how Material.uploaded_at is stored."""
    cutoff = datetime.fromisoformat(value)
    if cutoff.tzinfo:
        cutoff = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
    return cutoff


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def check_key(key):
    if key.startswith("/") or ".." in key.split("/") or "\\" in key:
        raise ValueError("Unsafe object key")


def collect_objects(cutoff):
    """Map each stored B2 key to a description of the material rows using it."""
    materials = (
        Material.query
        .filter(or_(Material.uploaded_at < cutoff, Material.uploaded_at.is_(None)))
        .order_by(Material.id)
        .all()
    )
    objects, links = {}, 0
    for material in materials:
        keys = (("file", material.file_path), ("preview", material.preview_path))
        stored = [(role, key) for role, key in keys if key and not key.startswith(("http://", "https://"))]
        if not stored:
            links += 1
        for role, key in stored:
            objects.setdefault(key, f"id={material.id} status={material.status} {role} uploaded={material.uploaded_at}")
    db.session.remove()
    return objects, links


def head_object(s3, bucket, key):
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}:
            return None
        raise


def download(s3, bucket, key):
    body = s3.get_object(Bucket=bucket, Key=key)["Body"]
    try:
        return body.read()
    finally:
        body.close()


def drop_expect_header(params, **kwargs):
    # Same B2 workaround as save_file. Must return None, or botocore treats it as the response.
    params["headers"].pop("Expect", None)


def upload(s3, bucket, key, data, headers):
    extra = {name: value for name, value in headers.items() if value}
    s3.upload_fileobj(io.BytesIO(data), bucket, key, ExtraArgs=extra)


def watermark_and_validate(data):
    """Return watermarked bytes, raising unless the result is a sound replacement."""
    source = FileStorage(stream=io.BytesIO(data), filename="source.docx")
    kind = detect_material_type(source)
    if not kind:
        raise ValueError("Not a valid PDF, JPG, PNG or DOCX file")
    result = watermark_material(source, kind).stream.read()
    if not result or result == data:
        raise ValueError("Watermarking produced no change")

    if kind == "pdf":
        before, after = PdfReader(io.BytesIO(data)), PdfReader(io.BytesIO(result))
        if before.is_encrypted:
            before.decrypt("")
        if len(before.pages) != len(after.pages):
            raise ValueError("Page count changed")
    elif kind == "docx":
        if detect_material_type(FileStorage(stream=io.BytesIO(result), filename="result.docx")) != "docx":
            raise ValueError("Output is not a valid DOCX")
        if len(Document(io.BytesIO(data)).element.body) != len(Document(io.BytesIO(result)).element.body):
            raise ValueError("Document body changed")
    else:
        with Image.open(io.BytesIO(data)) as before, Image.open(io.BytesIO(result)) as after:
            after.load()
            expected_format = "JPEG" if kind == "jpg" else "PNG"
            if after.format != expected_format or after.size != ImageOps.exif_transpose(before).size:
                raise ValueError("Image format or dimensions changed")
    return result


class State:
    def __init__(self, directory, bucket):
        self.path = directory / "state.json"
        self.data = {"bucket": bucket, "objects": {}}
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data["bucket"] != bucket:
                raise SystemExit(f"{self.path} belongs to bucket {self.data['bucket']}, not {bucket}")
        self.objects = self.data["objects"]

    def update(self, key, **fields):
        self.objects.setdefault(key, {}).update(fields)
        write_atomic(self.path, json.dumps(self.data, indent=2).encode("utf-8"))


def process(s3, bucket, key, state, originals):
    """Back up, watermark and replace one object. Returns 'done', 'skipped' or 'missing'."""
    check_key(key)
    head = head_object(s3, bucket, key)
    if head is None:
        state.update(key, status="missing")
        return "missing"
    entry = state.objects.get(key, {})

    if head.get("Metadata", {}).get(MARKER):
        if entry and entry.get("status") != "done":
            # An earlier run uploaded this but stopped before confirming it.
            if sha256(download(s3, bucket, key)) != entry.get("new_sha256"):
                raise ValueError("Marked object does not match the expected output; check it by hand")
            state.update(key, status="done", error=None)
        return "skipped"

    original = download(s3, bucket, key)
    if sha256(original) == entry.get("new_sha256"):
        state.update(key, status="done", error=None)
        return "skipped"

    backup = originals / key
    if backup.exists():
        if backup.read_bytes() != original:
            raise ValueError("Existing backup differs from the object in B2; not overwriting either")
    else:
        write_atomic(backup, original)
        if backup.read_bytes() != original:
            raise OSError("Backup verification failed")

    result = watermark_and_validate(original)
    headers = {name: head.get(name) for name in KEPT_HEADERS}
    state.update(key, status="uploading", original_sha256=sha256(original),
                 new_sha256=sha256(result), headers=headers, error=None)
    marked = dict(headers, Metadata={**head.get("Metadata", {}), MARKER: "1"})
    upload(s3, bucket, key, result, marked)

    if download(s3, bucket, key) != result:
        upload(s3, bucket, key, original, headers)
        raise OSError("Uploaded object did not match; the original was re-uploaded")
    state.update(key, status="done")
    return "done"


def restore(s3, bucket, state, originals):
    failed = 0
    for key, entry in state.objects.items():
        if not entry.get("new_sha256"):
            continue
        try:
            original = (originals / key).read_bytes()
            if sha256(original) != entry["original_sha256"]:
                raise ValueError("Backup is damaged")
            current = download(s3, bucket, key)
            if current != original:
                if sha256(current) != entry["new_sha256"]:
                    raise ValueError("Object changed since migration; not overwriting")
                upload(s3, bucket, key, original, entry["headers"])
                if download(s3, bucket, key) != original:
                    raise OSError("Restore verification failed")
            state.update(key, status="restored")
            log.info("RESTORED %s", key)
        except Exception:
            failed += 1
            log.exception("FAILED to restore %s", key)
    log.info("Restore finished with %d failure(s)", failed)
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="list eligible files, change nothing")
    mode.add_argument("--execute", action="store_true", help="start the migration")
    mode.add_argument("--resume", action="store_true", help="continue, retrying failures")
    mode.add_argument("--restore", action="store_true", help="put the backed-up originals back")
    parser.add_argument("--before", type=parse_cutoff,
                        help="only materials uploaded before this time (UTC unless an offset is given)")
    parser.add_argument("--backup-dir", type=Path, default=Path.home() / "academx-watermark-backup")
    parser.add_argument("--limit", type=int, help="replace at most this many files in this run")
    args = parser.parse_args()
    if not args.restore and not args.before:
        parser.error("--before is required")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])
    app = create_app()
    with app.app_context():
        bucket = app.config["B2_BUCKET_NAME"]
        s3 = get_b2_client()
        s3.meta.events.register("before-call.s3", drop_expect_header)
        log.info("Database host: %s | B2 bucket: %s", db.engine.url.host, bucket)

        directory = args.backup_dir.expanduser().resolve()
        originals = directory / "originals"
        state_exists = (directory / "state.json").exists()
        if args.execute and state_exists:
            parser.error(f"A migration already exists in {directory}; use --resume")
        if (args.resume or args.restore) and not state_exists:
            parser.error(f"No migration state in {directory}")

        if not args.dry_run:
            directory.mkdir(parents=True, exist_ok=True)
            file_log = logging.FileHandler(directory / "migration.log", encoding="utf-8")
            file_log.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            log.addHandler(file_log)
            state = State(directory, bucket)
            if args.restore:
                return restore(s3, bucket, state, originals)

        objects, links = collect_objects(args.before)
        log.info("%d stored file(s) found; %d material(s) without a stored file (external links) skipped",
                 len(objects), links)
        counts = {"eligible": 0, "done": 0, "skipped": 0, "missing": 0, "failed": 0}

        for key, label in objects.items():
            if args.limit and counts["done"] + counts["failed"] >= args.limit:
                log.info("Limit reached; run --resume to continue")
                break
            try:
                if args.dry_run:
                    check_key(key)
                    head = head_object(s3, bucket, key)
                    if head is None:
                        outcome = "missing"
                    elif head.get("Metadata", {}).get(MARKER):
                        outcome = "skipped"
                    else:
                        outcome = "eligible"
                else:
                    outcome = process(s3, bucket, key, state, originals)
                counts[outcome] += 1
                level = logging.ERROR if outcome == "missing" else logging.INFO
                log.log(level, "%s %s [%s]", outcome.upper(), key, label)
            except Exception as error:
                counts["failed"] += 1
                log.exception("FAILED %s [%s]", key, label)
                if not args.dry_run:
                    state.update(key, status="failed", error=str(error))

        log.info("Summary: %s", ", ".join(f"{name}={count}" for name, count in counts.items()))
        if counts["failed"] or counts["missing"]:
            log.error("NOT fully successful: review the FAILED and MISSING entries above")
            return 1
        return 0


if __name__ == "__main__":
    sys.exit(main())
