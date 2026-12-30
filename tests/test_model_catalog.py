"""/model free: live free-model lists and the buttons that switch to them."""
import unittest
from unittest.mock import MagicMock, patch

from agent import model_catalog, telegram_bot
from core import config


def _response(payload):
    r = MagicMock()
    r.json.return_value = payload
    return r


def _aa(score):
    return {"benchmarks": {"artificial_analysis": {"intelligence_index": score}, "design_arena": []}}


OPENROUTER = {"data": [
    {"id": "nvidia/nemotron-3-ultra-550b-a55b:free", "created": 300, "benchmarks": None, "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "google/gemma-4-26b-a4b-it:free", "created": 200, "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "nvidia/nemotron-3.5-embed-8b:free", "created": 250, "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "openai/gpt-6", "created": 400, "pricing": {"prompt": "0.00001", "completion": "0.00003"}, **_aa(60)},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b", "created": 300, "pricing": {"prompt": "0.000001"}, **_aa(12)},
    {"id": "google/gemini-4-hydrogen", "created": 390, "pricing": {"prompt": "0.000001"}, **_aa(54.2)},
    {"id": "google/gemini-4-neon", "created": 395, "pricing": {"prompt": "0.000009"}, **_aa(59)},
    {"id": "openai/gpt-oss-120b", "created": 100, "pricing": {"prompt": "0.000001"}, **_aa(4)},
    {"id": "openai/gpt-oss-120b:free", "created": 100, "pricing": {"prompt": "0", "completion": "0"}},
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
    {"name": "models/gemini-omni-1.2-flash", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-4-neon", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-embedding-2", "supportedGenerationMethods": ["embedContent"]},
    {"name": "models/gemini-4-flash-tts", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-robotics-er-2-preview", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-flash-latest", "supportedGenerationMethods": ["generateContent"]},
]}


def _fake_get(url, **kwargs):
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
                                               "google/gemma-4-26b-a4b-it:free",
                                               "openai/gpt-oss-120b:free"])

    def test_a_word_narrows_the_list(self):
        self.assertEqual([p for p, _, _ in model_catalog.free_models("groq")], ["groq"])
        lists = {p: ids for p, ids, _ in model_catalog.free_models("gemma")}
        self.assertEqual(lists["openrouter"], ["google/gemma-4-26b-a4b-it:free"])
        self.assertEqual(lists["groq"], [])

    def test_one_provider_failing_still_lists_the_others(self):
        def flaky(url, **kwargs):
            if "groq" in url:
                raise ConnectionError("down")
            return _fake_get(url)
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

    def test_top_models_are_free_ranked_and_listed_once(self):
        # Paid Neon and GPT-6 score higher but aren't free; gpt-oss is on Groq and OpenRouter.
        self.assertEqual(model_catalog.top_free_models(), [
            ("gemini:gemini-4-hydrogen", 54.2),
            ("openrouter:nvidia/nemotron-3-ultra-550b-a55b:free", 12),
            ("groq:openai/gpt-oss-120b", 4),
        ])

    def test_model_menu_shows_scores_and_moves_the_tick(self):
        with patch.object(config, "LLM_MODEL", ""):  # the default, gemini-4-hydrogen
            text, markup = telegram_bot.top_models_menu()
        labels = [b.text for row in markup.keyboard for b in row]
        self.assertEqual(labels, ["gemini-4-hydrogen · 54/100 ✓", "nemotron-3-ultra-550b-a55b · 12/100",
                                  "gpt-oss-120b · 4/100"])
        self.assertIn("gemini-4-hydrogen", text)
        with patch.object(config, "LLM_MODEL", "groq:openai/gpt-oss-120b"):
            markup = telegram_bot.retick_model_buttons(markup)
        labels = [b.text for row in markup.keyboard for b in row]
        self.assertEqual([t for t in labels if t.endswith("✓")], ["gpt-oss-120b · 4/100 ✓"])

    def test_buttons_of_an_older_menu_keep_their_model(self):
        _, old = telegram_bot.top_models_menu()
        telegram_bot.free_models_menu("groq")
        self.assertEqual(telegram_bot.pick_model_button(old.keyboard[0][0].callback_data), "gemini:gemini-4-hydrogen")

    def test_model_menu_still_answers_without_scores(self):
        with patch.object(model_catalog, "benchmark_scores", side_effect=ConnectionError("down")):
            text, markup = telegram_bot.top_models_menu()
        self.assertIsNone(markup)
        self.assertIn("/model free", text)


if __name__ == "__main__":
    unittest.main()
