"""Offline regression tests for AI responses and provider failover.

No credentials, provider calls or databases are required.
Run from the repository root: python -m unittest discover -s tests -p 'test_quality.py'
"""
import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx


def load_agents():
    config = ModuleType("config")
    for name in (
        "GEMINI_API_KEY", "GROQ_API_KEY", "GROQ_FALLBACK_MODEL",
        "ONLINECOMPILER_API_KEY", "OPENROUTER_API_KEY",
    ):
        setattr(config, name, "")
    config.GEMINI_DEFAULT_MODEL = "gemini-test"
    config.GROQ_MODEL = "groq-test"
    config.OPENROUTER_MODEL = "openrouter-test"
    config.OPENROUTER_FALLBACK_MODELS = []
    db = ModuleType("db")
    db.get_agents = AsyncMock(return_value={"router": {}, "mathematics": {}})
    db.get_ui_text = AsyncMock(return_value="English")
    db.log_event = AsyncMock()
    google = ModuleType("google")
    genai = ModuleType("google.genai")
    genai.Client = lambda **kwargs: None
    genai.types = SimpleNamespace(
        Tool=lambda **kwargs: kwargs,
        GoogleSearch=lambda: {},
        GenerateContentConfig=lambda **kwargs: kwargs,
    )
    google.genai = genai
    source = Path(__file__).resolve().parent.parent / "agents.py"
    if not source.exists():
        source = Path(__file__).resolve().parent / "agents.py"
    spec = importlib.util.spec_from_file_location("quality_test_agents", source)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"config": config, "db": db, "google": google, "google.genai": genai}):
        spec.loader.exec_module(module)
    return module


agents = load_agents()


class TestRoute(unittest.TestCase):
    def test_invalid_braces_and_fields(self):
        result = agents._parse_route(
            '{"note":"ignored"} garbage {"agent":"math", "mode":"bad"}',
            "Original", 2,
        )
        self.assertEqual(result["agent"], "direct")
        self.assertEqual(result["mode"], 2)
        self.assertEqual(result["task"], "Original")

    def test_false_string_and_bad_mode(self):
        result = agents._parse_route(
            '{"agent":"mathematics","mode":{"bad":1},'
            '"needs_verification":"false","task":["bad"]} trailing {}',
            "Original", 2,
        )
        self.assertFalse(result["needs_verification"])
        self.assertEqual(result["mode"], 2)
        self.assertEqual(result["task"], "Original")

    def test_code_is_not_reformatted(self):
        fence = chr(96)*3
        code = fence + '\npython = r"\\frac{1}{2}"\n  # ## test\n' + fence
        result = agents.sanitize_for_telegram(r"Answer \(\frac{1}{2}\geq1\)" + "\n" + code)
        self.assertIn("≥1", result)
        self.assertIn(code, result)


class TestProvider(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        agents._PROVIDER_COOLDOWN_UNTIL.clear()

    async def test_rate_limited_account_not_called_again(self):
        provider = AsyncMock(side_effect=[agents.ProviderError(429), "ok", "ok"])
        with patch.object(agents, "_connected_providers", return_value=["groq", "openrouter"]), \
             patch.object(agents, "_call_provider", provider):
            self.assertEqual(await agents._generate_free_first("hello", ""), ("ok", "openrouter"))
            self.assertEqual(await agents._generate_free_first("again", ""), ("ok", "openrouter"))
            self.assertEqual([call.kwargs["provider"] for call in provider.call_args_list],
                             ["groq", "openrouter", "openrouter"])

    async def test_all_cooling_no_requests(self):
        with patch.object(agents, "_connected_providers", return_value=["groq"]), \
             patch.object(agents, "_call_provider", AsyncMock()) as provider:
            agents._mark_cooldown("groq", agents.ProviderError(429))
            with self.assertRaises(agents.ProviderError) as raised:
                await agents._generate_free_first("question", "")
            self.assertEqual(raised.exception.status_code, 429)
            provider.assert_not_called()

    async def test_provider_timeout_cancels(self):
        cancelled = asyncio.Event()
        async def slow(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.set()
        with patch.object(agents, "PROVIDER_TIMEOUT_SECONDS", 0.01), \
             patch.object(agents, "_call_groq", slow):
            with self.assertRaises(agents.ProviderError):
                await agents._call_provider("groq", "hello", "")
        self.assertTrue(cancelled.is_set())

    async def test_http_auth_failure_does_not_try_more_models(self):
        http = AsyncMock()
        http.__aenter__.return_value = http
        http.post.return_value = httpx.Response(401, text="sensitive response body")
        with patch.object(agents.httpx, "AsyncClient", return_value=http):
            with self.assertRaises(agents.ProviderError) as raised:
                await agents._call_openai_compatible("https://invalid.test", "fake", ["a", "b"], "x", "")
        self.assertEqual(http.post.await_count, 1)
        self.assertNotIn("sensitive", str(raised.exception))

    async def test_http_transient_and_empty_fallback(self):
        http = AsyncMock()
        http.__aenter__.return_value = http
        http.post.side_effect = [
            httpx.Response(503),
            httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}),
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                      "usage": {"prompt_tokens": "invalid", "completion_tokens": 1}}),
        ]
        with patch.object(agents.httpx, "AsyncClient", return_value=http):
            result = await agents._call_openai_compatible(
                "https://invalid.test", "fake", ["a", "b", "c"], "x", "", provider_label="groq",
            )
        self.assertEqual(result, "ok")
        self.assertEqual(http.post.await_count, 3)

    async def test_async_gemini_retries_empty(self):
        generate = AsyncMock(side_effect=[SimpleNamespace(text=""), SimpleNamespace(text="done")])
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
        with patch.object(agents, "gemini_client", client), patch.object(agents.asyncio, "sleep", AsyncMock()):
            self.assertEqual(await agents._call_gemini("question", ""), "done")
        self.assertEqual(generate.await_count, 2)

    async def test_research_avoids_ungrounded_council(self):
        with patch.object(agents, "_connected_providers", return_value=["groq", "gemini", "openrouter"]), \
             patch.object(agents, "_generate_free_first", AsyncMock(return_value=("ok", "gemini"))) as fallback:
            result = await agents._generate_council("today?", "", "English", use_google_search=True)
        self.assertEqual(result, ("ok", "gemini"))
        self.assertTrue(fallback.call_args.kwargs["use_google_search"])

    async def test_ungrounded_fallback_prompt(self):
        with patch.object(agents, "_call_groq", AsyncMock(return_value="no live search")) as provider:
            await agents._call_provider("groq", "today?", "system", use_google_search=True)
        self.assertIn("No live web search", provider.call_args.args[1])


class TestEntryPoint(unittest.IsolatedAsyncioTestCase):
    async def test_original_question_preserved_on_bad_route(self):
        route = '{"agent":"mathematics","mode":"bad","task":"different task","needs_verification":false}'
        with patch.object(agents, "_check_security_guard", return_value=None), \
             patch.object(agents, "_generate_free_first", AsyncMock(side_effect=[(route, "groq"), ("42", "groq")])) as generate:
            result = await agents.process_user_question(
                123, "Solve x + 2 = 44", "en", 2,
                [{"role": "user", "content": "Use previous context"}],
            )
        self.assertEqual(result["kind"], "text")
        self.assertEqual(result["text"], "42")
        self.assertEqual(generate.await_count, 2)
        self.assertIn("Solve x + 2 = 44", generate.call_args.kwargs["prompt"])
        self.assertIn("Use previous context", generate.call_args.kwargs["prompt"])

    async def test_tutor_mode_does_not_accept_fast_direct_answer(self):
        route = '{"agent":"direct","mode":1,"task":"question","direct_answer":"too short"}'
        with patch.object(agents, "_check_security_guard", return_value=None), \
             patch.object(agents, "_generate_free_first", AsyncMock(side_effect=[(route, "groq"), ("tutor response", "groq")])) as generate:
            result = await agents.process_user_question(123, "question", "en", 1, [], active_mode="tutor")
        self.assertEqual(result["text"], "tutor response")
        self.assertIn("РЕПЕТИТОР", generate.call_args.kwargs["system_instruction"])


if __name__ == "__main__":
    unittest.main()

