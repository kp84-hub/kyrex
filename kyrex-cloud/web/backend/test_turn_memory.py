"""Focused tests for the streaming turn's memory assembly."""
import threading
import unittest
from unittest.mock import patch

import chat_service as service


class TurnMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = self.enterContext(patch.object(
            service.chat_privacy, "settings", return_value={"share_saved_memory": True}))
        self.saved = self.enterContext(patch.object(service.chat_memory, "context", return_value="saved"))
        self.recall = self.enterContext(patch.object(service.chat_continuity, "context", return_value=" recall"))

    async def read(self, bot="owner-bot"):
        return await service._turn_memory("owner", bot, "query", [], "current")

    async def test_overlap_and_order(self):
        barrier = threading.Barrier(2, timeout=3)

        def lookup(value):
            def run(*args, **kwargs):
                barrier.wait()
                return value
            return run

        self.saved.side_effect = lookup("saved")
        self.recall.side_effect = lookup(" recall")
        self.assertEqual(await self.read(), "\n\nsaved recall")
        self.saved.assert_called_once_with("owner")
        self.assertEqual(self.recall.call_args.args[:4], ("owner", "owner-bot", "query", []))
        self.assertEqual(self.recall.call_args.kwargs["current_id"], "current")

    async def test_saved_off(self):
        self.settings.return_value = {"share_saved_memory": False}
        self.assertEqual(await self.read(), " recall")
        self.saved.assert_not_called()

    async def test_plain_chat(self):
        self.assertEqual(await self.read(None), "\n\nsaved")
        self.recall.assert_not_called()

    async def test_memory_outage(self):
        self.saved.side_effect = service.chat_memory.MemoryError("offline")
        self.assertEqual(await self.read(), " recall")

    async def test_recall_outage(self):
        self.recall.side_effect = RuntimeError("private transcript")
        with self.assertLogs(service.__name__, "WARNING") as logs:
            self.assertEqual(await self.read(), "\n\nsaved")
        self.assertNotIn("private transcript", str(logs.output))
