"""/model free: live free-model lists and the buttons that switch to them."""
import unittest
from unittest.mock import MagicMock, patch

from agent import model_catalog, telegram_bot
from core import config


def _response(payload):
    r = MagicMock()
    r.json.return_value = payload
    return r


OPENROUTER = {"data": [
    {"id": "nvidia/nemotron-3-ultra-550b-a55b:free", "created": 300, "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "google/gemma-4-26b-a4b-it:free", "created": 200, "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "nvidia/nemotron-3.5-embed-8b:free", "created": 250, "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "openai/gpt-6", "created": 400, "pricing": {"prompt": "0.00001", "completion": "0.00003"}},
]}
GROQ = {"data": [
    {"id": "qwen/qwen3.8-27b", "created": 20, "active": True},
    {"id": "openai/gpt-oss-120b", "created": 30, "active": True},
    {"id": "whisper-large-v4", "created": 40, "active": True},
    {"id": "old-model", "created": 50, "active": False},
]}
GEMINI = {"models": [
    {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-4-neon", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-pro-latest", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-embedding-2", "supportedGenerationMethods": ["embedContent"]},
    {"name": "models/gemini-4-flash-tts", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-robotics-er-2-preview", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-flash-latest", "supportedGenerationMethods": ["generateContent"]},
]}

SCORES = {"data": [
    {"id": "google/gemini-4-neon", "name": "Google: Gemini 4 Neon", "supported_parameters": ["tools"],
     "benchmarks": {"artificial_analysis": {"intelligence_index": 59}}},
    {"id": "google/gemini-4-hydrogen", "name": "Google: Gemini 4 Hydrogen", "supported_parameters": ["tools"],
     "benchmarks": {"artificial_analysis": {"intelligence_index": 51}}},
    {"id": "google/gemini-3.8-flash", "name": "Google: Gemini 3.8 Flash", "supported_parameters": ["tools"],
     "benchmarks": {"artificial_analysis": {"intelligence_index": None}}},
    {"id": "nvidia/nemotron-3-ultra", "name": "NVIDIA: Nemotron 3 Ultra (free)", "supported_parameters": ["tools"],
     "benchmarks": {"artificial_analysis": {"intelligence_index": 13}}},
    {"id": "openai/gpt-oss-120b", "name": "OpenAI: gpt-oss-120b", "supported_parameters": ["tools"],
     "benchmarks": {"artificial_analysis": {"intelligence_index": 20}}},
    {"id": "qwen/qwen3.8-27b", "name": "Qwen: Qwen3.8 27B", "supported_parameters": [],
     "benchmarks": {"artificial_analysis": {"intelligence_index": 30}}},
    {"id": "google/gemma-4-26b-a4b-it", "name": "Google: Gemma 4"},
]}


def _fake_get(url, **kwargs):
    if "openrouter" in url and "headers" not in kwargs:  # the public list, read for its scores
        return _response(SCORES)
    if "openrouter" in url:
        return _response(OPENROUTER)
    if "groq" in url:
        return _response(GROQ)
    return _response(GEMINI)


class TestFreeModels(unittest.TestCase):
    def setUp(self):
        keys = {"GEMINI_API_KEY": "g", "NVIDIA_API_KEY": "", "GROQ_API_KEY": "q", "OPENROUTER_API_KEY": "o"}
        self.patches = [patch.object(config, k, v) for k, v in keys.items()]
        self.patches.append(patch.object(model_catalog.requests, "get", side_effect=_fake_get))
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_only_free_chat_models_from_providers_with_keys(self):
        lists = {p: ids for p, ids, _ in model_catalog.free_models()}
        self.assertEqual(list(lists), ["gemini", "groq", "openrouter"])  # no NVIDIA key
        self.assertEqual(lists["gemini"], ["gemini-flash-latest", "gemini-4-hydrogen", "gemini-3.8-flash"])
        self.assertEqual(lists["groq"], ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
        self.assertEqual(lists["openrouter"], ["nvidia/nemotron-3-ultra-550b-a55b:free",
                                               "google/gemma-4-26b-a4b-it:free"])

    def test_a_word_narrows_the_list(self):
        self.assertEqual([p for p, _, _ in model_catalog.free_models("groq")], ["groq"])
        lists = {p: ids for p, ids, _ in model_catalog.free_models("gemma")}
        self.assertEqual(lists["openrouter"], ["google/gemma-4-26b-a4b-it:free"])
        self.assertEqual(lists["groq"], [])

    def test_one_provider_failing_still_lists_the_others(self):
        def flaky(url, **kwargs):
            if "groq" in url:
                raise ConnectionError("down")
            return _fake_get(url, **kwargs)
        with patch.object(model_catalog.requests, "get", side_effect=flaky):
            result = {p: (ids, e) for p, ids, e in model_catalog.free_models()}
        self.assertIsNotNone(result["groq"][1])
        self.assertTrue(result["gemini"][0])

    def test_buttons_switch_to_the_prefixed_model(self):
        with patch.object(config, "LLM_MODEL", "groq:openai/gpt-oss-120b"):
            text, markup = telegram_bot.free_models_menu()
        buttons = {b.text: b.callback_data for row in markup.keyboard for b in row}
        self.assertIn("gpt-oss-120b ✓", buttons)
        self.assertEqual(telegram_bot.pick_model_button(buttons["gpt-oss-120b ✓"]), "groq:openai/gpt-oss-120b")
        self.assertEqual(telegram_bot.pick_model_button(buttons["gemma-4-26b-a4b-it:free"]),
                         "openrouter:google/gemma-4-26b-a4b-it:free")
        self.assertTrue(all(len(data.encode()) <= 64 for data in buttons.values()))
        self.assertIsNone(telegram_bot.pick_model_button("model:header"))
        self.assertIsNone(telegram_bot.pick_model_button("model:999"))

    def test_top_models_are_free_scored_and_best_first(self):
        top = model_catalog.top_free_models(model_catalog.benchmarks())
        self.assertEqual(top, [  # no paid Neon, no unscored Flash, no Qwen without tool calls
            ("gemini:gemini-4-hydrogen", "Gemini 4 Hydrogen", 51),
            ("groq:openai/gpt-oss-120b", "gpt-oss-120b", 20),
            ("openrouter:nvidia/nemotron-3-ultra-550b-a55b:free", "Nemotron 3 Ultra", 13),
        ])

    def test_model_menu_has_a_button_with_the_score_per_model(self):
        with patch.object(config, "LLM_MODEL", "groq:openai/gpt-oss-120b"):
            text, markup = telegram_bot.top_models_menu()
        self.assertIn("scores 20/100", text)
        buttons = {b.text: b.callback_data for row in markup.keyboard for b in row}
        self.assertEqual(buttons["Gemini 4 Hydrogen · 51"], "best:gemini:gemini-4-hydrogen")
        self.assertIn("gpt-oss-120b · 20 ✓", buttons)
        self.assertTrue(all(len(data.encode()) <= 64 for data in buttons.values()))

    def test_model_menu_still_names_the_model_when_scores_fail(self):
        with patch.object(config, "LLM_MODEL", "groq:openai/gpt-oss-120b"), \
                patch.object(model_catalog.requests, "get", side_effect=ConnectionError("down")):
            text, markup = telegram_bot.top_models_menu()
        self.assertIn("openai/gpt-oss-120b", text)
        self.assertIsNone(markup)


if __name__ == "__main__":
    unittest.main()
