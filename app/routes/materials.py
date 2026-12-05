from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app, Response, jsonify
from flask_login import login_required, current_user
from sqlalchemy import or_
from botocore.exceptions import ClientError
from app.extensions import db
from app.models.material import Material
from app.models.paper import Paper
from app.models.video import Playlist
from app.models.user import User
from app.forms.materials import MaterialUploadForm
from app.utils.helpers import save_file, detect_material_type, convert_docx_to_pdf, get_b2_client, watermark_material
from app.utils.telegram import notify_upload

materials_bp = Blueprint("materials", __name__)
def _uploader_display(user):
    """Best-effort display name — works regardless of which field your User model uses."""
    for attr in ("username", "name", "full_name", "email"):
        v = getattr(user, attr, None)
        if v:
            return str(v)
    return f"User#{getattr(user, 'id', '?')}"

@materials_bp.route("/")
def list_materials():
    q = request.args.get("q", "").strip()
    subject = request.args.get("subject")
    category = request.args.get("category")
    sort = request.args.get("sort", "newest")
    page_number = request.args.get("page", 1, type=int)

    query = Material.query.filter_by(status="approved")
    if q:
        query = query.filter(or_(Material.title.ilike(f"%{q}%"), Material.subject.ilike(f"%{q}%"), Material.description.ilike(f"%{q}%")))
    if subject:
        query = query.filter_by(subject=subject)
    if category:
        query = query.filter_by(category=category)

    if sort == "oldest":
        query = query.order_by(Material.uploaded_at.asc(), Material.id.asc())
    elif sort == "alphabetical":
        query = query.order_by(Material.title.asc(), Material.id.asc())
    else:
        sort = "newest"
        query = query.order_by(Material.uploaded_at.desc(), Material.id.desc())

    materials_page = query.paginate(page=page_number, per_page=12, error_out=False)
    subjects = [row[0] for row in db.session.query(Material.subject).filter(Material.status == "approved", Material.subject.isnot(None)).distinct().order_by(Material.subject).all()]
    categories = [row[0] for row in db.session.query(Material.category).filter(Material.status == "approved", Material.category.isnot(None)).distinct().order_by(Material.category).all()]
    return render_template(
        "materials_list.html",
        materials=materials_page.items,
        materials_page=materials_page,
        subjects=subjects,
        categories=categories,
        sort=sort,
    )


@materials_bp.route("/<int:material_id>")
@login_required
def material_details(material_id):
    material = db.session.get(Material, material_id)
    if material is None or material.status != "approved":
        abort(404)
    uploader = db.session.get(User, material.uploaded_by)
    return render_template(
        "material_details.html",
        material=material,
        uploader=uploader,
        material_type=material.file_format.upper() if material.file_format != "link" else "External URL",
        file_size=material.file_size_bytes,
        conversion_failed=material.file_format == "docx" and not material.preview_path,
    )


@materials_bp.route("/<int:material_id>/read")
@login_required
def read_material(material_id):
    material = db.session.get(Material, material_id)
    if material is None or material.status != "approved":
        abort(404)
    if material.file_url:
        if not material.file_url.lower().startswith("https://"):
            abort(404)
        return redirect(material.file_url)
    if not material.file_path:
        abort(404)
    return render_template("material_reader.html", material=material)


def _stream_material(material, key, attachment=False, filename=None):
    if not key or key.startswith(("http://", "https://", "/")) or ".." in key.split("/") or "\\" in key:
        abort(404)

    range_header = request.headers.get("Range")
    status_code = 200
    content_range = None

    try:
        s3 = get_b2_client()
        bucket = current_app.config["B2_BUCKET_NAME"]
        if range_header and request.range and request.range.units == "bytes":
            file_size = s3.head_object(Bucket=bucket, Key=key)["ContentLength"]
            byte_range = request.range.range_for_length(file_size)
            if byte_range is None:
                return Response(status=416, headers={"Content-Range": f"bytes */{file_size}"})
            start, end = byte_range
            result = s3.get_object(Bucket=bucket, Key=key, Range=f"bytes={start}-{end - 1}")
            status_code = 206
            content_range = f"bytes {start}-{end - 1}/{file_size}"
        else:
            result = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as error:
        error_code = error.response.get("Error", {}).get("Code")
        if error_code in {"NoSuchKey", "NotFound", "404"}:
            abort(404)
        current_app.logger.exception("Unable to retrieve study material %s from B2", material.id)
        abort(502)
    except Exception:
        current_app.logger.exception("Unable to retrieve study material %s from B2", material.id)
        abort(502)

    body = result["Body"]
    content_type = "application/pdf" if key == material.preview_path and material.preview_path else {
        "pdf": "application/pdf",
        "jpg": "image/jpeg",
        "png": "image/png",
        "jpeg": "image/jpeg",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }.get(material.file_format, "application/octet-stream")
    response = Response(
        body.iter_chunks(chunk_size=64 * 1024),
        status=status_code,
        mimetype=content_type,
        direct_passthrough=True,
    )
    response.headers["Accept-Ranges"] = "bytes"
    response.headers["Content-Length"] = str(result["ContentLength"])
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{filename}"' if attachment else "inline"
    )
    response.headers["Cache-Control"] = "private, no-store"
    if content_range:
        response.headers["Content-Range"] = content_range
    response.call_on_close(body.close)
    return response


@materials_bp.route("/<int:material_id>/file")
@login_required
def material_file(material_id):
    material = db.session.get(Material, material_id)
    if material is None or material.status != "approved":
        abort(404)
    key = material.preview_path or material.file_path
    return _stream_material(material, key)


@materials_bp.route("/<int:material_id>/download-original")
@login_required
def download_original_material(material_id):
    material = db.session.get(Material, material_id)
    if material is None or material.status != "approved" or material.file_url:
        abort(404)
    from werkzeug.utils import secure_filename
    extension = "jpeg" if material.file_format == "jpg" else material.file_format
    filename = secure_filename(f"{material.title}.{extension}")
    return _stream_material(material, material.file_path, attachment=True, filename=filename)


@materials_bp.route("/upload", methods=["GET", "POST"])
@login_required
def upload_material():
    form = MaterialUploadForm()

    if form.validate_on_submit():
        if form.file.data:
            material_type = detect_material_type(form.file.data)
            if not material_type:
                form.file.errors.append("File signature does not match an allowed material format.")
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify(errors={"file": form.file.errors}), 422
                return render_template("materials_upload.html", form=form), 422
            try:
                watermarked = watermark_material(form.file.data, material_type)
            except Exception:
                current_app.logger.exception("Failed to watermark uploaded study material")
                message = "This file could not be watermarked, so it was not uploaded. Check that it is not damaged or password-protected."
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify(errors={"file": [message]}), 422
                form.file.errors = [message]
                return render_template("materials_upload.html", form=form), 422
            watermarked.stream.seek(0, 2)
            file_size_bytes = watermarked.stream.tell()
            watermarked.stream.seek(0)
            try:
                relative_path = save_file(watermarked, "materials")
            except Exception:
                current_app.logger.exception("Failed to save uploaded study material")
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify(error="Upload failed while storing the file. Please try again."), 502
                flash("Upload failed while storing the file. Please try again.", "error")
                return render_template("materials_upload.html", form=form), 502
            preview_path = None
            if material_type == "docx":
                try:
                    # boto3 closes the stream it uploads, so watermark a fresh copy for the preview.
                    preview_source = watermark_material(form.file.data, material_type)
                    preview_path = convert_docx_to_pdf(preview_source, "materials")
                except Exception:
                    current_app.logger.exception("Failed to store DOCX preview; keeping original document")
            material = Material(
                uploaded_by=current_user.id,
                title=form.title.data,
                description=form.description.data,
                material_type=material_type,
                preview_path=preview_path,
                file_size_bytes=file_size_bytes,
                category=form.category.data,
                file_path=relative_path,
                subject=form.subject.data,
                status="pending",
            )
        elif form.file_url.data:
            material = Material(
                uploaded_by=current_user.id,
                title=form.title.data,
                description=form.description.data,
                material_type="link",
                category=form.category.data,
                file_url=form.file_url.data,
                subject=form.subject.data,
                status="pending",
            )
        else:
            message = "Provide exactly one upload method: a file or an HTTPS external URL."
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify(error=message), 422
            flash(message, "error")
            return render_template("materials_upload.html", form=form), 422

        db.session.add(material)
        db.session.commit()
        notify_upload(
            uploader=_uploader_display(current_user),
            item_type=f"Study Material ({material.material_type.upper()})" if material.material_type != "link" else "External Link",
            title=material.title or "(untitled)",
            link=url_for("admin.materials", status="pending", _external=True),
        )
        conversion_failed = material.file_format == "docx" and not material.preview_path
        message = "Material uploaded successfully and is awaiting admin approval."
        if conversion_failed:
            message += " DOCX preview conversion failed; the original file is available for download."
        flash(message, "warning" if conversion_failed else "success")
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(
                success=True,
                message=message,
                redirect=url_for("materials.my_uploads"),
                conversion_failed=conversion_failed,
            )
        return redirect(url_for("materials.my_uploads"))

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(errors=form.errors), 422
    return render_template("materials_upload.html", form=form), 422 if request.method == "POST" else 200


@materials_bp.route("/my-uploads")
@login_required
def my_uploads():
    """Show everything the current user has uploaded — with filter tabs."""
    filter_type = request.args.get("filter", "all")  # all | playlists | materials | papers

    if filter_type not in {"all", "playlists", "materials", "papers"}:
        filter_type = "all"
    materials_query = Material.query.filter_by(uploaded_by=current_user.id)
    papers_query = Paper.query.filter_by(uploaded_by=current_user.id)
    playlists_query = Playlist.query.filter_by(uploaded_by=current_user.id)
    materials = materials_query.order_by(Material.uploaded_at.desc()).all() if filter_type in {"all", "materials"} else []
    papers = papers_query.order_by(Paper.uploaded_at.desc()).all() if filter_type in {"all", "papers"} else []
    playlists = playlists_query.order_by(Playlist.created_at.desc()).all() if filter_type in {"all", "playlists"} else []

    counts = {
        "all":       materials_query.count() + papers_query.count() + playlists_query.count(),
        "materials": materials_query.count(),
        "papers":    papers_query.count(),
        "playlists": playlists_query.count(),
    }

    return render_template(
        "materials_my_uploads.html",
        materials=materials,
        papers=papers,
        playlists=playlists,
        counts=counts,
        filter_type=filter_type,
    )
