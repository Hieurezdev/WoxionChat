from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from . import utils, views
from .forms import PasswordChangeForm
from .models import LEAKED_GOOGLE_PASSWORD, User, UserSession
from .process_login_gg import process_login_gg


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
