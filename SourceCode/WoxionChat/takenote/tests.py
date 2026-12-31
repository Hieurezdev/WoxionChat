from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import RequestFactory, SimpleTestCase

from accounts import utils

from . import services, views


class NoteOwnershipTests(SimpleTestCase):
    def setUp(self):
        self.note = MagicMock(id="1", user="an", title="cũ", content="", is_pinned=False)

        def find(**filters) -> MagicMock:
            found = [self.note] if all(getattr(self.note, key) == value for key, value in filters.items()) else []
            query = MagicMock(first=lambda: found[0] if found else None)
            query.order_by.return_value = found
            return query

        patcher = patch.object(services, "Notetaking", MagicMock(objects=find))
        self.model = patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, view, method: str, username: str | None, body: dict | None = None, **kwargs):
        request = getattr(RequestFactory(), method)("/takenote/notes/?user=an", body, content_type="application/json") \
            if method != "get" else RequestFactory().get("/takenote/notes/?user=an")
        user = SimpleNamespace(username=username) if username else None
        with patch.object(utils, "get_current_user", return_value=user):
            return view(request, **kwargs)

    def test_owner_can_list_edit_and_delete(self):
        self.assertEqual(len(self.call(views.list_notes, "get", "an").data), 1)
        self.assertEqual(self.call(views.edit_note, "put", "an", {"title": "mới"}, note_id="1").status_code, 200)
        self.assertEqual(self.note.title, "mới")
        self.assertEqual(self.call(views.remove_note, "delete", "an", {}, note_id="1").status_code, 200)
        self.note.delete.assert_called_once()

    def test_other_and_anonymous_users_reach_nothing(self):
        self.assertEqual(self.call(views.list_notes, "get", "binh").data, [])
        for username, expected in (("binh", 404), (None, 403)):
            self.assertEqual(self.call(views.edit_note, "put", username, {"title": "x"}, note_id="1").status_code, expected)
            self.assertEqual(self.call(views.remove_note, "delete", username, {}, note_id="1").status_code, expected)
        self.assertEqual(self.call(views.list_notes, "get", None).status_code, 403)
        self.assertEqual(self.note.title, "cũ")
        self.note.delete.assert_not_called()

    def test_new_note_belongs_to_the_session_user(self):
        self.call(views.add_note, "post", "binh", {"title": "t", "user": "an"})
        self.assertEqual(self.model.call_args.kwargs["user"], "binh")
