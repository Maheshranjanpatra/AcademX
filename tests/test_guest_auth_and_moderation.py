import io
import re
import unittest
from unittest.mock import patch

from app import create_app
from app.extensions import db
from app.models.question import Question
from app.models.user import User


class TestConfig:
    SECRET_KEY = "test-secret-key-with-enough-entropy"
    ADMIN_USERNAME = "test-admin"
    ADMIN_PASSWORD = "test-admin-password-with-length"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {}
    SESSION_COOKIE_SECURE = False
    WTF_CSRF_ENABLED = False
    TESTING = True
    MAX_CONTENT_LENGTH = 26 * 1024 * 1024


class GuestAuthAndModerationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _sign_in_guest(self):
        response = self.client.get("/login")
        match = re.search(rb"Your ID: <strong>(User_\d{4})</strong>", response.data)
        self.assertIsNotNone(match)
        response = self.client.post(
            "/login",
            data={"department": "CSE", "avatar": "avatar2.webp"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            return User.query.one()

    def test_guest_login_assigns_pseudonymous_id_without_personal_fields(self):
        guest = self._sign_in_guest()

        self.assertRegex(guest.anonymous_id, r"^User_\d{4}$")
        self.assertEqual(guest.name, guest.anonymous_id)
        self.assertEqual(guest.department, "CSE")
        self.assertEqual(guest.avatar, "avatar2.webp")
        self.assertFalse(guest.is_admin)
        self.assertFalse(hasattr(guest, "email"))
        self.assertFalse(hasattr(guest, "google_sub"))

    def test_question_is_public_immediately_and_notifies_admin(self):
        guest = self._sign_in_guest()
        with patch("app.routes.qa.notify_question") as notify:
            response = self.client.post(
                "/qa/ask",
                data={
                    "title": "New calculus question",
                    "body": "How do I solve this integral?",
                    "subject": "Calculus",
                    "is_anonymous": "y",
                },
            )
        self.assertEqual(response.status_code, 302)

        with self.app.app_context():
            question = Question.query.one()
            self.assertEqual(question.user_id, guest.id)
            self.assertEqual(question.status, "approved")
            question_id = question.id
            pending_question = Question(
                user_id=guest.id,
                title="Previously pending question",
                body="Publish this without another approval.",
                subject="Calculus",
                status="pending",
            )
            db.session.add(pending_question)
            rejected_question = Question(
                user_id=guest.id,
                title="Previously rejected question",
                body="Keep this historical rejection private.",
                subject="Calculus",
                status="rejected",
            )
            db.session.add(rejected_question)
            db.session.commit()
            pending_id = pending_question.id
            rejected_id = rejected_question.id
        notify.assert_called_once()
        self.assertEqual(notify.call_args.kwargs["title"], "New calculus question")
        self.assertEqual(notify.call_args.kwargs["body"], "How do I solve this integral?")

        stranger = self.app.test_client()
        self.assertIn(b"New calculus question", stranger.get("/qa/").data)
        self.assertIn(b"Previously pending question", stranger.get("/qa/").data)
        self.assertEqual(stranger.get(f"/qa/{question_id}").status_code, 200)
        self.assertEqual(stranger.get(f"/qa/{pending_id}").status_code, 200)
        self.assertNotIn(b"Previously rejected question", stranger.get("/qa/").data)
        self.assertEqual(stranger.get(f"/qa/{rejected_id}").status_code, 404)

        stranger.post("/login", data={"department": "CSE", "avatar": "avatar2.webp"})
        response = stranger.post(
            f"/qa/{pending_id}/answer",
            data={"body": "Use integration by parts.", "is_anonymous": "y"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(b"Use integration by parts.", stranger.get(f"/qa/{pending_id}").data)

    def test_duplicate_answers_are_rejected_during_a_short_cooldown(self):
        guest = self._sign_in_guest()
        with patch("app.routes.qa.notify_question"):
            response = self.client.post(
                "/qa/ask",
                data={
                    "title": "Repeated solution",
                    "body": "Can someone explain the same idea?",
                    "subject": "Calculus",
                    "is_anonymous": "y",
                },
            )
        self.assertEqual(response.status_code, 302)

        with self.app.app_context():
            question = Question.query.one()

        first = self.client.post(
            f"/qa/{question.id}/answer",
            data={"body": "Use the midpoint formula.", "is_anonymous": "y"},
        )
        second = self.client.post(
            f"/qa/{question.id}/answer",
            data={"body": "Use the midpoint formula.", "is_anonymous": "y"},
        )

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        with self.app.app_context():
            fresh_question = Question.query.get(question.id)
            self.assertIsNotNone(fresh_question)
            self.assertEqual(fresh_question.answers.count(), 1)
            self.assertEqual(fresh_question.answers.first().body, "Use the midpoint formula.")
            self.assertEqual(fresh_question.answers.first().user_id, guest.id)

    def test_question_telegram_message_includes_escaped_question_content(self):
        from app.utils.telegram import notify_question

        with patch("app.utils.telegram.send_telegram_message") as send:
            notify_question(
                asker="User_1234",
                title="Need help <please>",
                body="What does x & y mean?",
                link="https://academx.example/admin/qa",
            )

        message = send.call_args.args[0]
        self.assertIn("NEW QUESTION", message)
        self.assertIn("Need help &lt;please&gt;", message)
        self.assertIn("What does x &amp; y mean?", message)
        self.assertIn("User_1234", message)

    def test_admin_login_is_rate_limited(self):
        for _ in range(3):
            response = self.client.post(
                "/admin-login",
                data={"username": "test-admin", "password": "wrong-password"},
            )
            self.assertEqual(response.status_code, 200)

        response = self.client.post(
            "/admin-login",
            data={"username": "test-admin", "password": "wrong-password"},
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "900")

    def test_admin_dashboard_and_read_only_settings_render(self):
        response = self.client.post(
            "/admin-login",
            data={
                "username": TestConfig.ADMIN_USERNAME,
                "password": TestConfig.ADMIN_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, 302)

        dashboard = self.client.get("/admin/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Pending Materials", dashboard.data)
        self.assertIn(b"Create Video Playlist", dashboard.data)
        self.assertIn(b"Review Pending Materials", dashboard.data)
        self.assertEqual(dashboard.data.count(b"window.adminUserChart = new Chart"), 1)

        settings = self.client.get("/admin/settings")
        self.assertEqual(settings.status_code, 200)
        self.assertIn(b"3 attempts per 15 minutes", settings.data)
        self.assertIn(b"Server environment", settings.data)

    def test_user_uploads_are_private_until_approved_then_public(self):
        guest = self._sign_in_guest()

        with (
            patch("app.routes.paper.notify_upload") as notify_paper,
            patch("app.routes.materials.notify_upload") as notify_material,
            patch("app.routes.video.notify_upload") as notify_playlist,
        ):
            with patch("app.routes.paper.save_file", return_value="papers/calculus.pdf"):
                paper_response = self.client.post(
                    "/papers/upload",
                    data={
                        "subject": "Calculus",
                        "exam_type": "semester",
                        "year": "2024",
                        "file": (io.BytesIO(b"%PDF-1.4 test"), "calculus.pdf", "application/pdf"),
                    },
                    content_type="multipart/form-data",
                )
            self.assertEqual(paper_response.status_code, 302)

            with patch("app.routes.materials.save_file", return_value="materials/physics.pdf"):
                material_response = self.client.post(
                    "/materials/upload",
                    data={
                        "title": "Physics Notes",
                        "subject": "Physics",
                        "category": "Notes",
                        "description": "Lecture notes",
                        "file": (io.BytesIO(b"%PDF-1.4 test"), "physics.pdf", "application/pdf"),
                    },
                    content_type="multipart/form-data",
                )
            self.assertEqual(material_response.status_code, 302)

            link_response = self.client.post(
                "/materials/upload",
                data={
                    "title": "External Notes",
                    "subject": "Physics",
                    "category": "Notes",
                    "description": "Linked lecture notes",
                    "file_url": "https://example.com/physics-notes.pdf",
                },
            )
            self.assertEqual(link_response.status_code, 302)

            with patch(
                "app.routes.video.get_playlist_videos",
                return_value=[
                    {"title": "Introduction", "video_id": "abcdefghijk", "duration_seconds": 60}
                ],
            ):
                playlist_response = self.client.post(
                    "/video/upload",
                    data={
                        "title": "Calculus Lectures",
                        "subject": "Mathematics",
                        "description": "Course playlist",
                        "playlist_url": "https://www.youtube.com/playlist?list=PLtest",
                    },
                )
            self.assertEqual(playlist_response.status_code, 302)

        notify_paper.assert_called_once()
        self.assertEqual(notify_paper.call_args.kwargs["title"], "Calculus - semester 2024")
        self.assertEqual(notify_material.call_count, 2)
        self.assertEqual(
            [call.kwargs["title"] for call in notify_material.call_args_list],
            ["Physics Notes", "External Notes"],
        )
        notify_playlist.assert_called_once()
        self.assertEqual(notify_playlist.call_args.kwargs["title"], "Calculus Lectures")

        with self.app.app_context():
            from app.models.material import Material
            from app.models.paper import Paper
            from app.models.video import Playlist

            paper = Paper.query.one()
            materials = Material.query.order_by(Material.id).all()
            playlist = Playlist.query.one()
            self.assertEqual(paper.uploaded_by, guest.id)
            self.assertEqual(paper.status, "pending")
            self.assertEqual(len(materials), 2)
            self.assertTrue(all(material.uploaded_by == guest.id for material in materials))
            self.assertTrue(all(material.status == "pending" for material in materials))
            self.assertEqual(playlist.uploaded_by, guest.id)
            self.assertEqual(playlist.status, "pending")
            paper_id = paper.id
            material_ids = [material.id for material in materials]
            playlist_id = playlist.id

        public_client = self.app.test_client()
        self.assertNotIn(b"Calculus (2024)", public_client.get("/papers/").data)
        self.assertNotIn(b"Physics Notes", public_client.get("/materials/").data)
        self.assertNotIn(b"External Notes", public_client.get("/materials/").data)
        self.assertNotIn(b"Calculus Lectures", public_client.get("/video/").data)

        admin = self.app.test_client()
        response = admin.post(
            "/admin-login",
            data={
                "username": TestConfig.ADMIN_USERNAME,
                "password": TestConfig.ADMIN_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(admin.post(f"/admin/papers/{paper_id}/approve").status_code, 302)
        for material_id in material_ids:
            self.assertEqual(admin.post(f"/admin/materials/{material_id}/approve").status_code, 302)
        self.assertEqual(admin.post(f"/admin/playlists/{playlist_id}/approve").status_code, 302)

        with patch.dict(
            self.app.jinja_env.filters,
            {
                "file_url": lambda key: (
                    key if key.startswith("https://") else f"https://files.example/{key}"
                )
            },
        ):
            self.assertIn(b"Calculus (2024)", public_client.get("/papers/").data)
            self.assertIn(b"Physics Notes", public_client.get("/materials/").data)
            self.assertIn(b"External Notes", public_client.get("/materials/").data)
            self.assertIn(b"Calculus Lectures", public_client.get("/video/").data)

    def test_material_pdf_uses_authenticated_range_enabled_file_route(self):
        guest = self._sign_in_guest()
        self.app.config["B2_BUCKET_NAME"] = "test-bucket"
        from app.models.material import Material

        with self.app.app_context():
            approved = Material(
                uploaded_by=guest.id,
                title="Approved PDF",
                subject="Physics",
                description="Lecture notes covering the laws of motion.",
                material_type="pdf",
                file_path="nymora/materials/approved.pdf",
                status="approved",
            )
            pending = Material(
                uploaded_by=guest.id,
                title="Pending PDF",
                subject="Physics",
                material_type="pdf",
                file_path="nymora/materials/pending.pdf",
                status="pending",
            )
            db.session.add_all([approved, pending])
            db.session.commit()
            approved_id = approved.id
            pending_id = pending.id

        class FakeBody:
            def __init__(self, content):
                self.content = content

            def iter_chunks(self, chunk_size):
                yield self.content

            def close(self):
                pass

        class FakeB2:
            content = b"%PDF-1.7 sample document"

            def head_object(self, **kwargs):
                return {"ContentLength": len(self.content)}

            def get_object(self, **kwargs):
                content = self.content
                if "Range" in kwargs:
                    bounds = kwargs["Range"].removeprefix("bytes=").split("-")
                    content = content[int(bounds[0]):int(bounds[1]) + 1]
                return {"Body": FakeBody(content), "ContentLength": len(content)}

        anonymous_client = self.app.test_client()
        self.assertEqual(anonymous_client.get(f"/materials/{approved_id}/file").status_code, 302)

        with patch("app.routes.materials.get_b2_client", return_value=FakeB2()):
            details = self.client.get(f"/materials/{approved_id}")
            self.assertEqual(details.status_code, 200)
            self.assertIn(b"About this material", details.data)
            self.assertIn(b"laws of motion", details.data)
            self.assertIn(b"Uploaded", details.data)
            self.assertIn(b"Shared by", details.data)
            self.assertIn(b"User ID:", details.data)
            self.assertNotIn(b"File format", details.data)

            reader = self.client.get(f"/materials/{approved_id}/read")
            self.assertEqual(reader.status_code, 200)
            self.assertIn(b'id="pageInput"', reader.data)
            self.assertIn(b'id="goToPage"', reader.data)

            full_response = self.client.get(f"/materials/{approved_id}/file")
            range_response = self.client.get(
                f"/materials/{approved_id}/file",
                headers={"Range": "bytes=0-5"},
            )
            self.assertEqual(full_response.status_code, 200)
            self.assertEqual(full_response.mimetype, "application/pdf")
            self.assertEqual(full_response.data, FakeB2.content)
            self.assertEqual(range_response.status_code, 206)
            self.assertEqual(range_response.data, b"%PDF-1")
            self.assertEqual(range_response.headers["Content-Range"], f"bytes 0-5/{len(FakeB2.content)}")

        self.assertEqual(self.client.get(f"/materials/{pending_id}/file").status_code, 404)
        library_response = self.client.get("/materials/")
        self.assertEqual(library_response.status_code, 200)
        self.assertNotIn(b"picture_as_pdf", library_response.data)


if __name__ == "__main__":
    unittest.main()
