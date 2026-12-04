from flask import Blueprint, render_template, request, redirect, url_for, flash, abort, current_app, Response
from flask_login import login_required, current_user
from sqlalchemy import or_
from botocore.exceptions import ClientError
from app.extensions import db
from app.models.material import Material
from app.models.paper import Paper
from app.models.video import Playlist
from app.models.user import User
from app.forms.materials import MaterialUploadForm
from app.utils.helpers import save_file, detect_material_type, convert_docx_to_pdf, get_b2_client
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

    query = Material.query.filter_by(status="approved").order_by(Material.uploaded_at.desc())
    if q:
        query = query.filter(or_(Material.title.ilike(f"%{q}%"), Material.subject.ilike(f"%{q}%"), Material.description.ilike(f"%{q}%")))
    if subject:
        query = query.filter_by(subject=subject)
    if category:
        query = query.filter_by(category=category)

    materials = query.all()
    subjects = [row[0] for row in db.session.query(Material.subject).filter(Material.status == "approved", Material.subject.isnot(None)).distinct().order_by(Material.subject).all()]
    categories = [row[0] for row in db.session.query(Material.category).filter(Material.status == "approved", Material.category.isnot(None)).distinct().order_by(Material.category).all()]
    return render_template("materials_list.html", materials=materials, subjects=subjects, categories=categories)


@materials_bp.route("/<int:material_id>")
@login_required
def material_details(material_id):
    material = db.session.get(Material, material_id)
    if material is None or material.status != "approved":
        abort(404)
    uploader = db.session.get(User, material.uploaded_by)
    return render_template("material_details.html", material=material, uploader=uploader)


@materials_bp.route("/<int:material_id>/read")
@login_required
def read_material(material_id):
    material = db.session.get(Material, material_id)
    if material is None or material.status != "approved":
        abort(404)
    if material.file_url:
        return redirect(material.file_url)
    if not material.file_path:
        abort(404)
    return render_template("material_reader.html", material=material)


@materials_bp.route("/<int:material_id>/file")
@login_required
def material_file(material_id):
    material = db.session.get(Material, material_id)
    if material is None or material.status != "approved":
        abort(404)

    key = material.preview_path if material.preview_path else material.file_path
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
        current_app.logger.exception("Unable to retrieve study material %s from B2", material_id)
        abort(502)
    except Exception:
        current_app.logger.exception("Unable to retrieve study material %s from B2", material_id)
        abort(502)

    body = result["Body"]
    content_type = "application/pdf" if material.preview_path else {
        "pdf": "application/pdf",
        "jpg": "image/jpeg",
        "png": "image/png",
    }.get(material.material_type, "application/octet-stream")
    response = Response(
        body.iter_chunks(chunk_size=64 * 1024),
        status=status_code,
        mimetype=content_type,
        direct_passthrough=True,
    )
    response.headers["Accept-Ranges"] = "bytes"
    response.headers["Content-Length"] = str(result["ContentLength"])
    response.headers["Content-Disposition"] = "inline"
    response.headers["Cache-Control"] = "private, no-store"
    if content_range:
        response.headers["Content-Range"] = content_range
    response.call_on_close(body.close)
    return response


@materials_bp.route("/upload", methods=["GET", "POST"])
@login_required
def upload_material():
    form = MaterialUploadForm()

    if form.validate_on_submit():
        if form.file.data:
            relative_path = save_file(form.file.data, "materials")
            material_type = detect_material_type(form.file.data) or "pdf"
            preview_path = convert_docx_to_pdf(form.file.data, "materials") if material_type == "docx" else None
            material = Material(
                uploaded_by=current_user.id,
                title=form.title.data,
                description=form.description.data,
                material_type=material_type,
                preview_path=preview_path,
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
            flash("Please provide either a file or an external link.", "error")
            return render_template("materials_upload.html", form=form)

        db.session.add(material)
        db.session.commit()
        notify_upload(
            uploader=_uploader_display(current_user),
            item_type=f"Study Material ({material.material_type.upper()})" if material.material_type != "link" else "External Link",
            title=material.title or "(untitled)",
            link=url_for("admin.materials", status="pending", _external=True),
        )
        flash("Material uploaded successfully! It will be visible after admin approval.", "success")
        return redirect(url_for("materials.my_uploads"))

    return render_template("materials_upload.html", form=form)


@materials_bp.route("/my-uploads")
@login_required
def my_uploads():
    """Show everything the current user has uploaded — with filter tabs."""
    filter_type = request.args.get("filter", "all")  # all | playlists | materials | papers

    materials = (
        Material.query
        .filter_by(uploaded_by=current_user.id)
        .order_by(Material.uploaded_at.desc())
        .all()
    )
    papers = (
        Paper.query
        .filter_by(uploaded_by=current_user.id)
        .order_by(Paper.uploaded_at.desc())
        .all()
    )
    playlists = (
        Playlist.query
        .filter_by(uploaded_by=current_user.id)
        .order_by(Playlist.created_at.desc())
        .all()
    )

    counts = {
        "all":       len(materials) + len(papers) + len(playlists),
        "materials": len(materials),
        "papers":    len(papers),
        "playlists": len(playlists),
    }

    return render_template(
        "materials_my_uploads.html",
        materials=materials,
        papers=papers,
        playlists=playlists,
        counts=counts,
        filter_type=filter_type,
    )
