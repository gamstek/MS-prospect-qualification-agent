import asyncio
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("chainlit"), "requires the Chainlit environment")
class HistoryHttpTests(unittest.TestCase):
    def test_local_session_and_attachment_routes(self):
        from chainlit import data
        from chainlit.user import User
        from starlette.testclient import TestClient

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"CHAINLIT_AUTH_SECRET": "test-only-signing-key-for-local-chat-history"},
        ):
            from mca_harness import chainlit_app as ui
            from mca_harness.chainlit_history_titles import ResearchSubject

            layer = ui.LocalHistoryDataLayer(Path(directory) / "chat.sqlite")

            async def seed():
                for identifier, thread_id in ((ui.LOCAL_USER.identifier, "local"), ("other", "foreign")):
                    user = await layer.create_user(User(identifier=identifier))
                    await layer.import_research_thread(
                        user.id, thread_id, thread_id, "存档报告", "2026-12-02T10:00:00+08:00", [],
                        [{"id": "report", "name": "报告.md", "type": "text", "mime": "text/markdown",
                          "content": "# 已保存的报告"}], {},
                        subject=ResearchSubject("测试学者", "academic", "测试大学"),
                    )

            asyncio.run(seed())
            # Chainlit exits the process in its lifespan shutdown hook.
            client = TestClient(ui.server, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 42000))
            self.addCleanup(client.close)
            with (patch.multiple(data, _data_layer=layer, _data_layer_initialized=True),
                  patch.object(ui, "_history_refresh_at", float("inf"))):
                route = "/mca-history/file/local/report"
                self.assertEqual(client.get("/mca-history/status").json(), {"service": "mca-research-chat"})
                self.assertEqual(client.get(route).status_code, 401)
                label_route = "/mca-history/thread-labels"
                labels = {"thread_ids": ["local", "foreign"]}
                self.assertEqual(client.post(label_route, json=labels).status_code, 401)
                self.assertEqual(client.post("/auth/header", headers={"Origin": "https://other.example"}).status_code, 403)
                self.assertEqual(client.post("/auth/header").status_code, 200)
                settings = client.get("/project/settings").json()
                self.assertTrue(settings["threadResumable"])
                self.assertIs(settings["features"]["spontaneous_file_upload"]["enabled"], False)
                response = client.get(route)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, "# 已保存的报告")
                self.assertTrue(response.headers["content-type"].startswith("text/markdown"))
                self.assertEqual(client.get("/mca-history/file/foreign/report").status_code, 404)
                self.assertEqual(client.post(label_route, json=labels).json(), {
                    "local": {"title": "测试学者 · 测试大学", "subtitle": ""},
                })
                self.assertEqual(client.put("/project/thread", json={
                    "threadId": "local", "name": "我的研究主题",
                }).status_code, 200)
                self.assertEqual(client.post(label_route, json=labels).json()["local"]["title"], "我的研究主题")
