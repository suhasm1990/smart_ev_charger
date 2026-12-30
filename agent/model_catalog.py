"""Live free chat models from each provider: ranked by benchmark for /model, in full for /model free.

Only providers whose API key is set are asked. Each list comes straight from the
provider, so new free models appear without a code change; picking one still goes
through the test call in switch_llm_model before it is saved.
"""
import requests

from agent.llm_client import PROVIDER_DEFAULTS
from core import config
from reporting.logger import log

# Providers listed, in this order. OpenAI and Anthropic have no free tier.
FREE_PROVIDERS = ("gemini", "nvidia", "groq", "openrouter")

# Model ids with these words are speech, embedding, safety, code-completion,
# robotics or image models, not chat. (A tap on one that slips through fails the
# test call, so nothing breaks.)
_NOT_CHAT = ("embed", "rerank", "guard", "safety", "whisper", "tts", "orpheus", "reward",
             "image", "audio", "live", "parse", "clip", "ocr", "detector", "retriever",
             "starcoder", "gliner", "pii", "cosmos", "calibration", "robotics", "banana")

# Google's API doesn't say which Gemini models are free, so these words come from
# its pricing page (Dec 2026). A model without one (Pro, Neon, Carbon...) may be billed,
# and so may Omni, the video model, even when it's a Flash.
_GEMINI_FREE = ("flash", "hydrogen", "helium")

_OPENROUTER_MODELS = "https://openrouter.ai/api/v1/models"


def _get(url: str, key: str = "") -> dict:
    r = requests.get(url, headers={"Authorization": f"Bearer {key}"} if key else {}, timeout=15)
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
    names = sorted((n for n in names if n.startswith("gemini") and "omni" not in n
                    and any(w in n for w in _GEMINI_FREE)), reverse=True)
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
    models = _get(_OPENROUTER_MODELS, key)["data"]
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


def _base_name(model_id: str) -> str:
    """'kimi-k3.1-pro' for 'moonshotai/kimi-k3.1-pro:free': the part hosts agree on."""
    return model_id.split("/")[-1].split(":")[0].lower()


def benchmark_scores() -> dict[str, float]:
    """Model base name -> Artificial Analysis Intelligence Index (0-100, higher is better).

    OpenRouter publishes the scores in its public model list, which needs no key.
    """
    scores = {}
    for m in _get(_OPENROUTER_MODELS)["data"]:
        score = ((m.get("benchmarks") or {}).get("artificial_analysis") or {}).get("intelligence_index")
        if score is not None:
            scores[_base_name(m["id"])] = score
    return scores


def top_free_models(count: int = 6) -> list[tuple[str, float]]:
    """The highest-scoring free models as ('provider:model id', score), best first.

    A model several providers host is listed once, under the first of them.
    """
    scores = benchmark_scores()
    best = {}
    for provider, ids, error in free_models():
        if error is not None:
            log.warning(f"Free models from {provider} unavailable: {error}")
        for model_id in ids:
            name = _base_name(model_id)
            if name in scores:
                best.setdefault(name, (f"{provider}:{model_id}", scores[name]))
    return sorted(best.values(), key=lambda m: -m[1])[:count]
