"""Model-agnostic LLM access (Gemini, NVIDIA, OpenRouter, Groq, OpenAI, Anthropic) via litellm."""
import html
import inspect
import json
import re
import threading
import time
import typing

from core import config
from reporting.logger import log

try:
    import litellm
    litellm.suppress_debug_info = True
    litellm.drop_params = True
except Exception:
    litellm = None

# provider -> (config attribute holding the key, default base URL, litellm prefix)
PROVIDER_DEFAULTS = {
    "gemini":    ("GEMINI_API_KEY", None, "gemini/"),
    "nvidia":    ("NVIDIA_API_KEY", "https://integrate.api.nvidia.com/v1", "openai/"),
    "openrouter": ("OPENROUTER_API_KEY", None, "openrouter/"),
    "groq":      ("GROQ_API_KEY", None, "groq/"),
    "openai":    ("OPENAI_API_KEY", None, ""),
    "anthropic": ("ANTHROPIC_API_KEY", None, ""),
}

# Model used when switching to a provider without naming a model.
PROVIDER_MODELS = {
    "gemini":    config.DEFAULT_LLM_MODEL,
    "nvidia":    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "openrouter": "openai/gpt-oss-120b:free",
    "groq":      "openai/gpt-oss-120b",
    "openai":    "gpt-6.1-sol",
    "anthropic": "claude-sonnet-5",
}

# Backup model per provider. Gemini's differs from the default primary so the
# fallback isn't the very model that just failed. (gemini-2.5-flash was retired
# for new users in Nov 2026; Google's 404 names gemini-3.8-flash as its successor.)
FALLBACK_MODELS = {**PROVIDER_MODELS, "gemini": "gemini-3.8-flash"}

RETRY_ATTEMPTS = 3
JSON_TIMEOUT = 60  # Max silence between streamed chunks before switching to the next model.
CHAT_TIMEOUT = 35


# ── Tool schema generation ──────────────────────────────────────────────────

_JSON_TYPES = {int: "integer", float: "number", bool: "boolean", dict: "object", list: "array"}


def _param_type(annotation) -> str:
    if typing.get_origin(annotation) is typing.Union:
        annotation = next((a for a in typing.get_args(annotation) if a is not type(None)), annotation)
    return _JSON_TYPES.get(annotation, "string")


def _param_doc(doc: str, name: str) -> str:
    for line in doc.splitlines():
        line = line.strip()
        if line.startswith(f"{name}:") or line.startswith(f"{name} "):
            return line.split(":", 1)[-1].strip()
    return f"Parameter {name}"


def function_to_openai_tool(fn: typing.Callable) -> dict:
    """Derives an OpenAI-compatible tool schema from a function's signature."""
    doc = (fn.__doc__ or "").strip()
    params = inspect.signature(fn).parameters
    return {
        "type": "function",
        "function": {
            "name": fn.__name__,
            # Only the summary paragraph: parameters are described below, so the
            # docstring's Args section would just repeat them on every call.
            "description": doc.split("\n\n")[0].strip(),
            "parameters": {
                "type": "object",
                "properties": {
                    name: {"type": _param_type(p.annotation), "description": _param_doc(doc, name)}
                    for name, p in params.items()
                },
                "required": [n for n, p in params.items() if p.default is inspect.Parameter.empty],
            },
        },
    }


# ── Provider resolution ─────────────────────────────────────────────────────

def infer_provider(model: str) -> str | None:
    """The provider a model name belongs to, or None when the name doesn't say."""
    name = (model or "").lower().strip()
    if name.startswith(("gemini", "google/")):
        return "gemini"
    if name.startswith("nvidia/") or "nemotron" in name:
        return "nvidia"
    if name.startswith(("claude", "anthropic/")):
        return "anthropic"
    if name.startswith(("gpt", "chatgpt", "openai/")) or re.match(r"o[134](-|$)", name):
        return "openai"
    return None


def split_model(name: str) -> tuple[str | None, str]:
    """('nvidia', 'moonshotai/kimi-k3.1-pro') for 'nvidia:moonshotai/kimi-k3.1-pro'.

    A 'provider:' prefix names the provider outright, for models whose id doesn't
    reveal it (NVIDIA, OpenRouter and Groq host other companies' models).
    Without one, the provider is inferred from the name.
    """
    name = (name or "").strip()
    prefix, sep, rest = name.partition(":")
    if sep and prefix.lower() in PROVIDER_DEFAULTS:
        return prefix.lower(), rest.strip()
    return infer_provider(name), name


def resolve_llm_config() -> dict:
    """Resolves the active provider, model, key, and base URL from config.

    The model name decides the provider; LLM_PROVIDER only matters for a name
    that doesn't reveal one (e.g. a custom model behind LLM_BASE_URL).
    """
    provider, model = split_model(config.LLM_MODEL or config.DEFAULT_LLM_MODEL)
    provider = provider or (config.LLM_PROVIDER or "").lower().strip()
    if not provider:
        provider = next(
            (p for p, (key_attr, _, _) in PROVIDER_DEFAULTS.items() if getattr(config, key_attr, "")),
            "gemini",
        )
    return config_for(provider, model)


def config_for(provider: str, model: str) -> dict:
    """Key and base URL for running `model` on `provider`."""
    key_attr, default_base_url, _ = PROVIDER_DEFAULTS.get(provider, ("", None, ""))
    return {
        "provider": provider,
        "model": model,
        "api_key": config.LLM_API_KEY or getattr(config, key_attr, ""),
        "base_url": config.LLM_BASE_URL or default_base_url,
    }


def resolve_fallback_config(primary: dict) -> dict | None:
    """The backup provider used when the primary keeps failing or its model is gone.

    When the primary was switched away from the code default, the default
    (DEFAULT_LLM_MODEL) is the backup, so a stale or retired model falls back to
    the one the code names. None when no fallback is configured, it has no API
    key, or it is the same model as the primary.
    """
    provider = (config.LLM_FALLBACK_PROVIDER or "").lower().strip()
    if provider not in PROVIDER_DEFAULTS:
        return None
    key_attr, default_base_url, _ = PROVIDER_DEFAULTS[provider]
    model = config.LLM_FALLBACK_MODEL
    if not model:
        default = config.DEFAULT_LLM_MODEL
        use_default = infer_provider(default) == provider and primary["model"] != default
        model = default if use_default else FALLBACK_MODELS[provider]
    api_key = getattr(config, key_attr, "")
    if not api_key or (provider, model) == (primary["provider"], primary["model"]):
        return None
    return {"provider": provider, "model": model, "api_key": api_key,
            "base_url": default_base_url, "fallback": True}


# Providers tried, in order, as a last-resort backup from a different company when
# the configured fallback shares the primary's provider (e.g. both Gemini, both
# overloaded at once). Only providers with an API key set are used.
CROSS_PROVIDER_BACKUPS = ("nvidia", "openai", "anthropic", "gemini")


def resolve_fallback_configs(primary: dict) -> list[dict]:
    """Every backup to try, in order: the configured fallback, then another provider.

    A Google-wide overload (503) hits every Gemini model at once, so when the
    fallback is the same provider as the primary, the first other provider with
    an API key is added after it.
    """
    chain = []
    first = resolve_fallback_config(primary)
    if first:
        chain.append(first)
    used = {primary["provider"]} | {c["provider"] for c in chain}
    if len(used) == 1:
        for provider in CROSS_PROVIDER_BACKUPS:
            key_attr, default_base_url, _ = PROVIDER_DEFAULTS[provider]
            api_key = getattr(config, key_attr, "")
            if provider not in used and api_key:
                chain.append({"provider": provider, "model": FALLBACK_MODELS[provider], "api_key": api_key,
                              "base_url": default_base_url, "fallback": True})
                break
    return chain


# The config that answered this thread's most recent generate_json or
# chat_with_tools call, so footers name the model actually used.
_last_used = threading.local()


def model_label(cfg: dict = None) -> str:
    """Telegram HTML footer naming the model that produced a message."""
    cfg = cfg or getattr(_last_used, "cfg", None) or resolve_llm_config()
    suffix = " (fallback)" if cfg.get("fallback") else ""
    return f"🤖 <i>Model: {html.escape(cfg['model'])}{suffix}</i>"


def format_model_name(provider: str, model_name: str) -> str:
    """Applies the litellm routing prefix a provider needs."""
    prefix = PROVIDER_DEFAULTS.get(provider, ("", None, ""))[2]
    # NVIDIA routes through litellm's "openai/", which is also the start of ids it
    # hosts (openai/gpt-oss-120b), so only a provider's own name counts as already prefixed.
    already = prefix == f"{provider}/" and model_name.startswith(prefix)
    return model_name if already or not prefix else f"{prefix}{model_name}"


# Thinking level for Gemini 3+ models. Left unset, Gemini thinks at its highest
# level and streams nothing while it does, so the planner hit the 120s read
# timeout; an explicit level also makes litellm stream the thoughts, which keeps
# the connection busy. Chat stays light so Telegram replies come back quickly.
PLANNER_REASONING_EFFORT = "medium"
CHAT_REASONING_EFFORT = "low"


def _is_gemini_thinking_level_model(provider: str, model: str) -> bool:
    """Gemini 3 and later take a thinking level (2.x used a token budget)."""
    name = model.lower().split("/")[-1]
    return provider == "gemini" and name.startswith("gemini-") and not name.startswith(("gemini-1", "gemini-2"))


def get_thinking_kwargs(provider: str, model_name: str, effort: str = CHAT_REASONING_EFFORT) -> dict:
    """Enables extended reasoning where the provider supports it."""
    budget = config.LLM_THINKING_BUDGET
    if budget <= 0:
        return {}
    model = model_name.lower()
    if provider == "anthropic" or "claude" in model:
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}
    if re.search(r"\bo[134]\b|^o[134]-", model):
        return {"reasoning_effort": "high"}
    if _is_gemini_thinking_level_model(provider, model):
        return {"reasoning_effort": effort}
    return {}


def _completion_kwargs(cfg: dict, effort: str = CHAT_REASONING_EFFORT) -> tuple[str, dict]:
    model_name = format_model_name(cfg["provider"], cfg["model"])
    kwargs = {"model": model_name, "api_key": cfg["api_key"], "timeout": 60}
    if cfg["base_url"]:
        kwargs["api_base"] = cfg["base_url"]
    kwargs.update(get_thinking_kwargs(cfg["provider"], model_name, effort))
    return model_name, kwargs


def extract_json_from_text(text: str) -> dict:
    """Pulls a JSON object out of a reply, tolerating code fences and think tags."""
    text = re.sub(r"<think>[\s\S]*?</think>", "", text.strip()).strip()
    match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text) or re.search(r"(\{[\s\S]*\})", text)
    return json.loads(match.group(1) if match else text)


def _is_transient_llm_error(e: Exception) -> bool:
    """Rate limits, provider 5xx, connection drops, and timeouts are retryable."""
    names = ("RateLimitError", "InternalServerError", "ServiceUnavailableError", "APIConnectionError", "Timeout")
    transient_types = tuple(t for t in (getattr(litellm, n, None) for n in names) if t is not None)
    if transient_types and isinstance(e, transient_types):
        return True
    msg = str(e).lower()
    return any(t in msg for t in
               ("429", "rate limit", "too many requests", "overloaded", "500", "502", "503", "timeout",
                "timed out"))


def _is_model_unavailable(e: Exception) -> bool:
    """The model id was retired or doesn't exist (HTTP 404); retrying it won't help, another model will."""
    not_found = getattr(litellm, "NotFoundError", None)
    if not_found is not None and isinstance(e, not_found):
        return True
    msg = str(e).lower()
    return "404" in msg and any(t in msg for t in ("not_found", "not found", "no longer available"))


def _is_timeout(e: Exception) -> bool:
    timeout = getattr(litellm, "Timeout", None)
    return (timeout is not None and isinstance(e, timeout)) or "timed out" in str(e).lower()


def _complete(**kwargs):
    """Calls the model, backing off on transient failures."""
    if litellm is None:
        raise RuntimeError("litellm is not installed.")
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return litellm.completion(**kwargs)
        except Exception as e:
            if not _is_transient_llm_error(e) or attempt == RETRY_ATTEMPTS - 1:
                raise
            wait = 3 * (attempt + 1)
            log.warning(f"Transient LLM error ({type(e).__name__}); retrying in {wait}s ({attempt + 1}/{RETRY_ATTEMPTS})")
            time.sleep(wait)


def test_model(cfg: dict):
    """One tiny call to check a model answers at all; raises the provider's error if not."""
    if litellm is None:
        raise RuntimeError("litellm is not installed.")
    _, kwargs = _completion_kwargs(cfg)
    kwargs["timeout"] = CHAT_TIMEOUT
    litellm.completion(messages=[{"role": "user", "content": "Reply with OK."}], **kwargs)


def _stream_text(**kwargs) -> str:
    """Streams a reply and returns its text. Failures go straight to the next model."""
    stream = _complete(stream=True, **kwargs)
    return "".join(chunk.choices[0].delta.content or "" for chunk in stream if chunk.choices)


def friendly_error(e: Exception) -> str:
    """A short, plain-English reason for an AI failure, for Telegram (raw details go to the log)."""
    msg = str(e).lower()
    if _is_timeout(e):
        return "The AI model took too long to answer."
    if _is_model_unavailable(e):
        return "The AI model has been retired or doesn't exist. Use /model to pick another."
    if any(t in msg for t in ("401", "403", "api key", "api_key", "permission", "unauthenticated")):
        return "The AI provider rejected the API key."
    if any(t in msg for t in ("429", "rate limit", "too many requests", "quota", "resource_exhausted")):
        return "The AI provider's rate limit or quota was hit."
    if _is_transient_llm_error(e):
        return "The AI service is overloaded or temporarily down (usually clears within minutes)."
    first_line = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    return first_line[:160] + ("…" if len(first_line) > 160 else "")


# ── Conversation history ────────────────────────────────────────────────────

def trim_history(messages: list, max_messages: int) -> list:
    """Trims history without splitting an assistant tool-call from its results.

    Cutting blindly can leave a `tool` message whose originating `tool_calls`
    was dropped, which providers reject outright, so the cut point is moved
    back to the first message that is safe to start from.
    """
    if len(messages) <= max_messages:
        return messages
    system = [m for m in messages[:1] if m.get("role") == "system"]
    body = messages[len(system):]
    start = max(0, len(body) - max_messages)
    while start < len(body) and (
        body[start].get("role") == "tool" or
        (body[start].get("role") == "assistant" and body[start].get("tool_calls"))
    ):
        start += 1
    return system + body[start:]


def _tool_call_to_dict(tc) -> dict:
    return tc.model_dump() if hasattr(tc, "model_dump") else dict(tc)


def _execute_tool(tool_map: dict, name: str, raw_args) -> str:
    fn = tool_map.get(name)
    if fn is None:
        return f"Error: Tool '{name}' not recognized."
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    except ValueError:
        args = {}
    try:
        if isinstance(args, dict):
            # Ignore hallucinated parameters rather than raising TypeError.
            valid = inspect.signature(fn).parameters.keys()
            return str(fn(**{k: v for k, v in args.items() if k in valid}))
        return str(fn())
    except Exception as e:
        return f"Error executing {name}: {e}"


def tool_calls_made(messages: list, user_text: str) -> list[tuple[str, str, str]]:
    """(tool, arguments, result) for each call made while answering `user_text`, oldest first."""
    asked = max((i for i, m in enumerate(messages) if m.get("content") == user_text), default=len(messages))
    turn = messages[asked:]
    results = {m["tool_call_id"]: m["content"] for m in turn if m.get("role") == "tool"}
    return [(call["function"]["name"], call["function"]["arguments"], results.get(call["id"], "no result"))
            for m in turn for call in m.get("tool_calls", ())]


# ── Public entry points ─────────────────────────────────────────────────────

def _generate_json_with(cfg: dict, messages: list) -> dict:
    log.info(f"Generating JSON via {cfg['provider']} ({cfg['model']})")
    _, kwargs = _completion_kwargs(cfg, effort=PLANNER_REASONING_EFFORT)
    # litellm honours `timeout` over `request_timeout`, so override the shared default.
    kwargs["timeout"] = JSON_TIMEOUT
    # Streamed so the timeout bounds each chunk, not the whole reply: reasoning
    # models can think for minutes on the planner prompt yet never stall.
    # Google advises leaving Gemini 3+ at its default temperature; lower values can
    # make it loop or reason worse (litellm also flags them as deprecated).
    if not _is_gemini_thinking_level_model(cfg["provider"], cfg["model"]):
        kwargs["temperature"] = 0.2
    return extract_json_from_text(_stream_text(messages=messages, **kwargs))


def models_to_try(primary: dict) -> list[dict]:
    """The primary model, then each backup, in the order they are tried."""
    return [primary] + resolve_fallback_configs(primary)


def generate_json(prompt: str, system_instruction: str = "") -> dict:
    """Asks the model for a structured JSON object and parses the reply.

    Simple rule: if a model fails or goes quiet for JSON_TIMEOUT, the next one
    in models_to_try() gets the request. The last failure is raised.
    """
    cfg = resolve_llm_config()
    if not cfg["api_key"]:
        raise ValueError(f"No API key configured for LLM provider '{cfg['provider']}'.")

    messages = ([{"role": "system", "content": system_instruction}] if system_instruction else []) + \
               [{"role": "user", "content": prompt}]
    error = None
    for attempt in models_to_try(cfg):
        if error is not None:
            log.warning(f"Switching to '{attempt['model']}' after: {friendly_error(error)}")
        try:
            result = _generate_json_with(attempt, messages)
            _last_used.cfg = attempt
            return result
        except Exception as e:
            log.error(f"LLM '{attempt['model']}' failed: {e}", exc_info=True)
            error = e
    raise error


def _chat_turn(cfg: dict, messages: list, tool_map: dict, tool_schemas: list, max_iterations: int) -> str:
    """Runs the tool loop on one model, appending to `messages`; raises on API errors."""
    _, kwargs = _completion_kwargs(cfg)

    def complete(**extra):
        return _complete(messages=messages, temperature=0.1, request_timeout=CHAT_TIMEOUT,
                         **kwargs, **extra).choices[0].message

    def ask(prompt: str) -> str:
        """Appends a user nudge and returns the model's plain-text answer."""
        messages.append({"role": "user", "content": prompt})
        return (complete().content or "").strip()

    for _ in range(max_iterations):
        message = complete(tools=tool_schemas or None)
        tool_calls = getattr(message, "tool_calls", None)

        entry = {"role": "assistant", "content": message.content or ""}
        if tool_calls:
            entry["tool_calls"] = [_tool_call_to_dict(tc) for tc in tool_calls]
        messages.append(entry)

        if not tool_calls:
            content = (message.content or "").strip()
            if content:
                return content

            # Empty reply after tools ran: ask once for the summary. An empty
            # reply otherwise stays empty, and the caller shows the live status.
            if any(m.get("role") == "tool" for m in messages):
                log.info("Model returned empty content after tools; prompting for summary...")
                return ask("Please summarise the results and current status in a friendly, concise response.")
            return ""

        for call in tool_calls:
            name = call.function.name
            log.info(f"LLM tool call: {name}({call.function.arguments})")
            result = _execute_tool(tool_map, name, call.function.arguments)
            log.info(f"Tool {name} result: {result[:500]}")
            messages.append({
                "role": "tool",
                "tool_call_id": getattr(call, "id", name),
                "name": name,
                "content": result,
            })

    # Iteration budget exhausted mid-tool-loop: ask for a closing summary.
    return ask("Summarise the actions taken and your conclusion.") or "Completed actions."


def chat_with_tools(history: list, user_text: str, tools: list,
                    system_instruction: str = "", max_iterations: int = 12) -> tuple[str, list]:
    """Runs a tool-calling conversation turn and returns (reply, new history).

    If a model fails before any tool has run, the turn restarts on the next
    model in models_to_try(). Once a tool has acted (e.g. started the charger)
    the turn is not replayed, so no action can run twice.
    """
    cfg = resolve_llm_config()
    if not cfg["api_key"]:
        message = f"API key is missing for LLM provider '{cfg['provider']}'. Please configure it."
        log.error(message)
        return message, history
    log.info(f"Chat via {cfg['provider']} ({cfg['model']})")

    tool_map = {fn.__name__: fn for fn in tools}
    tool_schemas = [function_to_openai_tool(fn) for fn in tools]

    def fresh_messages() -> list:
        messages = list(history or [])
        if system_instruction and not any(m.get("role") == "system" for m in messages):
            messages.insert(0, {"role": "system", "content": system_instruction})
        if user_text:
            messages.append({"role": "user", "content": user_text})
        return messages

    error = None
    for attempt in models_to_try(cfg):
        messages = fresh_messages()
        turn_start = len(messages)
        if error is not None:
            log.warning(f"Retrying the chat turn on '{attempt['model']}' after: {friendly_error(error)}")
        try:
            reply = _chat_turn(attempt, messages, tool_map, tool_schemas, max_iterations)
            _last_used.cfg = attempt
            return reply, messages
        except Exception as e:
            log.error(f"Chat via '{attempt['model']}' failed: {e}", exc_info=True)
            error = e
            # Never replay a turn once a tool has acted (e.g. started the charger).
            if any(m.get("role") == "tool" for m in messages[turn_start:]):
                break
    return f"⚠️ Couldn't reach the AI model: {friendly_error(error)}", messages
