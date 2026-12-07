"""Live list of the free chat models each provider offers, for /model free.

Only providers whose API key is set are asked. Each list comes straight from the
provider, so new free models appear without a code change; picking one still goes
through the test call in switch_llm_model before it is saved.
"""
import requests

from agent.llm_client import PROVIDER_DEFAULTS
from core import config

# Providers listed, in this order. OpenAI and Anthropic have no free tier.
FREE_PROVIDERS = ("gemini", "nvidia", "groq", "openrouter")

# Model ids with these words are speech, embedding, safety, code-completion,
# robotics or image models, not chat. (A tap on one that slips through fails the
# test call, so nothing breaks.)
_NOT_CHAT = ("embed", "rerank", "guard", "safety", "whisper", "tts", "orpheus", "reward",
             "image", "audio", "live", "parse", "clip", "ocr", "detector", "retriever",
             "starcoder", "gliner", "pii", "cosmos", "calibration", "robotics", "banana")


def _get(url: str, key: str) -> dict:
    r = requests.get(url, headers={"Authorization": f"Bearer {key}"}, timeout=15)
    r.raise_for_status()
    return r.json()


def _newest_first(models: list[dict]) -> list[str]:
    return [m["id"] for m in sorted(models, key=lambda m: (-(m.get("created") or 0), m["id"]))]


def _gemini(key: str) -> list[str]:
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                     params={"pageSize": 1000}, headers={"x-goog-api-key": key}, timeout=15)
    r.raise_for_status()
    names = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    # No release dates here: Google's "-latest" aliases first, then a higher version first.
    names = sorted((n for n in names if n.startswith("gemini")), reverse=True)
    return sorted(names, key=lambda n: not n.endswith("-latest"))


def _nvidia(key: str) -> list[str]:
    # Every model in NVIDIA's API catalog is free to call for developers (rate-limited).
    # Its "created" dates are all one placeholder, so this list is alphabetical.
    return _newest_first(_get("https://integrate.api.nvidia.com/v1/models", key)["data"])


def _groq(key: str) -> list[str]:
    # Groq's free plan covers every active model, with per-model daily limits.
    return _newest_first([m for m in _get("https://api.groq.com/openai/v1/models", key)["data"]
                          if m.get("active", True)])


def _openrouter(key: str) -> list[str]:
    # Free models carry a ":free" suffix and $0 prompt and completion prices.
    models = _get("https://openrouter.ai/api/v1/models", key)["data"]
    return _newest_first([m for m in models if m["id"].endswith(":free")
                          or all(str(m.get("pricing", {}).get(k)) == "0" for k in ("prompt", "completion"))])


_FETCHERS = {"gemini": _gemini, "nvidia": _nvidia, "groq": _groq, "openrouter": _openrouter}


def free_models(word: str = "") -> list[tuple[str, list[str], Exception | None]]:
    """(provider, chat model ids, error) for each provider with a key.

    `word` narrows the list: a provider name shows only that provider, anything
    else keeps the model ids that contain it.
    """
    word = (word or "").strip().lower()
    providers = [p for p in FREE_PROVIDERS if getattr(config, PROVIDER_DEFAULTS[p][0], "")]
    if word in providers:
        providers, word = [word], ""
    result = []
    for provider in providers:
        try:
            ids = _FETCHERS[provider](getattr(config, PROVIDER_DEFAULTS[provider][0]))
            ids = [i for i in ids if word in i.lower() and not any(t in i.lower() for t in _NOT_CHAT)]
            result.append((provider, ids, None))
        except Exception as e:
            result.append((provider, [], e))
    return result
