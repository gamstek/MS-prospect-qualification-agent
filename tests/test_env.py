"""Tests for the dependency-free .env loader and hosted-LLM guard."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from mca_harness import app
from mca_harness.env import load_dotenv, parse_dotenv


class DotenvParserTests(unittest.TestCase):
    def test_parse_basic_quotes_comments_and_export(self):
        text = "\n".join([
            "# comment",
            "export MCA_LLM_BASE_URL=https://open.bigmodel.cn/api/paas/v4",
            "MCA_LLM_MODEL='glm-5.3-flash'",
            'MCA_LLM_API_KEY="abc#def"',
            "",
            "ignored line",
            "1BAD=value",
        ])
        values = parse_dotenv(text)
        self.assertEqual(values["MCA_LLM_BASE_URL"],
                         "https://open.bigmodel.cn/api/paas/v4")
        self.assertEqual(values["MCA_LLM_MODEL"], "glm-5.3-flash")
        self.assertEqual(values["MCA_LLM_API_KEY"], "abc#def")
        self.assertNotIn("1BAD", values)

    def test_parse_empty_value(self):
        values = parse_dotenv("MCA_LLM_API_KEY=\nMCA_LLM_MODEL=glm-x\n")
        self.assertEqual(values["MCA_LLM_API_KEY"], "")
        self.assertEqual(values["MCA_LLM_MODEL"], "glm-x")

    def test_parse_does_not_strip_inline_comment_from_value(self):
        values = parse_dotenv("MCA_LLM_API_KEY=abc#def\n")
        self.assertEqual(values["MCA_LLM_API_KEY"], "abc#def")


class DotenvLoadTests(unittest.TestCase):
    def test_load_does_not_override_existing_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("MCA_TEST_ENV=a\nMCA_TEST_ENV2='b'\n", encoding="utf-8")
            old = os.environ.get("MCA_TEST_ENV")
            os.environ["MCA_TEST_ENV"] = "existing"
            try:
                loaded = load_dotenv(path)
                self.assertNotIn("MCA_TEST_ENV", loaded)
                self.assertEqual(os.environ["MCA_TEST_ENV"], "existing")
                self.assertEqual(os.environ["MCA_TEST_ENV2"], "b")
            finally:
                if old is None:
                    os.environ.pop("MCA_TEST_ENV", None)
                else:
                    os.environ["MCA_TEST_ENV"] = old
                os.environ.pop("MCA_TEST_ENV2", None)

    def test_load_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("MCA_TEST_OVERRIDE=new\n", encoding="utf-8")
            os.environ["MCA_TEST_OVERRIDE"] = "old"
            try:
                load_dotenv(path, override=True)
                self.assertEqual(os.environ["MCA_TEST_OVERRIDE"], "new")
            finally:
                os.environ.pop("MCA_TEST_OVERRIDE", None)

    def test_missing_file_is_ignored(self):
        self.assertEqual(load_dotenv("/no/such/.env"), {})


class HostedLlmGuardTests(unittest.TestCase):
    def _llm(self, base_url, api_key=""):
        from mca_harness.runtime.planner import LlmConfig
        return LlmConfig(base_url=base_url, api_key=api_key, model="m")

    def test_hosted_llm_requires_key(self):
        self.assertFalse(app._llm_usable(self._llm("https://open.bigmodel.cn/api/paas/v4")))
        self.assertTrue(app._llm_usable(
            self._llm("https://open.bigmodel.cn/api/paas/v4", "k")))

    def test_local_llm_may_run_without_key(self):
        self.assertTrue(app._llm_usable(self._llm("http://127.0.0.1:8000/v1")))
        self.assertTrue(app._llm_usable(self._llm("http://localhost:8000/v1")))

    def test_allow_no_key_escape_hatch(self):
        old = os.environ.get("MCA_LLM_ALLOW_NO_KEY")
        os.environ["MCA_LLM_ALLOW_NO_KEY"] = "1"
        try:
            self.assertTrue(app._llm_usable(self._llm("https://example.com/v1")))
        finally:
            if old is None:
                os.environ.pop("MCA_LLM_ALLOW_NO_KEY", None)
            else:
                os.environ["MCA_LLM_ALLOW_NO_KEY"] = old

    def test_none_is_not_usable(self):
        self.assertFalse(app._llm_usable(None))


if __name__ == "__main__":
    unittest.main()
