import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core.database import DatabaseClient
from core.operator_views import OperatorViewClient, OperatorViewConfig
from core.signals import SignalPulse
from core.vault import Vault


class OperatorViewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "vault.db"
        DatabaseClient(self.path).initialize()
        self.vault = Vault(self.path)
        self.issue = self.vault.create_issue({"title": "inspected"})
        self.views = OperatorViewClient(self.path, config=OperatorViewConfig(event_limit=2, preview_characters=500))

    def test_history_cursor_pages_exact_issue_without_duplicates(self):
        other = self.vault.create_issue({"title": "other"})
        for index in range(5):
            self.vault.record(SignalPulse(source_agent="fixture", payload={"issue_id": self.issue, "index": index}))
        self.vault.record(SignalPulse(source_agent="fixture", payload={"issue_id": other, "secret_other": True}))
        cursors, before = [], None
        while True:
            page = self.views.events(self.issue, before=before)
            cursors.extend(item["cursor"] for item in page["items"])
            self.assertTrue(all("secret_other" not in item["preview"] for item in page["items"]))
            before = page["next_before"]
            if before is None:
                break
        self.assertEqual(len(cursors), 6)
        self.assertEqual(len(set(cursors)), 6)

    def test_event_preview_omits_thinking_and_bounds_untrusted_text(self):
        self.vault.record(SignalPulse(source_agent="pi", payload={"issue_id": self.issue,
            "event": {"type": "message_end", "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "private-reasoning-marker"}, {"type": "text", "text": "x" * 4000}]}}}))
        item = self.views.events(self.issue)["items"][0]
        self.assertNotIn("private-reasoning-marker", item["preview"])
        self.assertEqual(len(item["preview"]), 500)
        self.assertTrue(item["truncated"])

    def test_queued_messages_are_visible_with_authenticated_actor(self):
        self.vault.append_message(self.issue, "Additional context", actor="operator")
        detail = self.views.issue(self.issue)
        self.assertEqual(detail["messages"][0]["actor"], "operator")
        self.assertEqual(detail["messages"][0]["body"], "Additional context")
        self.assertIsNone(self.views.issue("missing"))
        self.assertIsNone(self.views.verification("missing"))
