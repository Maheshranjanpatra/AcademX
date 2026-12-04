from flask_wtf import FlaskForm
from wtforms import StringField, TextAreaField, BooleanField, SelectField
from wtforms.validators import DataRequired, Length, Optional, ValidationError
from app.utils.constants import SUBJECT_CHOICES


class AskQuestionForm(FlaskForm):
    title = StringField(
        "Title",
        validators=[DataRequired(), Length(max=200)]
    )
    body = TextAreaField(
        "Question",
        validators=[DataRequired(), Length(max=10000)]
    )
    subject = SelectField(
        "Subject",
        choices=SUBJECT_CHOICES,
        validators=[DataRequired()]
    )
    tags = StringField(
        "Tags (comma-separated)",
        validators=[Optional(), Length(max=200)]
    )
    is_anonymous = BooleanField("Post anonymously", default=True)

    def validate_tags(self, field):
        names = [name.strip() for name in (field.data or "").split(",") if name.strip()]
        normalized = [name.casefold() for name in names]
        if len(names) > 5:
            raise ValidationError("Use no more than 5 tags.")
        if any(len(name) > 30 for name in names):
            raise ValidationError("Each tag must be 30 characters or fewer.")
        if len(normalized) != len(set(normalized)):
            raise ValidationError("Tags must be unique.")


class AnswerForm(FlaskForm):
    body = TextAreaField(
        "Your Answer",
        validators=[DataRequired(), Length(max=10000)]
    )
    is_anonymous = BooleanField("Answer anonymously", default=True)
