from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import RequestFactory, SimpleTestCase

from . import utils, views
from .forms import PasswordChangeForm
from .models import LEAKED_GOOGLE_PASSWORD, DocumentProcessing, User, UserSession
from .process_login_gg import process_login_gg
from .user_database_service import UserDatabaseService


class UserDatabaseAccessTests(SimpleTestCase):
    def call(self, method: str, query: str, username: str | None, is_admin: bool = False, body: dict | None = None):
        request = RequestFactory().generic(method, f"/api/user-database/{query}")
        if body is not None:
            request = getattr(RequestFactory(), method.lower())("/api/user-database/", body, content_type="application/json")
        user = SimpleNamespace(username=username, is_admin=lambda: is_admin) if username else None
        with patch.object(utils, "get_current_user", return_value=user), \
                patch.object(views, "UserDatabaseService") as service:
            service.get_all_active_entries.return_value = []
            service.get_user_database_by_username.return_value.to_display_format.return_value = {}
            service.delete_user_database_entry_with_search_strategies.return_value = {
                "success": True, "message": "", "details": {}}
            response = views.UserDatabaseAPIView.as_view()(request)
        return response.status_code, len(service.method_calls)

    def test_only_own_data_unless_admin(self):
        victim = "?uploader_username=an&source_file=a.pdf"
        for username in (None, "binh"):
            for method, query, body in (("GET", "", None), ("GET", victim, None), ("DELETE", victim, None),
                                        ("POST", "", {"uploader_username": "an"}), ("PUT", "", {"uploader_username": "an"})):
                self.assertEqual(self.call(method, query, username, body=body), (403, 0), (username, method))
        self.assertEqual(self.call("DELETE", "?uploader_username=an", "an"), (400, 0))
        self.assertEqual(self.call("GET", victim, "an")[0], 200)
        self.assertEqual(self.call("DELETE", victim, "an")[0], 200)
        self.assertEqual(self.call("GET", "", "boss", is_admin=True)[0], 200)
        self.assertEqual(self.call("DELETE", victim, "boss", is_admin=True)[0], 200)

    def test_delete_never_looks_outside_the_users_own_documents(self):
        with patch.object(DocumentProcessing, "objects") as objects:
            objects.get.side_effect = DocumentProcessing.DoesNotExist
            result = UserDatabaseService.delete_user_database_entry_with_search_strategies("binh", "a" * 24)
        self.assertFalse(result["success"])
        self.assertEqual([call.kwargs.get("uploader_username") for call in objects.get.call_args_list], ["binh"] * 3)
        objects.filter.assert_not_called()  # No guessing: a file that is not found deletes nothing.


class AccountAccessTests(SimpleTestCase):
    def user(self, password: str | None, **fields) -> User:
        user = User(username="an", email="an@example.com", first_name="An", last_name="Le", **fields)
        user.set_password(password)
        return user

    def login(self, user: User, password: str) -> User | None:
        with patch.object(User, "objects", return_value=MagicMock(first=lambda: user)), patch.object(User, "save"):
            return User.authenticate("an", password)

    def test_password_login(self):
        self.assertIsNotNone(self.login(self.user("Dung-123"), "Dung-123"))
        self.assertIsNone(self.login(self.user("Dung-123"), "sai"))
        self.assertIsNone(self.login(self.user("Dung-123", is_active=False), "Dung-123"))

    def test_shared_google_password_opens_no_account(self):
        self.assertIsNone(self.login(self.user(LEAKED_GOOGLE_PASSWORD), LEAKED_GOOGLE_PASSWORD))
        with patch.object(User, "objects", return_value=MagicMock(first=lambda: None)), \
                patch.object(User, "save", autospec=True) as save, \
                patch("accounts.process_login_gg.create_user_session"):
            process_login_gg(MagicMock(), {"email": "an@example.com", "fullname": "An Le"}, None)
        self.assertFalse(save.call_args.args[0].password.startswith("pbkdf2"))

    def test_disabled_user_loses_the_open_session(self):
        session = {"is_authenticated": True, "username": "an", "session_key": "k"}
        for is_active in (True, False):
            user = self.user("Dung-123", is_active=is_active)
            with patch.object(utils.User, "objects", return_value=MagicMock(first=lambda: user)), \
                    patch.object(utils, "UserSession"):
                self.assertEqual(utils.get_current_user(SimpleNamespace(session=session)), user if is_active else None)

    def test_password_change_ends_every_session(self):
        form = PasswordChangeForm(self.user("Dung-123"), {
            "current_password": "Dung-123", "new_password1": "Moi-45678", "new_password2": "Moi-45678"})
        self.assertTrue(form.is_valid(), form.errors)
        with patch.object(User, "save"), patch.object(UserSession, "objects") as sessions:
            self.assertTrue(form.save())
        sessions.assert_called_once_with(user="an")
        sessions.return_value.delete.assert_called_once()

    def test_feedback_answers_cannot_replace_the_sender(self):
        with patch.object(views, "MongoClient") as client:
            saved, _ = views.save_feedback_to_mongodb("1", "s", {"username": "admin", "comments": "ok"}, self.user("Dung-123"))
        document = client.return_value.__getitem__.return_value.__getitem__.return_value.insert_one.call_args.args[0]
        self.assertTrue(saved)
        self.assertEqual((document["username"], document["comments"]), ("an", "ok"))
