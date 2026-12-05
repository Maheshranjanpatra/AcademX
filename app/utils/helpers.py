import boto3
import io
import os
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path
from shutil import which as shutil_which
from botocore.config import Config as BotoConfig
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from flask import current_app
from PIL import Image, ImageDraw, ImageFont, ImageOps, JpegImagePlugin
from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from werkzeug.datastructures import FileStorage
from app.utils.validators import YOUTUBE_ID_RE

WATERMARK_TEXT = "AcademX"
WATERMARK_OPACITY = 0.16
WATERMARK_ANGLE = 35
MAX_IMAGE_PIXELS = 40_000_000


def detect_material_type(file_storage):
    filename = (file_storage.filename or "").lower()
    extension = os.path.splitext(filename)[1].lstrip(".")
    file_storage.stream.seek(0)
    signature = file_storage.stream.read(8)
    file_storage.stream.seek(0)
    if signature.startswith(b"%PDF-"):
        return "pdf"
    if signature.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if signature == b"\x89PNG\r\n\x1a\n":
        return "png"
    if signature.startswith(b"PK\x03\x04") and extension == "docx":
        try:
            with zipfile.ZipFile(file_storage.stream) as archive:
                entries = archive.infolist()
                if (
                    len(entries) <= 500
                    and sum(item.file_size for item in entries) <= 100 * 1024 * 1024
                    and "[Content_Types].xml" in archive.namelist()
                    and "word/document.xml" in archive.namelist()
                ):
                    return "docx"
        except (OSError, zipfile.BadZipFile, RuntimeError):
            return None
        finally:
            file_storage.stream.seek(0)
    return None


def _watermark_stamp():
    """Build the transparent diagonal stamp: AcademX logo followed by the name."""
    logo_path = Path(current_app.static_folder) / "images" / "icon-512.png"
    with Image.open(logo_path) as source:
        logo = source.convert("RGBA").resize((300, 300), Image.LANCZOS)

    font = ImageFont.load_default(size=220)
    left, top, right, bottom = font.getbbox(WATERMARK_TEXT)
    gap = 50
    stamp = Image.new("RGBA", (logo.width + gap + right - left, logo.height), (0, 0, 0, 0))
    stamp.alpha_composite(logo)
    ImageDraw.Draw(stamp).text(
        (logo.width + gap - left, (stamp.height - (bottom - top)) // 2 - top),
        WATERMARK_TEXT,
        font=font,
        fill=(15, 49, 87, 255),
        stroke_width=3,
        stroke_fill=(15, 49, 87, 255),
    )
    stamp.putalpha(stamp.getchannel("A").point(lambda value: round(value * WATERMARK_OPACITY)))
    return stamp.rotate(WATERMARK_ANGLE, resample=Image.BICUBIC, expand=True)


def _fit_stamp(stamp, width, height):
    """Largest stamp size that fits within 80% of a width x height area."""
    scale = min(width * 0.8 / stamp.width, height * 0.8 / stamp.height)
    return stamp.width * scale, stamp.height * scale


def _watermark_image(data, stamp):
    with Image.open(io.BytesIO(data)) as source:
        if source.width * source.height > MAX_IMAGE_PIXELS:
            raise ValueError("Image dimensions are too large to watermark")
        if getattr(source, "is_animated", False) and source.format == "PNG":
            raise ValueError("Animated PNG files cannot be watermarked")

        # MPO is the multi-picture JPEG variant produced by some phone cameras.
        is_jpeg = source.format in {"JPEG", "MPO"}
        options = {}
        if source.info.get("dpi"):
            options["dpi"] = source.info["dpi"]
        if source.mode in {"RGB", "RGBA", "P"} and source.info.get("icc_profile"):
            options["icc_profile"] = source.info["icc_profile"]
        if is_jpeg:
            if source.mode == "RGB":
                # Reuse the original compression settings to keep quality and size close.
                options["qtables"] = source.quantization
                options["subsampling"] = JpegImagePlugin.get_sampling(source)
            else:
                options["quality"] = 95

        image = ImageOps.exif_transpose(source)
        if image.mode.startswith("I"):
            image = image.point(lambda value: value / 256).convert("L")
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        image = image.convert("RGBA")

    width, height = (max(1, round(side)) for side in _fit_stamp(stamp, image.width, image.height))
    image.alpha_composite(
        stamp.resize((width, height), Image.LANCZOS),
        ((image.width - width) // 2, (image.height - height) // 2),
    )

    output = io.BytesIO()
    if is_jpeg:
        image.convert("RGB").save(output, "JPEG", **options)
    else:
        (image if has_alpha else image.convert("RGB")).save(output, "PNG", **options)
    return output.getvalue()


def _watermark_pdf(data, stamp):
    reader = PdfReader(io.BytesIO(data))
    # An empty password opens PDFs that only restrict permissions.
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("Password-protected PDFs cannot be watermarked")

    writer = PdfWriter(clone_from=reader)
    if not writer.pages:
        raise ValueError("PDF has no pages")

    stamp_image = ImageReader(stamp)
    overlays = {}
    for page in writer.pages:
        box = page.cropbox
        left, bottom = float(box.left), float(box.bottom)
        width, height = float(box.width), float(box.height)
        rotation = page.rotation % 360
        size = (height, width) if rotation in (90, 270) else (width, height)

        if size not in overlays:
            buffer = io.BytesIO()
            sheet = canvas.Canvas(buffer, pagesize=size)
            stamp_width, stamp_height = _fit_stamp(stamp, *size)
            sheet.drawImage(
                stamp_image,
                (size[0] - stamp_width) / 2,
                (size[1] - stamp_height) / 2,
                stamp_width,
                stamp_height,
                mask="auto",
            )
            sheet.save()
            overlays[size] = PdfReader(buffer)

        # Map the upright overlay onto the page's own (possibly rotated) coordinates.
        a, b, c, d, e, f = {
            0: (1, 0, 0, 1, 0, 0),
            90: (0, 1, -1, 0, width, 0),
            180: (-1, 0, 0, -1, width, height),
            270: (0, -1, 1, 0, 0, height),
        }[rotation]
        page.merge_transformed_page(
            overlays[size].pages[0],
            Transformation((a, b, c, d, e + left, f + bottom)),
        )
        page.compress_content_streams()

    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _watermark_docx_header(header, stamp_png, width):
    """Place the stamp in a header, centred on the page and behind the text."""
    paragraph = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
    run = paragraph.add_run()
    run.add_picture(io.BytesIO(stamp_png), width=width)
    inline = run._r.find(qn("w:drawing"))[0]

    anchor = parse_xml(
        f'<wp:anchor {nsdecls("wp")} distT="0" distB="0" distL="0" distR="0" simplePos="0" '
        'relativeHeight="0" behindDoc="1" locked="1" layoutInCell="1" allowOverlap="1">'
        '<wp:simplePos x="0" y="0"/>'
        '<wp:positionH relativeFrom="page"><wp:align>center</wp:align></wp:positionH>'
        '<wp:positionV relativeFrom="page"><wp:align>center</wp:align></wp:positionV>'
        '</wp:anchor>'
    )
    # Child order is fixed by the schema: extent, effectExtent, wrap, then the picture.
    anchor.append(inline.find(qn("wp:extent")))
    effect_extent = inline.find(qn("wp:effectExtent"))
    if effect_extent is not None:
        anchor.append(effect_extent)
    anchor.append(parse_xml(f'<wp:wrapNone {nsdecls("wp")}/>'))
    for child in list(inline):
        anchor.append(child)
    inline.getparent().replace(inline, anchor)


def _watermark_docx(data, stamp):
    document = Document(io.BytesIO(data))
    buffer = io.BytesIO()
    stamp.save(buffer, "PNG")
    stamp_png = buffer.getvalue()
    odd_and_even = document.settings.odd_and_even_pages_header_footer

    for index, section in enumerate(document.sections):
        page_width = section.page_width or 7772400
        page_height = section.page_height or 10058400
        width = int(_fit_stamp(stamp, page_width, page_height)[0])
        headers = [section.header]
        if section.different_first_page_header_footer:
            headers.append(section.first_page_header)
        if odd_and_even:
            headers.append(section.even_page_header)
        for header in headers:
            # A linked header inherits the previous section's watermark.
            if index == 0 or not header.is_linked_to_previous:
                _watermark_docx_header(header, stamp_png, width)

    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def watermark_material(file_storage, material_type):
    """Return a watermarked in-memory copy of an upload.

    Raises on any failure so that callers never store the original.
    """
    handlers = {
        "pdf": _watermark_pdf,
        "jpg": _watermark_image,
        "png": _watermark_image,
        "docx": _watermark_docx,
    }
    handler = handlers[material_type]
    file_storage.stream.seek(0)
    data = handler(file_storage.stream.read(), _watermark_stamp())
    file_storage.stream.seek(0)
    return FileStorage(
        stream=io.BytesIO(data),
        filename=file_storage.filename,
        content_type=file_storage.content_type,
    )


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
    converter = shutil_which("libreoffice")
    if detect_material_type(file_storage) != "docx" or not converter:
        return None
    limiter = shutil_which("prlimit")
    if not limiter:
        current_app.logger.warning("Skipping DOCX preview conversion: prlimit is unavailable")
        return None

    file_storage.seek(0)
    with tempfile.TemporaryDirectory(prefix="academx-docx-") as temp_dir:
        source = Path(temp_dir) / "source.docx"
        max_upload_bytes = current_app.config.get("MAX_CONTENT_LENGTH", 25 * 1024 * 1024)
        document = file_storage.stream.read(max_upload_bytes + 1)
        if len(document) > max_upload_bytes:
            current_app.logger.warning("Skipping DOCX preview conversion: source exceeds upload limit")
            return None
        source.write_bytes(document)
        profile = Path(temp_dir) / "profile"
        environment = os.environ.copy()
        environment["HOME"] = temp_dir
        try:
            subprocess.run(
                [
                    limiter,
                    "--as=1073741824",
                    "--cpu=25",
                    "--fsize=104857600",
                    "--",
                    converter,
                    "--headless",
                    f"-env:UserInstallation={profile.as_uri()}",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    temp_dir,
                    str(source),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                env=environment,
            )
        except (OSError, subprocess.SubprocessError):
            current_app.logger.exception("DOCX preview conversion failed for %s", file_storage.filename)
            return None

        converted = Path(temp_dir) / "source.pdf"
        if not converted.exists() or converted.stat().st_size > 100 * 1024 * 1024:
            current_app.logger.warning("DOCX conversion produced no usable preview for %s", file_storage.filename)
            return None

        from werkzeug.datastructures import FileStorage
        with converted.open("rb") as converted_file:
            converted_storage = FileStorage(
                stream=converted_file,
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
    key = f"nymora/{subfolder}/{uuid.uuid4().hex}_{safe_name}"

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
