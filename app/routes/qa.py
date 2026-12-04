from datetime import datetime, timedelta

from flask import Blueprint, abort, render_template, request, redirect, url_for, flash
from flask_login import login_required, current_user
from app.extensions import db
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload
from app.models.question import Question, Answer, Tag, QuestionVote, AnswerVote, ContentReport, UserNotification
from app.models.material import Material
from app.forms.qa import AskQuestionForm, AnswerForm
from app.utils.constants import POPULAR_TAGS, ALL_SUBJECTS
from app.utils.telegram import notify_question

qa_bp = Blueprint("qa", __name__)
QUESTION_LIMIT_PER_HOUR = 5
ANSWER_LIMIT_PER_HOUR = 10
POST_WINDOW = timedelta(hours=1)


def _apply_question_form(question, form):
    question.title = form.title.data.strip()
    question.body = form.body.data.strip()
    question.subject = form.subject.data
    question.is_anonymous = form.is_anonymous.data
    question.tags.clear()
    for name in dict.fromkeys(
        name.strip().casefold() for name in (form.tags.data or "").split(",") if name.strip()
    ):
        tag = Tag.query.filter(func.lower(Tag.name) == name).first()
        if tag is None:
            tag = Tag(name=name)
            db.session.add(tag)
        question.tags.append(tag)

@qa_bp.route("/")
def list_questions():
    subject = request.args.get("subject")
    search = request.args.get("q", "").strip()
    sort = request.args.get("sort", "newest")
    tag_name = request.args.get("tag", "").strip().casefold()
    unanswered = request.args.get("unanswered") == "1" or sort == "unanswered"
    query = Question.query.filter_by(status="approved")
    if subject:
        query = query.filter_by(subject=subject)
    if search:
        query = query.filter(or_(Question.title.ilike(f"%{search}%"), Question.body.ilike(f"%{search}%")))
    if tag_name:
        query = query.join(Question.tags).filter(func.lower(Tag.name) == tag_name)
    if unanswered:
        query = query.filter(~Question.answers.any())
    if sort == "upvoted":
        query = query.order_by(Question.upvotes.desc(), Question.created_at.desc())
    else:
        query = query.order_by(Question.created_at.desc())

    query = query.outerjoin(Answer).options(
        selectinload(Question.tags),
        joinedload(Question.author),
    ).group_by(Question.id)
    question_page = query.add_columns(func.count(Answer.id).label("answer_count")).paginate(
        page=request.args.get("page", 1, type=int),
        per_page=12,
        error_out=False,
    )
    popular_tags = Tag.query.join(Tag.questions).filter(Question.status == "approved").group_by(Tag.id).order_by(func.count(Question.id).desc(), Tag.name).limit(12).all()
    return render_template(
        "qa_list.html",
        questions=question_page.items,
        question_page=question_page,
        all_subjects=ALL_SUBJECTS,
        popular_tags=popular_tags,
        sort=sort,
        unanswered=unanswered,
        search=search,
    )

@qa_bp.route("/ask", methods=["GET", "POST"])
@login_required
def ask():
    form = AskQuestionForm()

    if form.validate_on_submit():
        cutoff = datetime.utcnow() - POST_WINDOW
        recent_posts = Question.query.filter(
            Question.user_id == current_user.id,
            Question.created_at >= cutoff,
        ).count()
        if recent_posts >= QUESTION_LIMIT_PER_HOUR:
            flash("You have reached the question posting limit. Please try again later.", "error")
            return render_template("qa_ask.html", form=form, popular_tags=POPULAR_TAGS), 429

        question = Question(
            user_id=current_user.id,
            status="approved",
        )
        _apply_question_form(question, form)
        db.session.add(question)
        db.session.commit()

        notify_question(
            asker=current_user.anonymous_id or current_user.username,
            title=question.title,
            body=question.body,
            link=url_for("admin.qa", _external=True),
        )
        flash("Question posted successfully.", "success")
        return redirect(url_for("qa.view_question", question_id=question.id))
    return render_template("qa_ask.html", form=form, popular_tags=POPULAR_TAGS)

@qa_bp.route("/<int:question_id>")
def view_question(question_id):
    question = db.session.get(Question, question_id)
    if question is None or question.status != "approved":
        abort(404)
    answers = question.answers.options(joinedload(Answer.author)).order_by(
        Answer.is_best_answer.desc(), Answer.upvotes.desc(), Answer.created_at.asc()
    ).all()
    answer_form = AnswerForm()
    voted_answer_ids = set()
    question_voted = False
    if current_user.is_authenticated:
        question_voted = QuestionVote.query.filter_by(
            question_id=question.id, user_id=current_user.id
        ).first() is not None
        voted_answer_ids = {
            vote.answer_id for vote in AnswerVote.query.filter_by(user_id=current_user.id).all()
        }
    return render_template(
        "qa_detail.html", question=question, answers=answers, form=answer_form,
        question_voted=question_voted, voted_answer_ids=voted_answer_ids,
    )

@qa_bp.route("/<int:question_id>/answer", methods=["POST"])
@login_required
def answer_question(question_id):
    question = Question.query.get_or_404(question_id)
    if question.status != "approved":
        abort(404)

    form = AnswerForm()

    if form.validate_on_submit():
        answer_text = (form.body.data or "").strip()
        if not answer_text:
            flash("Answer cannot be empty.", "error")
            return redirect(url_for("qa.view_question", question_id=question_id))

        recent_duplicate = Answer.query.filter_by(
            question_id=question.id, user_id=current_user.id, body=answer_text
        ).first()
        if recent_duplicate is not None:
            flash("You have already posted this answer.", "error")
            return redirect(url_for("qa.view_question", question_id=question_id))

        cutoff = datetime.utcnow() - POST_WINDOW
        if Answer.query.filter(
            Answer.user_id == current_user.id,
            Answer.created_at >= cutoff,
        ).count() >= ANSWER_LIMIT_PER_HOUR:
            flash("You have reached the answer posting limit. Please try again later.", "error")
            return redirect(url_for("qa.view_question", question_id=question_id))

        answer = Answer(
            question_id=question.id,
            user_id=current_user.id,
            body=answer_text,
            is_anonymous=form.is_anonymous.data,
        )
        db.session.add(answer)
        if question.user_id != current_user.id:
            db.session.add(UserNotification(
                user_id=question.user_id,
                message=f"{current_user.anonymous_id or current_user.name} answered your question.",
                url=url_for("qa.view_question", question_id=question.id),
            ))
        db.session.commit()
        flash("Answer posted successfully.", "success")
    else:
        flash("Answer cannot be empty.", "error")

    return redirect(url_for("qa.view_question", question_id=question_id))

@qa_bp.route("/<int:question_id>/upvote", methods=["POST"])
@login_required
def upvote_question(question_id):
    question = Question.query.get_or_404(question_id)
    if question.status != "approved":
        abort(404)
    if not QuestionVote.query.filter_by(question_id=question.id, user_id=current_user.id).first():
        db.session.add(QuestionVote(question_id=question.id, user_id=current_user.id))
        question.upvotes += 1
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
    return redirect(url_for("qa.view_question", question_id=question_id))


@qa_bp.route("/answer/<int:answer_id>/upvote", methods=["POST"])
@login_required
def upvote_answer(answer_id):
    answer = db.session.get(Answer, answer_id)
    if answer is None or answer.question.status != "approved":
        abort(404)
    if not AnswerVote.query.filter_by(answer_id=answer.id, user_id=current_user.id).first():
        db.session.add(AnswerVote(answer_id=answer.id, user_id=current_user.id))
        answer.upvotes += 1
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
    return redirect(url_for("qa.view_question", question_id=answer.question_id))

@qa_bp.route("/answer/<int:answer_id>/best", methods=["POST"])
@login_required
def mark_best_answer(answer_id):
    answer = Answer.query.get_or_404(answer_id)
    question = answer.question

    if question.status != "approved":
        abort(404)
    if question.user_id != current_user.id and not current_user.is_admin:
        flash("Only the question author or an admin can mark a best answer.", "error")
        return redirect(url_for("qa.view_question", question_id=question.id))

    for existing_answer in question.answers:
        existing_answer.is_best_answer = False
    answer.is_best_answer = True
    question.is_resolved = True
    db.session.commit()
    return redirect(url_for("qa.view_question", question_id=question.id))


@qa_bp.route("/<int:question_id>/edit", methods=["GET", "POST"])
@login_required
def edit_question(question_id):
        question = Question.query.get_or_404(question_id)
        if question.user_id != current_user.id:
            abort(403)
        form = AskQuestionForm(obj=question)
        if request.method == "GET":
            form.tags.data = ", ".join(tag.name for tag in question.tags)
        if form.validate_on_submit():
            _apply_question_form(question, form)
            db.session.commit()
            flash("Question updated.", "success")
            return redirect(url_for("qa.view_question", question_id=question.id))
        return render_template(
            "qa_ask.html", form=form, popular_tags=POPULAR_TAGS,
            is_edit=True, question=question,
        )


@qa_bp.route("/<int:question_id>/delete", methods=["POST"])
@login_required
def delete_question(question_id):
        question = Question.query.get_or_404(question_id)
        if question.user_id != current_user.id:
            abort(403)
        db.session.delete(question)
        db.session.commit()
        flash("Question deleted.", "success")
        return redirect(url_for("qa.list_questions"))


@qa_bp.route("/answer/<int:answer_id>/edit", methods=["GET", "POST"])
@login_required
def edit_answer(answer_id):
        answer = Answer.query.get_or_404(answer_id)
        if answer.user_id != current_user.id:
            abort(403)
        form = AnswerForm(obj=answer)
        if form.validate_on_submit():
            answer.body = form.body.data.strip()
            answer.is_anonymous = form.is_anonymous.data
            db.session.commit()
            flash("Answer updated.", "success")
            return redirect(url_for("qa.view_question", question_id=answer.question_id))
        return render_template("qa_edit_answer.html", form=form, answer=answer)


@qa_bp.route("/answer/<int:answer_id>/delete", methods=["POST"])
@login_required
def delete_answer(answer_id):
        answer = Answer.query.get_or_404(answer_id)
        if answer.user_id != current_user.id:
            abort(403)
        question_id = answer.question_id
        if answer.is_best_answer:
            answer.question.is_resolved = False
        db.session.delete(answer)
        db.session.commit()
        flash("Answer deleted.", "success")
        return redirect(url_for("qa.view_question", question_id=question_id))


@qa_bp.route("/report/<target_type>/<int:target_id>", methods=["POST"])
@login_required
def report_content(target_type, target_id):
        if target_type == "material":
            target = db.session.get(Material, target_id)
            target_url = url_for("materials.list_materials")
            available = target is not None and target.status == "approved"
        elif target_type == "question":
            target = db.session.get(Question, target_id)
            target_url = url_for("qa.list_questions")
            available = target is not None and target.status == "approved"
        elif target_type == "answer":
            target = db.session.get(Answer, target_id)
            target_url = url_for("qa.list_questions")
            available = target is not None and target.question.status == "approved"
        else:
            abort(404)
        if not available:
            abort(404)

        reason = (request.form.get("reason") or "").strip()
        if not reason or len(reason) > 500:
            flash("Please provide a reason of 1–500 characters.", "error")
            return redirect(request.referrer or target_url)
        existing = ContentReport.query.filter_by(
            user_id=current_user.id,
            target_type=target_type,
            target_id=target_id,
        ).first()
        if existing is None:
            db.session.add(ContentReport(
                user_id=current_user.id,
                target_type=target_type,
                target_id=target_id,
                reason=reason,
            ))
            db.session.commit()
            flash("Thank you. Your report has been sent to the moderators.", "success")
        else:
            flash("You have already reported this item.", "info")
        return redirect(request.referrer or target_url)


@qa_bp.route("/notifications")
@login_required
def notifications():
    items = UserNotification.query.filter_by(user_id=current_user.id).order_by(
        UserNotification.created_at.desc()
    ).limit(50).all()
    return render_template("qa_notifications.html", notifications=items)


@qa_bp.route("/notifications/read", methods=["POST"])
@login_required
def mark_notifications_read():
    UserNotification.query.filter_by(user_id=current_user.id, is_read=False).update(
        {"is_read": True}, synchronize_session=False
    )
    db.session.commit()
    return redirect(url_for("qa.notifications"))
