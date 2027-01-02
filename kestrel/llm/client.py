"""LLM access.

Two clients:
  - OllamaClient: minimal SYNC client used only by preflight (doctor).
  - LLMClient: the async, config-driven, OpenAI-compatible client used by the pipeline.

The async client encodes the per-backend differences (SPEC.md 8.1/8.4/8.5) that are SILENT if
crossed: json_schema vs json_object structured output, and reasoning_effort vs chat_template_kwargs
vs neither for thinking control. Schema normalization (union ["X","null"] -> "X" + drop from
required) is applied ONCE here, in json_schema mode.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from kestrel import netloc
from kestrel.config import BackendConfig, HostedModelCaps, JsonMode, Settings
from kestrel.errors import PROVIDER_DECLINED_PREFIX
from kestrel.llm import chatgpt_plan, claude_plan, credit, egress, engine_cycle, opencode_go
from kestrel.llm.credit import OutOfCredit

if TYPE_CHECKING:
    from kestrel.llm.consent import EscalationApproval

_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.DOTALL | re.IGNORECASE)
# Qwen3's template opens <think> in the PROMPT, so a reply can be reasoning, a lone </think>, then
# the answer, with no opening tag (D-LLM-9). Everything up to and including it is reasoning.
_LONE_CLOSE_RE = re.compile(r"^.*?</think(?:ing)?>", re.DOTALL | re.IGNORECASE)


def reply_text(content: object) -> str:
    """The text of a chat reply's `message.content` (D-LLM-990). A string is the text. A list of
    parts is the join of the parts' "text" fields (a part that is not a mapping with a string
    `text` adds nothing). Anything else (None, a number, a mapping) is no text at all: the guard
    then repairs once and quarantines it like any unusable reply. Never parsed or guessed at."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    return ""


def reply_raw(content: object) -> str:
    """What the provider sent as `message.content`, kept as the raw reply when it is not text
    (D-LLM-990 amendment 1): "" for a string (the text is the raw reply), else its JSON. Kept for
    the quarantine row only; it is never parsed as the answer."""
    if isinstance(content, str):
        return ""
    return json.dumps(content, default=str)


def strip_think_text(text: str) -> str:
    """Drop reasoning spans: paired <think>...</think> first, then everything up to and
    including a lone </think> (defensive; the instruct models do not think at all)."""
    return _LONE_CLOSE_RE.sub("", _THINK_RE.sub("", text))


# ============================================================ sync preflight client (doctor)
class OllamaClient:
    def __init__(self, base_url: str, native_url: str, api_key: str = "ollama") -> None:
        self.base_url = base_url.rstrip("/")
        self.native_url = native_url.rstrip("/")
        self.api_key = api_key

    def version(self, timeout: float | httpx.Timeout = 5.0) -> str:
        r = egress.send_sync("GET", f"{self.native_url}/api/version", purpose="local",
                             timeout=timeout)
        r.raise_for_status()
        return r.json().get("version", "")

    def list_models(self, timeout: float = 10.0) -> list[str]:
        r = egress.send_sync("GET", f"{self.native_url}/api/tags", purpose="local",
                             timeout=timeout)
        r.raise_for_status()
        return [m["name"] for m in r.json().get("models", [])]

    def list_models_with_digests(self, timeout: float = 10.0) -> list[dict[str, str]]:
        """Return each installed model as {"name": ..., "digest": ...}.
        Issue #166 M2: digest verification."""
        r = egress.send_sync("GET", f"{self.native_url}/api/tags", purpose="local",
                             timeout=timeout)
        r.raise_for_status()
        return [
            {"name": m["name"], "digest": m.get("digest", "")}
            for m in r.json().get("models", [])
        ]

    def unload_others(self, keep: str | None = None, timeout: float = 30.0) -> int:
        """Unload every loaded model except `keep` (the doctor's probes; #112). Same logic as the
        async client's recovery: /api/ps, then keep_alive 0 per model. Never raises."""
        if not recovery_allowed(self.native_url, self.base_url):
            return 0
        try:
            r = egress.send_sync("GET", f"{self.native_url}/api/ps", purpose="local",
                                 timeout=timeout)
            r.raise_for_status()
            names = loaded_model_names(r.json())
        except (httpx.HTTPError, ValueError):
            return 0
        sent = 0
        for name in names:
            if same_model(name, keep):
                continue
            try:
                r = egress.send_sync("POST", f"{self.native_url}/api/generate", purpose="local",
                                     json=unload_body(name), timeout=timeout)
            except httpx.HTTPError:
                continue
            if r.is_success:  # only a 2xx answer is an unload Ollama took (D-VRAM-3 round 9)
                sent += 1
        return sent

    def show(self, model: str, timeout: float = 15.0) -> dict:
        r = egress.send_sync("POST", f"{self.native_url}/api/show", purpose="local",
                             json={"name": model}, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def effective_num_ctx(self, model: str) -> int | None:
        info = self.show(model)
        params = info.get("parameters", "")
        if isinstance(params, str):
            m = re.search(r"^\s*num_ctx\s+(\d+)", params, re.MULTILINE)
            if m:
                return int(m.group(1))
        elif isinstance(params, dict) and "num_ctx" in params:
            return int(params["num_ctx"])
        return None

    def max_context(self, model: str) -> int | None:
        """Model's max context from model_info '<arch>.context_length'; for display only."""
        info = self.show(model)
        for key, val in (info.get("model_info") or {}).items():
            if key.endswith("context_length") and isinstance(val, int):
                return val
        return None

    def chat(
        self,
        model: str,
        messages: list[dict],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        response_format: dict | None = None,
        timeout: float = 180.0,
    ) -> str:
        body: dict = {"model": model, "messages": messages}
        if temperature is not None:
            body["temperature"] = temperature
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        if response_format is not None:
            body["response_format"] = response_format
        note_used(model, self.base_url)
        r = egress.send_sync(
            "POST",
            f"{self.base_url}/chat/completions",
            purpose="local",
            json=body,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=timeout,
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"] or ""

    def chat_with_usage(
        self,
        model: str,
        messages: list[dict],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        timeout: float = 180.0,
    ) -> tuple[str, int | None]:
        """Like chat(), also returning the completion_tokens the server reports (None if absent).
        The doctor's thinking check judges the reply and the tokens it cost (D-LLM-9)."""
        body: dict = {"model": model, "messages": messages}
        if temperature is not None:
            body["temperature"] = temperature
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        note_used(model, self.base_url)
        r = egress.send_sync(
            "POST",
            f"{self.base_url}/chat/completions",
            purpose="local",
            json=body,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=timeout,
        )
        r.raise_for_status()
        data = r.json()
        used = (data.get("usage") or {}).get("completion_tokens")
        return data["choices"][0]["message"]["content"] or "", (
            int(used) if isinstance(used, int | float) else None
        )

    @staticmethod
    def strip_think(text: str) -> str:
        return strip_think_text(text)

    @staticmethod
    def has_think(text: str) -> bool:
        return "<think" in text.lower()


# ==================================================================== schema normalization
def normalize_schema(node: Any) -> Any:
    """Rewrite optional-via-null unions to a plain type and drop those fields from `required`
    (SPEC.md 8.5). Handles BOTH the PROMPTS.md form {"type": ["X","null"]} and pydantic's
    {"anyOf": [{"type":"X"}, {"type":"null"}]}. Also unwraps single-element allOf and strips the
    advisory-only `title`/`default` keys so the result stays inside the constrained-decoding subset.
    """
    if isinstance(node, list):
        return [normalize_schema(x) for x in node]
    if not isinstance(node, dict):
        return node

    node = {k: v for k, v in node.items() if k not in ("title", "default")}

    # unwrap allOf: [single]
    if "allOf" in node and isinstance(node["allOf"], list) and len(node["allOf"]) == 1:
        merged = dict(node["allOf"][0])
        merged.update({k: v for k, v in node.items() if k != "allOf"})
        node = merged

    # anyOf with a null branch -> the non-null branch(es)
    if "anyOf" in node and isinstance(node["anyOf"], list):
        branches = node["anyOf"]
        non_null = [b for b in branches if not (isinstance(b, dict) and b.get("type") == "null")]
        if len(non_null) < len(branches) and len(non_null) == 1:
            merged = dict(non_null[0])
            merged.update({k: v for k, v in node.items() if k != "anyOf"})
            node = merged

    # type: ["X", "null"] -> "X"
    t = node.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        node["type"] = non_null[0] if len(non_null) == 1 else non_null

    # recurse and compute which properties were optional-via-null (to drop from required)
    if isinstance(node.get("properties"), dict):
        optional_keys = set()
        new_props = {}
        for key, sub in node["properties"].items():
            if _is_nullable(sub):
                optional_keys.add(key)
            new_props[key] = normalize_schema(sub)
        node["properties"] = new_props
        if optional_keys and isinstance(node.get("required"), list):
            node["required"] = [r for r in node["required"] if r not in optional_keys]
    if "items" in node:
        node["items"] = normalize_schema(node["items"])
    if isinstance(node.get("$defs"), dict):
        node["$defs"] = {k: normalize_schema(v) for k, v in node["$defs"].items()}
    if isinstance(node.get("additionalProperties"), dict):
        node["additionalProperties"] = normalize_schema(node["additionalProperties"])
    return node


def _is_nullable(sub: Any) -> bool:
    if not isinstance(sub, dict):
        return False
    t = sub.get("type")
    if isinstance(t, list) and "null" in t:
        return True
    if isinstance(sub.get("anyOf"), list):
        return any(isinstance(b, dict) and b.get("type") == "null" for b in sub["anyOf"])
    return False


def strict_schema(node: Any) -> Any:
    """Rewrite a normalized schema into the OpenAI-style `strict` dialect that hosted endpoints
    validate before running: every object carries `additionalProperties: false` and lists EVERY
    property in `required`; a property that was optional becomes `anyOf: [X, {"type":"null"}]`,
    which strict mode accepts and which pydantic accepts too, because every optional field in
    PROMPTS.md/schemas.py is `X | None = None`. Without this a strict request is rejected with
    HTTP 400 after the operator has confirmed the send and the payload has left the machine."""
    if isinstance(node, list):
        return [strict_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    node = dict(node)
    if isinstance(node.get("additionalProperties"), dict):
        # A free-form dict field (dict[str, X]) has no strict-mode representation: strict rejects
        # any additionalProperties other than false. No shipped hosted schema has one; refusing
        # here turns a would-be HTTP 400 after the send into a clear error before it.
        raise ValueError(
            "strict schema: free-form dict fields (additionalProperties as a schema) cannot be "
            "sent to an online strict endpoint"
        )
    if isinstance(node.get("properties"), dict):
        required = set(node.get("required") or [])
        props = {}
        for key, sub in node["properties"].items():
            sub = strict_schema(sub)
            if key not in required and not _is_nullable(sub):
                sub = {"anyOf": [sub, {"type": "null"}]}
            props[key] = sub
        node["properties"] = props
        node["required"] = list(props)
        node["additionalProperties"] = False
    elif node.get("type") == "object" and "additionalProperties" not in node:
        node["additionalProperties"] = False
    if "items" in node:
        node["items"] = strict_schema(node["items"])
    if isinstance(node.get("anyOf"), list):
        node["anyOf"] = [strict_schema(b) for b in node["anyOf"]]
    if isinstance(node.get("$defs"), dict):
        node["$defs"] = {k: strict_schema(v) for k, v in node["$defs"].items()}
    return node


def drop_array_bounds(node: Any) -> Any:
    """Remove `minItems`/`maxItems`. The Claude API's structured outputs reject array bounds
    other than minItems 0 or 1; the bound is advisory everywhere and the schemas' validators cap
    the list anyway (schemas._dedupe_cap), so dropping it changes nothing but the 400."""
    if isinstance(node, list):
        return [drop_array_bounds(x) for x in node]
    if not isinstance(node, dict):
        return node
    return {k: drop_array_bounds(v) for k, v in node.items() if k not in ("minItems", "maxItems")}


# OpenRouter model families on which `maxItems`/`minItems` inside a strict json_schema are known
# to be accepted (structured_outputs on OpenAI and Google models). Array bounds are not on the
# verified constrained-decoding keyword list (CLAUDE.md, Platform traps), and Anthropic models
# reject any bound other than 0 or 1 with HTTP 400, so every other hosted request leaves them out;
# the post-parse cap (schemas._dedupe_cap) is the real guard either way.
_ARRAY_BOUNDS_SAFE_PREFIXES = ("openai/", "google/")


def keeps_array_bounds(model: str) -> bool:
    """Whether a hosted strict schema for OpenRouter `model` may carry array bounds."""
    return model.startswith(_ARRAY_BOUNDS_SAFE_PREFIXES)


def json_schema_for(model_cls: type) -> dict:
    """A constrained-decoding-safe JSON schema for a pydantic model: its json schema, normalized."""
    return normalize_schema(model_cls.model_json_schema())


# ==================================================================== request-body builder
_PROMPT_ONLY_RULE = (
    "\n\nReply with only that JSON object: no prose, no markdown fences, nothing before or after "
    "it. Use only the listed property names and enum values, and list each array value once."
)


def _embed_schema_in_system(
    messages: list[dict], schema: dict, *, prompt_only: bool = False
) -> list[dict]:
    text = "\n\nReturn a single JSON object conforming exactly to this JSON Schema:\n" + json.dumps(
        schema
    )
    if prompt_only:
        # No response_format at all (D-UI-48 "prompt" mode): the instruction is the only guide,
        # and the guard still validates the reply (hard rule 3).
        text += _PROMPT_ONLY_RULE
    for m in messages:
        if m.get("role") == "system":
            m["content"] = (m.get("content") or "") + text
            return messages
    messages.insert(0, {"role": "system", "content": text.strip()})
    return messages


def build_request_body(
    *,
    model: str,
    messages: list[dict],
    backend: BackendConfig,
    temperature: float | None,
    max_tokens: int | None,
    schema: dict | None = None,
    schema_name: str = "response",
    reasoning_hint: str | None = None,
    caps: HostedModelCaps | None = None,
    repair: bool = False,
) -> dict:
    """Construct the exact /v1/chat/completions body for a backend. Crossing json_mode or
    thinking_control is silent, so each is driven strictly by the backend config, except that
    on OpenRouter the model's own recorded capability (`caps`, D-UI-48) picks the JSON mode."""
    body: dict = {"model": model, "messages": [dict(m) for m in messages]}
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens

    mode = request_json_mode(backend, caps)
    if schema is not None:
        if mode == "schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": normalize_schema(schema)},
            }
        elif mode == "json_object":  # no grammar, so the schema goes into the system prompt
            body["response_format"] = {"type": "json_object"}
            body["messages"] = _embed_schema_in_system(body["messages"], normalize_schema(schema))
        else:  # "prompt": the model takes neither; the instruction alone asks for the object
            body["messages"] = _embed_schema_in_system(
                body["messages"], normalize_schema(schema), prompt_only=True
            )

    if backend.thinking_control == "reasoning_effort":
        body["reasoning_effort"] = "none"  # Ollama
    elif backend.thinking_control == "chat_template_kwargs":
        body["chat_template_kwargs"] = {"enable_thinking": False}  # oMLX / vLLM
    # thinking_control == "none": neither

    if is_openrouter(backend):
        _apply_openrouter_options(
            body, backend, reasoning_hint, mode=mode, caps=caps, repair=repair
        )
    elif backend.provider == "openai":
        _apply_openai_options(body, backend, reasoning_hint)
    return body


def is_openrouter(backend: BackendConfig) -> bool:
    """Whether BACKEND is OpenRouter: the one place that decides it (D-PRIV-39101), for the privacy
    options (`data_collection`, `zdr`) and everything else this client sends only there. Its
    `provider` says so, or its address is OpenRouter's: a `provider` that a damaged settings file
    lost, or that a restored backup renamed, reads "generic", and a request to OpenRouter's
    address must still carry this computer's privacy options."""
    if backend.provider == "openrouter":
        return True
    # The host the request is sent to, as the sender reads it: httpx also takes U+3002, U+FF0E
    # and U+FF61 as a full stop, which another reading of the address would miss.
    try:
        host = httpx.URL(backend.base_url or "").raw_host.decode("ascii").lower().rstrip(".")
    except (httpx.InvalidURL, ValueError, TypeError):
        return False  # an address httpx refuses is never sent to
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def request_json_mode(backend: BackendConfig, caps: HostedModelCaps | None = None) -> JsonMode:
    """The JSON mode one request uses. On OpenRouter a model's recorded capability wins (a model
    that lists only response_format cannot take a strict schema, and one that lists neither
    takes no response_format at all); everywhere else the backend's `json_mode` decides."""
    if is_openrouter(backend) and caps is not None:
        # "unknown" (the model's record could not be fetched when it was assigned) is sent as
        # JSON mode, which routes on any endpoint taking response_format, never strict.
        return "json_object" if caps.json_mode == "unknown" else caps.json_mode
    return "schema" if backend.json_mode == "json_schema" else "json_object"


# OpenAI model families that take no sampling parameters (temperature is rejected unless it is
# the default) and expose `reasoning_effort` instead. Matched on the id prefix; anything else
# (gpt-4o, gpt-4.1, chatgpt-*) is treated as a plain chat model.
_OPENAI_REASONING_PREFIXES = ("o1", "o3", "o4", "gpt-5")

# OpenAI `reasoning_effort` values. "xhigh" and "max" are not accepted there and would turn every
# call into a 400, so a value outside this set sends nothing (model default). The Settings page
# offers exactly this list (providers.EFFORT_LEVELS mirrors it).
_OPENAI_EFFORTS = ("none", "minimal", "low", "medium", "high")


def openai_is_reasoning_model(model: str) -> bool:
    return model.startswith(_OPENAI_REASONING_PREFIXES)


def _apply_openai_options(
    body: dict, backend: BackendConfig, reasoning_hint: str | None = None
) -> None:
    """OpenAI-direct body fields. `max_tokens` is deprecated there in favor of
    `max_completion_tokens`, which every current model accepts and the reasoning families
    require. Reasoning models (o-series, gpt-5) reject a non-default temperature, so it is dropped
    for them rather than failing every call. The schema goes strict, as on OpenRouter, because
    OpenAI enforces the strict dialect (every property required, additionalProperties false)."""
    if "max_tokens" in body:
        body["max_completion_tokens"] = body.pop("max_tokens")
    if openai_is_reasoning_model(str(body.get("model") or "")):
        body.pop("temperature", None)
        if backend.hosted.reasoning_effort in _OPENAI_EFFORTS:
            body["reasoning_effort"] = backend.hosted.reasoning_effort
        elif backend.hosted.reasoning_effort is None and reasoning_hint in _OPENAI_EFFORTS:
            body["reasoning_effort"] = reasoning_hint
    if backend.json_mode == "json_schema" and "response_format" in body:
        js = body["response_format"]["json_schema"]
        js["strict"] = True
        # Array bounds are not verified on OpenAI-direct strict mode: left out (Platform traps).
        js["schema"] = drop_array_bounds(strict_schema(js["schema"]))


_PENALTY_FIELDS = ("repetition_penalty", "frequency_penalty")


def openrouter_effort_none_verified(caps: HostedModelCaps | None) -> bool:
    """Whether an OpenRouter model takes the verified reasoning-off shape,
    `reasoning: {effort: "none"}` (REFERENCES.md): its record lists the reasoning field and marks
    reasoning optional. Anything else (no record, mandatory reasoning, only `include_reasoning`)
    gets the unverified `enabled: false` fallback, which the model may ignore and keep thinking."""
    if caps is None or caps.reasoning_mandatory is not False or caps.params is None:
        return False
    return "reasoning" in caps.params or "reasoning_effort" in caps.params


def _apply_openrouter_options(
    body: dict,
    backend: BackendConfig,
    reasoning_hint: str | None = None,
    *,
    mode: JsonMode = "schema",
    caps: HostedModelCaps | None = None,
    repair: bool = False,
) -> None:
    """OpenRouter-only body fields (REFERENCES.md: provider routing, reasoning, usage accounting).
    `require_parameters` is what stops a schema'd request from silently landing on an endpoint
    that ignores response_format; `data_collection`/`zdr` are the privacy controls; `usage.include`
    makes the response carry the USD cost so the transmission record can state it.

    A JSON-mode or prompt-only model (D-UI-48) is sent with require_parameters off: there is no
    schema for an endpoint to ignore, and requiring every parameter would route the request
    nowhere. Its schema stays in the prompt and is not rewritten to the strict dialect."""
    h = backend.hosted
    require = h.require_parameters if mode == "schema" else False
    provider: dict = {
        "require_parameters": require,
        "data_collection": h.data_collection,
    }
    if h.zdr:
        provider["zdr"] = True
    body["provider"] = provider
    if h.reasoning_effort is not None:
        body["reasoning"] = {"effort": h.reasoning_effort}
    elif reasoning_hint == "none":
        # Reasoning off (D-IMPORT-4: `effort: low` left a DeepSeek reasoning model thinking
        # through the whole 3,000-token cap of an extraction call). The request schema (SDK
        # 1.3.59) carries only `reasoning.effort` (none among its values) and `summary`;
        # `enabled` appears on the MODEL record, where `mandatory` models reject effort none.
        # So: effort "none" where the model's record says it takes the reasoning field and
        # reasoning is not mandatory; otherwise `enabled: false`, the switch the model record
        # documents. Both need the live check on the operator's machine (REFERENCES.md); a
        # 400 either way quarantines with the provider's text (hard rule 3).
        if openrouter_effort_none_verified(caps):
            body["reasoning"] = {"effort": "none"}
        else:
            body["reasoning"] = {"enabled": False}
    elif reasoning_hint is not None:
        # The prompt's own hint (D-IMPORT-3): an extraction prompt needs little thinking, and a
        # reasoning model's default spends the output budget before the answer starts. The
        # operator's explicit setting above always wins.
        body["reasoning"] = {"effort": reasoning_hint}
    body["usage"] = {"include": True}
    known = caps.params if caps is not None else None
    def routable(name: str) -> bool:
        # With require_parameters on, OpenRouter routes only to an endpoint that supports EVERY
        # parameter sent, so a penalty beside a strict schema needs one endpoint with both; if
        # none exists every call is a 404. Sendable therefore when require_parameters is off (an
        # endpoint without the field just ignores it), or when the model's supported_parameters
        # lists both the penalty and structured_outputs. That list is the union over the model's
        # endpoints, so it cannot prove one endpoint has both: a residual risk, which surfaces
        # as the provider's 404 text, never as a silent drop.
        return not require or (
            known is not None and name in known and "structured_outputs" in known
        )

    for name in _PENALTY_FIELDS:
        value = getattr(h, name)
        if value is not None and routable(name):  # against generation loops (D-LLM-2)
            body[name] = value
    if (
        repair
        and h.repair_frequency_penalty is not None
        and not any(n in body for n in _PENALTY_FIELDS)
        and known is not None
        and "repetition_penalty" not in known
        and "frequency_penalty" in known
        and routable("frequency_penalty")
    ):
        # The repair of a looping reply (D-LLM-5) on a model that does not take
        # repetition_penalty: frequency_penalty, but only because the model lists it. Neither
        # listed: nothing is sent, and require_parameters is never turned off to make room for a
        # penalty (that could route a schema'd request to an endpoint ignoring response_format).
        body["frequency_penalty"] = h.repair_frequency_penalty
    rf = body.get("response_format")
    if mode == "schema" and isinstance(rf, dict) and rf.get("type") == "json_schema":
        js = rf["json_schema"]
        js["strict"] = True
        js["schema"] = strict_schema(js["schema"])
        if not keeps_array_bounds(str(body.get("model") or "")):
            # anthropic/* answers a maxItems above 1 with HTTP 400; outside the families where
            # bounds are known safe, they are left out (the post-parse cap still applies).
            js["schema"] = drop_array_bounds(js["schema"])


def build_responses_body(
    *,
    model: str,
    messages: list[dict],
    temperature: float | None,
    max_tokens: int | None,
    schema: dict | None = None,
    schema_name: str = "response",
) -> dict:
    """The OpenAI Responses-protocol body (/v1/responses), used for openmodel.ai, whose
    chat-completions endpoint no longer exists. Same messages in, structured output requested via
    `text.format` rather than `response_format`. The schema is normalized exactly as in
    chat-completions mode so both protocols see one grammar."""
    # store: false asks the provider not to retain the request and output server-side (the
    # Responses protocol defaults to retention). OpenRouter's path has data_collection for this;
    # this is the openmodel.ai equivalent, and whether openmodel honors it is unverified.
    # System prompt goes in `instructions` (openmodel.ai and OpenAI both document it that way);
    # `input` carries only the user and assistant turns.
    system_parts = [m.get("content") or "" for m in messages if m.get("role") == "system"]
    turns = [dict(m) for m in messages if m.get("role") in ("user", "assistant")]
    body: dict = {"model": model, "input": turns, "store": False}
    if schema is not None:
        system_parts.append(
            "Reply with only a JSON object that matches the required schema, and nothing else."
        )
    if system_parts:
        body["instructions"] = "\n\n".join(system_parts)
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_output_tokens"] = max_tokens
    if schema is not None:
        body["text"] = {
            "format": {
                "type": "json_schema",
                "name": schema_name,
                "strict": True,
                # Array bounds are unverified on this protocol: left out (Platform traps).
                "schema": drop_array_bounds(strict_schema(normalize_schema(schema))),
            }
        }
    return body


def responses_output_text(data: dict) -> str:
    """Extract the assistant text from a Responses-protocol reply. Prefers the convenience field
    `output_text`; otherwise concatenates every `output_text` content part of every `message`
    output item, which is the documented canonical shape. Refusals and reasoning items are not
    text and are skipped, so a refusal surfaces as an empty (unparseable) response, not prose."""
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    parts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text":
                parts.append(part.get("text") or "")
    return "".join(parts)


# The Messages protocol version header. One value for every backend that speaks the protocol.
ANTHROPIC_VERSION = "2023-06-01"

# Anthropic `output_config.effort` levels. "none" and "minimal" are OpenRouter/OpenAI words and
# are not sent to the Claude API.
_ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Claude models think by default and the thinking counts against `max_tokens`, which cannot be
# turned off on the current family. A tier's local cap (300 tokens for a Tier 1 verdict) would
# therefore stop the reply inside the thinking and quarantine every item; the cap is raised to this
# floor on the Claude API. It is a ceiling, not a spend: only produced tokens are billed.
ANTHROPIC_MIN_MAX_TOKENS = 8192


def build_messages_body(
    *,
    model: str,
    messages: list[dict],
    temperature: float | None,
    max_tokens: int | None,
    schema: dict | None = None,
    schema_name: str = "response",
    backend: BackendConfig | None = None,
) -> dict:
    """The Anthropic Messages protocol body (/v1/messages). Two dialects:

    openmodel.ai (and generic): the system message becomes the top-level `system`; `max_tokens`
    is required by the protocol. Structured output is a forced tool call: the schema is the
    tool's `input_schema` and `tool_choice` names it, so the reply is the tool's `input` object
    and nothing else. Thinking is off unless requested, so nothing is sent for it.

    Claude API direct (`backend.provider == "anthropic"`): structured output is the API's own
    `output_config.format` json_schema, which guarantees the first content block is text holding
    valid JSON, and no tool is declared (current Claude models reject a forced `tool_choice`).
    No sampling parameter is sent: the Claude 5 family rejects `temperature`, and omitting it is
    harmless on older models. Thinking is left at the model's default and its depth is the
    operator's `hosted.reasoning_effort`, when it is one of the API's effort levels."""
    anthropic = backend is not None and backend.provider == "anthropic"
    system_parts = [m.get("content") or "" for m in messages if m.get("role") == "system"]
    turns = [
        {"role": m["role"], "content": m.get("content") or ""}
        for m in messages
        if m.get("role") in ("user", "assistant")
    ]
    body: dict = {"model": model, "messages": turns, "max_tokens": max_tokens or 4096}
    if anthropic:
        body["max_tokens"] = max(body["max_tokens"], ANTHROPIC_MIN_MAX_TOKENS)
        if system_parts:
            body["system"] = "\n\n".join(system_parts)
        output_config: dict = {}
        if schema is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": drop_array_bounds(strict_schema(normalize_schema(schema))),
            }
        effort = backend.hosted.reasoning_effort if backend is not None else None
        if effort in _ANTHROPIC_EFFORTS:
            output_config["effort"] = effort
        if output_config:
            body["output_config"] = output_config
        return body
    if schema is not None:
        # openmodel.ai: "tool use may vary by provider" on the Messages protocol. The forced tool
        # call is the primary path; this one line lets a provider that answers in text instead
        # still produce the JSON object the validator expects (hard rule 3, no prose).
        system_parts.append(
            f"Answer by calling the tool `{schema_name}`. If you cannot call tools, reply with "
            "only a JSON object that matches that tool's input_schema, and nothing else."
        )
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    if temperature is not None:
        body["temperature"] = temperature
    if schema is not None:
        body["tools"] = [
            {
                "name": schema_name,
                "description": "Return the structured result for this request.",
                "input_schema": drop_array_bounds(strict_schema(normalize_schema(schema))),
            }
        ]
        body["tool_choice"] = {"type": "tool", "name": schema_name}
    return body


def messages_output_text(data: dict) -> str:
    """Extract the reply from a Messages-protocol response. A `tool_use` block carries the
    structured object (serialized back to JSON for the same parse-and-validate path as every
    other protocol); otherwise the `text` blocks are joined. Thinking blocks are skipped."""
    tool_inputs = []
    texts: list[str] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
            tool_inputs.append(block["input"])
        elif block.get("type") == "text":
            texts.append(block.get("text") or "")
    if tool_inputs:
        return json.dumps(tool_inputs[0])
    return "".join(texts)


def _never_left(exc: BaseException) -> bool:
    """True only when the request provably never reached the provider, so re-sending it cannot
    duplicate an egress.

    The distinction the `request error:` label cannot carry: a refused connection, a DNS failure or
    a connect timeout means no bytes arrived; an HTTP error status means the provider received the
    entire payload and answered (401 bad key, 429 rate limit, 500); a read timeout means the request
    went out and the answer was slow. Only the first group is safe to retry (review).

    Deliberately conservative: anything not positively identified as a connection failure counts as
    egressed: re-sending operator data off-machine is the one error that cannot be undone."""
    import httpx

    # Another request may have put the plan on hold while this request checked consent.
    # The door reports whether it stopped this send before handing it to the transport.
    if isinstance(exc, (ChatGPTPlanLimit, ClaudePlanLimit)):
        return exc.sent is False
    # A transport failure that is NOT a connect-phase failure.
    if isinstance(exc, ProviderError):
        return False
    if isinstance(exc, (httpx.ConnectTimeout, httpx.ConnectError)):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.TransportError)):
        # Read/write timeouts and mid-stream drops happen AFTER the request was sent.
        return False
    # A refused connection is the one socket-level failure that happens before any byte is sent.
    # A reset or an abort can arrive after the provider has the whole request, so they count as
    # egressed like every other unproven case (D-RR1-5).
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, (socket.gaierror, socket.herror)):
        return True  # DNS
    return False


class ModelDeclined(RuntimeError):
    """A 200 whose content is, by the provider's own account, not an answer: a safety refusal
    (Anthropic `stop_reason: "refusal"`, OpenAI `message.refusal`) or a reply stopped at
    `max_tokens` inside the Messages protocol. The guard treats it as a structural failure of this
    call: no repair (the model would decline again), one quarantine row with the reason and the
    raw response, no worker retry (hard rule 3). It is not a request error: the request was
    accepted and billed."""

    def __init__(
        self,
        reason: str,
        raw: str,
        *,
        reasoning_exhausted: bool = False,
        degenerate: bool = False,
        truncated: bool = False,
        sent_max_tokens: int | None = None,
        external: bool = False,
        content: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float | None = None,
        latency_ms: int = 0,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.raw = raw
        # The cap was spent on reasoning with nothing (or almost nothing) written: the one case
        # a re-ask with reasoning off can answer (D-IMPORT-4).
        self.reasoning_exhausted = reasoning_exhausted
        # The reply was a generation loop (one value repeated until the cap, D-LLM-2): a failed
        # attempt, so the guard makes its one repair rather than quarantining at once.
        self.degenerate = degenerate
        # The reply was cut at the output cap with no sign of a loop or of reasoning eating the
        # budget: a longer answer than the cap allowed. The guard retries it once with a larger
        # budget (D-LLM-7); `sent_max_tokens` is the cap this request actually carried.
        self.truncated = truncated
        self.sent_max_tokens = sent_max_tokens
        # Whether the backend was external. Only an external reply is retried larger: a local
        # model's num_ctx is sized per tier (SPEC 8.2), and a doubled output budget could push the
        # prompt past it, which Ollama truncates silently.
        self.external = external
        self.content = content
        # What the declined call cost: it was accepted and billed, so the guard adds it to the
        # transmission record like any other attempt.
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.cost_usd = cost_usd
        self.latency_ms = latency_ms


def messages_stop_problem(data: dict) -> str | None:
    """Why a Messages-protocol reply is not an answer, or None. Current Claude models answer HTTP
    200 with `stop_reason: "refusal"` (and a `stop_details` category) when a safety classifier
    declines; `stop_reason: "max_tokens"` means the reply, thinking included, hit the cap and any
    JSON in it is cut. Either way the content is not the structured object and must quarantine
    with that reason, never be parsed as one."""
    stop = data.get("stop_reason")
    if stop == "refusal":
        details = data.get("stop_details")
        category = details.get("category") if isinstance(details, dict) else None
        reason = "the provider's safety classifier declined this request (stop_reason: refusal"
        return f"{reason}, category: {category})" if category else f"{reason})"
    if stop == "max_tokens":
        return "the reply hit max_tokens before the structured object was complete"
    return None


def _complete_json(content: str) -> bool:
    """Whether a capped reply still holds a whole JSON object. A locate-and-load only, the same
    one the guard applies (no field parsing); schema validation happens in the guard."""
    from kestrel.llm.guard import extract_json

    try:
        return isinstance(json.loads(extract_json(content)), dict)
    except (ValueError, RecursionError):
        return False


REASONING_RETRY_SHARE = 0.5


def choices_finish(data: dict) -> str | None:
    """The first choice's finish_reason of a chat-completions reply, or None."""
    choices = data.get("choices") or [{}]
    first = choices[0] if isinstance(choices[0], dict) else {}
    return first.get("finish_reason")


def reasoning_exhausted(data: dict) -> bool:
    """A chat-completions reply stopped at the cap with the budget spent on reasoning and no
    usable content: the provider's usage says so, or the content is empty at a length stop."""
    choices = data.get("choices") or [{}]
    first = choices[0] if isinstance(choices[0], dict) else {}
    if first.get("finish_reason") != "length":
        return False
    usage = data.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    used = usage.get("completion_tokens") or 0
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    content = reply_text((first.get("message") or {}).get("content"))
    if not content.strip():
        return True  # nothing written at all: the cap went to thinking (or to nothing)
    if reasoning and used:
        # Half or more of the budget went to thinking: a re-ask with reasoning off frees that
        # half for the answer. 0.9 missed the 0.4.x Tier 2 overruns (7,000 of 8,000 reasoning).
        return reasoning >= REASONING_RETRY_SHARE * used
    return False


def chat_stop_problem(
    data: dict,
    max_tokens: int | None = None,
    *,
    reasoning_off: bool = False,
    setting: str | None = None,
) -> str | None:
    """Why a chat-completions reply is not an answer, or None. `finish_reason: "length"` means
    the output, reasoning included, hit the cap: the JSON is cut or, on a reasoning model whose
    thinking used the whole budget, empty. Parsing it gave "invalid JSON: Expecting value" and a
    repair at the same cap failed the same way, a minute and two bills later (0.2.0 import). The
    reason names the budget and how much of it went to reasoning so the fix is clear.

    `reasoning_off` is true when this request already asked for no reasoning (the guard's re-ask,
    or a prompt that declares `reasoning: none`): lowering the effort cannot help then, so the
    text says the reply needs more output tokens and names `setting`, the key that raises the
    budget (D-LLM-1)."""
    choices = data.get("choices") or [{}]
    finish = choices[0].get("finish_reason") if isinstance(choices[0], dict) else None
    if finish == "content_filter":
        return "the provider's content filter stopped this reply (finish_reason: content_filter)"
    if finish != "length":
        return None
    usage = data.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    used = usage.get("completion_tokens")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    cap = f"max_tokens {max_tokens}" if max_tokens else "max_tokens"
    spent = f"; {used} output tokens" if used else ""
    if reasoning:
        spent += f", {reasoning} of them reasoning"
    if reasoning_off:
        where = f"raise {setting}" if setting else "raise the tier's max_tokens"
        return (
            f"the reply hit {cap} before the structured object was complete{spent}, with "
            f"reasoning already off. The reply needs more output tokens: {where}"
        )
    if setting:
        return (
            f"the reply hit {cap} before the structured object was complete{spent}. Raise "
            f"{setting}, or lower the reasoning effort under Settings > Online models"
        )
    return (
        f"the reply hit {cap} before the structured object was complete{spent}. Raise the "
        "prompt's max_tokens, or lower the reasoning effort under Settings > Online models"
    )


class ProviderError(RuntimeError):
    """An HTTP error from an LLM backend with the provider's own message attached, so a 401 (bad
    key), 402 (no credits), 404 (no endpoint honors the parameters), or 429 (rate limit) reads as
    what it is in the quarantine record rather than as a bare status line."""

    def __init__(
        self, status: int, message: str, url: str, codes: tuple[str, ...] = ()
    ) -> None:
        if status == 404 and "data policy" in message.lower():
            # OpenRouter: every endpoint for this model was excluded by the privacy rule Kestrel
            # sends (data_collection deny), usually because it is a free model (D-UI-32).
            message = (
                f"{message}. In plain words: no provider serves this model under Kestrel's "
                "privacy setting, which blocks providers that may train on your data and "
                "overrides your OpenRouter account setting. Pick a paid model, or allow those "
                "providers under Settings > This computer > Free models only (Allow models "
                "that may train)"
            )
        if status == 402 and "max_tokens" in message.lower():
            message = f"{credit.TOO_BIG_NOTE} {message}"
        # The address keeps its host only (D-DIAG-710): the path or query of a custom provider
        # address can carry a token, and this text reaches quarantine records and log lines.
        host = netloc.log_host(url)
        super().__init__(f"HTTP {status} from {host}: {message}")
        self.status = status
        self.message = message
        self.url = host
        # The error code/type strings the body carried (`INSUFFICIENT_BALANCE`, `billing_error`),
        # for classifying the failure; never shown (D-SEC-2).
        self.codes = codes


class ModelLoadCrashed(ProviderError):
    """Ollama's model server died while loading a model (HTTP 500 "llama-server process has
    terminated", exit 0xc0000005) and the one retry after unloading the other models failed too
    (#112). A ProviderError, so the worker's existing failure handling still applies; the page
    maps this type to: "The local AI stopped while loading the model. Kestrel tried again;
    restart Ollama if it keeps happening." """

    PLAIN_MESSAGE = (
        "The local AI stopped while loading the model. Kestrel tried again; restart Ollama if "
        "it keeps happening."
    )


LOAD_CRASH_MARKS = (
    "llama-server process has terminated", "process has terminated", "0xc0000005")


def is_load_crash(status: int, body: str) -> bool:
    """A 500 whose body says Ollama's model server terminated while loading."""
    low = (body or "").lower()
    return status == 500 and any(m in low for m in LOAD_CRASH_MARKS)


def same_model(a: str | None, b: str | None) -> bool:
    """Ollama names a model with or without ":latest"; compare them as the same."""
    def norm(x: str | None) -> str:
        x = (x or "").strip()
        return x[:-7] if x.endswith(":latest") else x

    return bool(a) and bool(b) and norm(a) == norm(b)


# Requests in flight per local model, so an unload (the crash recovery, the worker's tier switch)
# never frees a model another request is using (#112). Keyed without ":latest".
_IN_FLIGHT: dict[str, int] = {}


def _flight_key(model: str) -> str:
    return model[:-7] if model.endswith(":latest") else model


# The models THIS process dispatched to an Ollama on this computer, per Ollama address (D-VRAM-3,
# reviews r2 and r3 of item 136, and the second-family review). The release after a run and on
# quit unloads only names recorded for the address it asks: a resident model this process never
# sent there may be another Kestrel window's or tool's, and an online request records nothing (it
# loads nothing locally). Only an address kestrel.netloc places on this computer is ever recorded:
# a LAN or online Ollama is another person's or another machine's memory, never Kestrel's to
# free. Model names are keyed without ":latest"; one entry per model and address this process
# called.
_USED: dict[str | tuple, set[str]] = {}
_THE_LOOPBACKS = (ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1"))
_DEFAULT_PORT = {"http": 80, "https": 443}


def _one_loopback_server(host: str) -> bool:
    """Whether `host` names the loopback Ollama every local spelling reaches: `localhost` (with
    or without a trailing dot), 127.0.0.1 or ::1 in any written form, an IPv4-mapped one included.
    Read from the one classifier (kestrel.netloc). Another 127.x address is on this computer but
    is another address a server may not listen on, so it stays its own key (a missed unload,
    never another server's model)."""
    if netloc.classify_host(host) != netloc.THIS_COMPUTER:
        return False
    host = host.lower()
    if host in ("localhost", "localhost."):
        return True
    ip = ipaddress.ip_address(host)  # a strict literal: classify_host has just accepted it
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip in _THE_LOOPBACKS


def ollama_key(url: str) -> str | tuple[str, str, int | None, str]:
    """One key for both addresses of one Ollama: the /v1 base and the native one."""
    key = url.strip().rstrip("/").lower()
    key = key[:-3] if key.endswith("/v1") else key.rstrip("/")
    try:
        parts = urlsplit(key)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:  # not a parseable address: keep the text as it is
        return key
    if not _one_loopback_server(host):
        return key
    # Every loopback spelling is one server (the same rule as engine_cycle.same_engine), and an
    # explicit default port is the implicit one. A tuple, not text: no hostname (a LAN name
    # literally "loopback" included) can equal it.
    port = port if port is not None else _DEFAULT_PORT.get(parts.scheme)
    return ("loopback", parts.scheme, port, parts.path)


def on_this_computer(url: str) -> bool:
    """Whether `url` is an Ollama on this computer (kestrel.netloc), the only kind whose memory
    Kestrel ever records or frees (D-VRAM-3). An empty address is not one: nothing is sent."""
    return bool(url.strip()) and netloc.classify_url(url) == netloc.THIS_COMPUTER


def recovery_allowed(native_url: str, server_url: str | None = None) -> bool:
    """Whether the native recovery requests (/api/ps, keep_alive 0: after a load crash, on a
    tier switch, in the doctor's probes) may go to `native_url`: only to an Ollama on this
    computer. One on the internet (D-VRAM-3 round 4) or elsewhere on the network (the owner's
    decision, D-VRAM-11) is never asked, whatever the consent state: its memory is not Kestrel's
    to free. `server_url`, when given, is the server the step ran on: a crash on another
    computer never unloads this computer's models. Logged, never the address."""
    if (egress.local_address(native_url)  # the door's own rule, asked here to log the skip
            and on_this_computer(native_url)
            and (server_url is None or on_this_computer(server_url))):
        return True
    import structlog

    structlog.get_logger().info("ollama_recovery_skipped_not_this_computer")
    return False


def note_used(model: str, url: str) -> None:
    """Record that this process dispatched `model` to the Ollama at `url` (the one owning
    function). Called only at a local dispatch; an address not on this computer (a LAN or online
    Ollama) is never recorded. No I/O; a value that is not text is ignored, so it never raises
    into a send."""
    if isinstance(model, str) and isinstance(url, str) and model and on_this_computer(url):
        _USED.setdefault(ollama_key(url), set()).add(_flight_key(model))


def used_models(url: str) -> frozenset[str]:
    """The models this process dispatched to the Ollama at `url`."""
    return frozenset(_USED.get(ollama_key(url), ()))


def enter_flight(model: str) -> None:
    _IN_FLIGHT[_flight_key(model)] = _IN_FLIGHT.get(_flight_key(model), 0) + 1


def leave_flight(model: str) -> None:
    k = _flight_key(model)
    n = _IN_FLIGHT.get(k, 0) - 1
    if n > 0:
        _IN_FLIGHT[k] = n
    else:
        _IN_FLIGHT.pop(k, None)


def in_flight(model: str) -> int:
    return _IN_FLIGHT.get(_flight_key(model), 0)


def loaded_model_names(ps_json: Any) -> list[str]:
    """The model names in an /api/ps answer (shared by the async client and the sync doctor)."""
    models = ps_json.get("models", []) if isinstance(ps_json, dict) else []
    return [str(m.get("model") or m.get("name")) for m in models
            if isinstance(m, dict) and (m.get("model") or m.get("name"))]


def unload_body(name: str) -> dict:
    """The /api/generate body that unloads a model: memory only, nothing is deleted or pulled."""
    return {"model": name, "keep_alive": 0}


async def unload_model(
    client: httpx.AsyncClient, native_url: str, name: str, timeout: float = 30.0
) -> bool:
    """Unload one model. False (and a log line) when Ollama did not take the request, or when
    another request is using the model right now (it is never unloaded under a running call)."""
    import structlog

    if not recovery_allowed(native_url):
        return False
    if in_flight(name):
        structlog.get_logger().info("ollama_unload_skipped_in_use", model=name)
        return False
    try:
        r = await egress.send(
            client, f"{native_url.rstrip('/')}/api/generate", purpose="local",
            json=unload_body(name), request_timeout=timeout,
        )
        r.raise_for_status()  # only a 2xx answer is an unload Ollama took (D-VRAM-3 round 9)
        return True
    except httpx.HTTPError as exc:
        structlog.get_logger().warning(
            "ollama_unload_failed", model=name, error=type(exc).__name__
        )
        return False


async def unload_loaded_models(
    client: httpx.AsyncClient, native_url: str, timeout: float, *, keep: str | None = None
) -> int:
    """Ask Ollama which models are loaded (/api/ps) and unload each except `keep`. Returns how
    many unload requests were sent. A failure to list or unload one is logged and skipped."""
    import structlog

    if not recovery_allowed(native_url):
        return 0
    try:
        r = await egress.send(client, f"{native_url.rstrip('/')}/api/ps", purpose="local",
                              method="GET", request_timeout=timeout)
        r.raise_for_status()
        names = loaded_model_names(r.json())
    except (httpx.HTTPError, ValueError) as exc:
        structlog.get_logger().warning("ollama_unload_list_failed", error=type(exc).__name__)
        return 0
    # Together, so a slow Ollama costs one wait and not one for each (D-LLM-39405).
    return sum(await asyncio.gather(*(
        unload_model(client, native_url, name, timeout)
        for name in names if not same_model(name, keep))))


_HTTP_HINTS = {
    401: "API key rejected; add a working key in Settings > This computer",
    402: "insufficient credits or balance; top up at the provider",
    403: "quota exceeded or permission denied by the provider",
    404: "no endpoint serves this model with the parameters sent (structured output required)",
    429: "rate limited by the provider; retry later",
}


def raise_for_provider_status(r: httpx.Response) -> None:
    """raise_for_status with the provider's error body folded into the exception message. Never
    includes request headers, so the key cannot reach a log through this path."""
    if r.is_success:
        return
    message = ""
    codes: list[str] = []
    try:
        body = r.json()
        err = body.get("error")
        for src in (err, body):
            if isinstance(src, dict):
                codes += [str(src[k]) for k in ("code", "type") if isinstance(src.get(k), str)]
        if isinstance(err, dict):
            message = str(err.get("message") or "")
            meta = err.get("metadata")
            if isinstance(meta, dict) and meta.get("provider_name"):
                message = f"{message} (provider: {meta['provider_name']})"
        elif isinstance(err, str):
            message = err
            codes.append(err)
    except (ValueError, AttributeError):
        message = ""
    hint = _HTTP_HINTS.get(r.status_code, "")
    text = "; ".join(x for x in (message[:300], hint) if x) or r.reason_phrase
    raise ProviderError(r.status_code, text, str(r.request.url), tuple(codes))


# ==================================================================== async pipeline client
@dataclass
class ChatResult:
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    model: str = ""
    request_body: dict = field(default_factory=dict)
    # USD cost as reported by the provider (OpenRouter with usage.include), else None. A hosted call
    # whose cost is unknown says so; it is never rendered as zero.
    cost_usd: float | None = None
    # The provider's own `message.content` as JSON when it was not text (then `content` is ""):
    # the raw reply a quarantine row keeps. Empty for a text reply.
    raw_content: str = ""


class ExternalBackendError(RuntimeError):
    """Raised when code tries to reach an `external: true` backend without explicit opt-in: either
    a confirmed Tier 3 escalation (an EscalationApproval) or Hosted mode turned on AND acknowledged
    by the operator (settings.llm.hosted_mode, SPEC.md 6.4)."""


class OnlineSendHeld(ExternalBackendError):
    """The stored state refused a request immediately before it was made (the check before every
    request, D-PRIV-798 round 2). `refusal` is the fixed sentence a guarded call reports when the
    reason is that online is off for now (switched off, the tick missing or stale, #282), chosen
    by the rule with the reason; None for any other reason, which keeps its classified failure.
    Not named "...Refused": errors.model_failure reads a class name with "Refused" in it as a
    failed connection, which would change those classified failures."""

    def __init__(self, message: str, refusal: str | None = None,
                 repair_refusal: str | None = None) -> None:
        super().__init__(message)
        self.refusal = refusal
        # The words when this request was a repair, after the call's first request went out.
        self.repair_refusal = repair_refusal


class ChatGPTPlanLimit(OutOfCredit):
    """The app-specific plan limit follows the worker's existing non-retrying hold path."""

    code = "ONL-011"


class ClaudePlanLimit(OutOfCredit):
    """Claude Code reported a usage limit for the assigned subscription."""

    code = "ONL-012"


# (backend, model, tier) triples already announced, so the hosted-mode notice is logged once per
# process per routing, never once per call. Never carries the key.
_HOSTED_ANNOUNCED: set[tuple[str, str, str]] = set()


def _announce_hosted(backend: str, model: str, tier: str) -> None:
    key = (backend, model, tier)
    if key in _HOSTED_ANNOUNCED:
        return
    _HOSTED_ANNOUNCED.add(key)
    import structlog

    structlog.get_logger().info("hosted_mode_active", backend=backend, model=model, tier=tier)


def _resolve_api_key(backend: BackendConfig) -> str:
    if backend.api_key:
        return backend.api_key
    if backend.api_key_env:
        from kestrel.config import get_secret

        return get_secret(backend.api_key_env) or ""
    return "x"


def tier_credit_hold(settings: Settings, tier: str, *, read_only: bool = False) -> str | None:
    """The provider name when the backend `tier` routes to is on hold as out of credit for its
    current key (D-LLM-8), else None. Use read_only for status derived from a settings snapshot.
    A lookup never sends anything."""
    try:
        backend, tcfg = LLMClient(settings)._backend_and_tier(tier)
    except (KeyError, ValueError):
        return None
    if backend.provider == "chatgpt":
        account_id = backend.plan_account()
        if (account_id is not None and tcfg.backend == chatgpt_plan.backend_name(account_id)
                and chatgpt_plan.connected(account_id)
                and chatgpt_plan.plan_hold(account_id, read_only=read_only)):
            return "chatgpt"
        return None
    if backend.provider == claude_plan.PROVIDER:
        account_id = backend.claude_account()
        if (account_id is not None and tcfg.backend == claude_plan.backend_name(account_id)
                and claude_plan.connected(account_id)
                and claude_plan.plan_hold(account_id, read_only=read_only)):
            return claude_plan.PROVIDER
        return None
    return credit.held_provider(tcfg.backend, _resolve_api_key(backend), read_only=read_only)


class LLMClient:
    def __init__(
        self, settings: Settings, http: httpx.AsyncClient | None = None,
        http_local: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._http = http
        # For a backend that is not external (this computer, the local network): a client that
        # never reads a system proxy, so a proxy setting cannot carry local traffic (D-LLM-15).
        self._http_local = http_local

    def _shared(self, backend: BackendConfig) -> httpx.AsyncClient | None:
        """The pooled client for a call to BACKEND, or None for a client of this call's own. A
        backend that is not external never uses `http`, which may read a system proxy: it uses
        `http_local` when one was given, else a fresh trust_env=False client (D-LLM-15), so a
        page or CLI path that passes only `http` cannot send this-computer or local-network
        traffic through a proxy either."""
        if not backend.external:
            return self._http_local
        return self._http

    def _new_client(self, backend: BackendConfig) -> httpx.AsyncClient:
        direct = backend.provider in ("chatgpt", opencode_go.PROVIDER)
        return httpx.AsyncClient(trust_env=backend.external and not direct)

    def _backend_and_tier(self, tier: str) -> tuple[BackendConfig, Any]:
        tcfg = self.settings.llm.tiers[tier]
        return self.settings.llm.backends[tcfg.backend], tcfg

    def _hosted_tier(self, tier: str, backend: BackendConfig) -> bool:
        """Whether this call runs a tier through its Hosted mode assignment (not a Tier 3
        escalation to the frontier tier, which keeps its own budget)."""
        return (
            backend.external
            and self.settings.llm.mode == "hosted"
            and tier in self.settings.llm.hosted_tiers
        )

    def _external_floor(self, tier: str, backend: BackendConfig) -> int | None:
        """The hosted output floor (config.HOSTED_MAX_TOKENS) for a tier whose backend is
        external, whatever the run mode (D-LLM-7). The prompt's own max_tokens is sized for the
        local models, and a paid reasoning model spends tokens thinking before it writes; a tier
        pointed at an external backend while the mode is local (a settings.yml edit, a legacy
        row) needs the same room. None for a local backend and for tiers with no hosted floor
        (the frontier tier keeps its own budget)."""
        from kestrel.config import HOSTED_MAX_TOKENS

        return HOSTED_MAX_TOKENS.get(tier) if backend.external else None

    def _reasoning_off(
        self, tier: str, backend: BackendConfig, reasoning_hint: str | None
    ) -> bool:
        """Whether this request asked the provider for no reasoning: the operator's effort
        setting, or a `none` hint the provider takes (the guard's re-ask, or the prompt's own)."""
        if backend.hosted.reasoning_effort is not None:
            return backend.hosted.reasoning_effort == "none"
        return reasoning_hint == "none" and self.reasoning_hint_applies(tier)

    def _reasoning_off_verified(
        self, tier: str, backend: BackendConfig, reasoning_hint: str | None
    ) -> bool:
        """Whether the request actually carries a reasoning-off shape the provider is verified to
        honor. On OpenRouter a `none` hint is sent as `effort: "none"` only for a model whose
        record says reasoning is optional; otherwise it falls back to `enabled: false`, the
        model may keep thinking, and a repair budget sized for the bare answer would be eaten.
        The operator's own effort setting is sent as written, so it counts as asked."""
        if not self._reasoning_off(tier, backend, reasoning_hint):
            return False
        if backend.hosted.reasoning_effort is not None or not is_openrouter(backend):
            return True
        _, tcfg = self._backend_and_tier(tier)
        return openrouter_effort_none_verified(self.settings.llm.hosted_model_caps.get(tcfg.model))

    def reasoning_hint_applies(self, tier: str) -> bool:
        """Whether a prompt's reasoning hint changes the request for `tier`: a hosted provider
        that takes the field, and no operator-set effort (which always wins). The guard re-asks
        with reasoning off only when that re-ask would differ from the call that just failed."""
        backend, _ = self._backend_and_tier(tier)
        return (is_openrouter(backend) or backend.provider == "openai") and (
            backend.hosted.reasoning_effort is None
        )

    def default_reasoning_hint(self, tier: str, prompt: str | None = None) -> str | None:
        """The reasoning hint a first attempt on `tier` gets when neither the prompt nor the
        operator set one (D-LLM-5). Tier 1 triage is a short classification, so on Hosted mode,
        with `hosted.tier1_reasoning_off` on (the default), an OpenRouter model whose record says
        it takes reasoning and that reasoning is optional is asked for none: the request then
        carries `reasoning: {effort: "none"}` (the SDK-verified shape, REFERENCES.md). A model
        whose record is missing or marks reasoning mandatory gets nothing, so the switch can
        never turn every triage call into a 400.

        Tier 2 on an online model gets the same default (#92): the live tuning run showed the
        full review twice as fast with reasoning off (median 23 s against 44 s a role) with the
        same verdicts, so unless the person set an effort (which always wins) the first attempt
        asks for none, on the same verified OpenRouter shape and the same safety checks. Other
        providers are sent nothing: their reasoning-off parameter is not verified here, and a
        parameter a backend ignores silently only hides the cost.

        `prompt` is the call's schema name (guard passes it). The Tier 2 default covers only the
        full review (`evaluate*`), the one prompt the run measured (D-LLM-62): story builds, mock
        interview critiques and the analytics summary on the same tier keep the model's own
        reasoning until they are measured too."""
        if tier not in ("tier1", "tier2"):
            return None
        if tier == "tier2" and prompt is not None and not prompt.startswith("evaluate"):
            return None
        backend, tcfg = self._backend_and_tier(tier)
        h = backend.hosted
        if tier == "tier1":
            wanted = self._hosted_tier(tier, backend) and h.tier1_reasoning_off
        else:
            wanted = backend.external
        if not is_openrouter(backend) or not wanted or h.reasoning_effort is not None:
            return None
        # Only the verified shape: a record listing `include_reasoning` alone would make the
        # body builder fall back to `enabled: false`, which is not verified to stop thinking.
        if not openrouter_effort_none_verified(self.settings.llm.hosted_model_caps.get(tcfg.model)):
            return None
        return "none"

    def json_mode_for(self, tier: str) -> JsonMode:
        """How a structured request on `tier` asks for JSON: "schema" (a grammar or a forced
        tool), "json_object" (JSON mode) or "prompt" (the instruction alone). The guard accepts
        JSON located inside prose only in "prompt" mode (and on its repair attempt)."""
        backend, tcfg = self._backend_and_tier(tier)
        if backend.protocol in ("responses", "messages"):
            return "schema"
        caps = (
            self.settings.llm.hosted_model_caps.get(tcfg.model)
            if is_openrouter(backend)
            else None
        )
        return request_json_mode(backend, caps)

    async def _complete_claude(
        self, tier: str, backend: BackendConfig, tcfg: Any, messages: list[dict],
        schema: dict | None, timeout_s: float | None, approval: EscalationApproval | None,
        *, repair: bool,
    ) -> ChatResult:
        from kestrel.llm import claude_cli

        if timeout_s is None:
            timeout_s = float(tcfg.timeout_s) if tcfg.timeout_s is not None else 180.0
        timeout_s = chatgpt_plan.bounded_timeout(timeout_s, 180.0)
        model = tcfg.model
        earlier_output = any(isinstance(message, dict) and message.get("role") == "assistant"
                             for message in messages)
        can_retry = approval is None and not repair and not earlier_output
        start = time.perf_counter()
        enter_flight(model)
        try:
            content, prompt_tokens, completion_tokens = await egress.send_claude(
                purpose="inference", settings=self.settings, backend=backend, tier=tier,
                covered=messages, schema=schema, timeout_s=timeout_s, approval=approval,
            )
        except claude_cli.ClaudeFailed as exc:
            if isinstance(exc, claude_cli.ClaudeTemporaryError) and can_retry:
                # The CLI received a complete provider rejection. Ordinary work can use queue
                # backoff, but do not replay an earlier generation or a confirmed deeper read.
                raise ProviderError(exc.status, str(exc), "https://api.anthropic.com") from None
            raise ModelDeclined(
                "Claude Code did not return a completed response.", "", external=True,
                latency_ms=int((time.perf_counter() - start) * 1000),
            ) from None
        finally:
            leave_flight(model)
        return ChatResult(
            content=content, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            latency_ms=int((time.perf_counter() - start) * 1000), model=model,
            request_body={"model": model, "messages": [dict(m) for m in messages]},
        )

    async def complete(
        self,
        *,
        tier: str,
        messages: list[dict],
        schema: dict | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        schema_name: str = "response",
        timeout: float | None = None,
        reasoning_hint: str | None = None,
        repair: bool = False,
        max_tokens_cap: int | None = None,
        approval: EscalationApproval | None = None,
    ) -> ChatResult:
        """One structured completion. temperature/max_tokens passed here (from the prompt) WIN;
        the tier config is the fallback. `repair` marks the guard's repair attempt (it may carry
        a loop penalty, D-LLM-5); `max_tokens_cap` lowers the budget below the hosted floor for
        that repair, applied only when reasoning is off for the request (or the backend is
        local), so a cap sized for the answer is never eaten by thinking. A backend marked
        `external: true` is refused unless the caller passes `approval`, the EscalationApproval
        of a confirmed Tier 3 escalation, OR the operator has turned on and acknowledged Hosted
        mode (SPEC.md 6.4), so the worker, MCP, or any other path can never transmit operator
        data off the machine by accident (hard rule 1).
        """
        backend, tcfg = self._backend_and_tier(tier)
        claude = (backend.provider == claude_plan.PROVIDER
                  or tcfg.backend.startswith(claude_plan.BACKEND_PREFIX))
        plan = backend.provider == "chatgpt" or tcfg.backend.startswith(chatgpt_plan.BACKEND_PREFIX)
        go = backend.provider == opencode_go.PROVIDER
        if (
            go or tcfg.backend == opencode_go.PROVIDER or backend.api_key_env == opencode_go.KEY_ENV
        ) and not backend.valid_go_backend():
            raise OnlineSendHeld(opencode_go.HELD, opencode_go.HELD)
        account_id = backend.plan_account() if plan else None
        what = f"backend '{tcfg.backend}' for tier '{tier}'"
        if plan:
            what = "ChatGPT plan"
        if claude:
            what = "Claude plan"
        if plan:
            from kestrel.llm import providers
            from kestrel.llm.seal import seal_of

            if (
                account_id is None or tcfg.backend != chatgpt_plan.backend_name(account_id)
                or not chatgpt_plan.valid_model(tcfg.model)
                or seal_of(messages) is None
                or not providers.plan_step_assigned(
                    self.settings, tier, confirmed=approval is not None,
                )
            ):
                raise OnlineSendHeld(chatgpt_plan.ROUTE_HELD, chatgpt_plan.ROUTE_HELD)
        if backend.engine != "http" and not claude:
            raise ValueError(
                f"backend '{tcfg.backend}' for tier '{tier}' is the in-process embedding engine; "
                "it serves llm.tiers.embed only and cannot complete a prompt"
            )
        from kestrel.llm.consent import escalation_confirmed

        confirmed = escalation_confirmed(approval)
        if backend.external and not confirmed:
            # A refusal for online being off is typed as the check before the request types it, so
            # the guard never reads its words as a failed connection (D-UI-20311).
            from kestrel.llm.consent import (
                REPAIR_OFF_REFUSAL,
                SWITCHED_OFF_REFUSAL,
                online_send_held,
                switched_on,
                tick_current,
                tick_stale,
            )

            if switched_on(self.settings) and tick_stale(self.settings):
                from kestrel.config import HOSTED_DISCLOSURE_CHANGED

                raise OnlineSendHeld(
                    f"{what} is external and "
                    f"{HOSTED_DISCLOSURE_CHANGED}; nothing was sent",
                    SWITCHED_OFF_REFUSAL, REPAIR_OFF_REFUSAL,
                )
            why_not = online_send_held(self.settings)
            if (plan or claude) and why_not is not None:
                raise OnlineSendHeld(why_not, SWITCHED_OFF_REFUSAL, REPAIR_OFF_REFUSAL)
            if why_not is not None and switched_on(self.settings) and tick_current(self.settings):
                # On this computer is chosen (D-PRIV-798): the switch is on and the tick is
                # current, and still nothing goes, including work confirmed before the choice.
                raise ExternalBackendError(
                    f"{what} is external and online models "
                    "are not in use (On this computer is chosen under Settings > This "
                    "computer); nothing was sent"
                )
            if why_not is not None:
                raise OnlineSendHeld(
                    f"{what} is external; it may be reached "
                    "only through operator-confirmed Tier 3 escalation or after online models are "
                    "turned on with what they send confirmed, never automatically",
                    SWITCHED_OFF_REFUSAL, REPAIR_OFF_REFUSAL,
                )
        if claude:
            return await self._complete_claude(tier, backend, tcfg, messages, schema, timeout,
                                               approval, repair=repair)
        if backend.external:
            # A service of the person's own (issue 321): its saved address must be this one,
            # and accepted unless this send was confirmed item by item. Read now, not from
            # this client's settings.
            from kestrel.llm.consent import own_service_refusal

            refused = own_service_refusal(backend, what, confirmed=confirmed)
            if refused is not None:
                if plan:
                    raise OnlineSendHeld(chatgpt_plan.SIGN_IN, chatgpt_plan.SIGN_IN)
                raise ExternalBackendError(refused)
        if backend.external and not confirmed and not plan:
            _announce_hosted(tcfg.backend, tcfg.model, tier)
        temp = temperature if temperature is not None else tcfg.temperature
        max_out = max_tokens if max_tokens is not None else tcfg.max_tokens
        hosted_tier = self._hosted_tier(tier, backend)
        floor = self._external_floor(tier, backend)
        if hosted_tier and tcfg.max_tokens is not None and max_out is not None:
            # Under Hosted mode the tier's budget (HOSTED_MAX_TOKENS unless the operator set
            # one) is a floor under the prompt's, which is sized for the local models (D-LLM-1).
            max_out = max(max_out, tcfg.max_tokens)
        elif floor is not None and max_out is not None:
            # An external backend outside Hosted mode (D-LLM-7): the same floor.
            max_out = max(max_out, floor, tcfg.max_tokens or 0)
            hosted_tier = True
        if (
            max_tokens_cap is not None
            and max_out is not None
            and (
                not backend.external
                or self._reasoning_off_verified(tier, backend, reasoning_hint)
            )
        ):
            # A repair after a looping reply (D-LLM-5): a second loop fails fast at a budget
            # sized to the schema instead of burning the whole hosted cap. On a hosted tier the
            # cap is never below the prompt's own budget (D-LLM-6): P2's legitimate reply runs
            # 2,500 to 3,000 tokens, so its 2,500 repair cap cut good replies off mid-object.
            cap = max_tokens_cap
            if hosted_tier and max_tokens is not None:
                cap = max(cap, max_tokens)
            max_out = min(max_out, cap)
        # The request timeout is per tier (a 6000-token Tier 2 JD behind Ollama's queue can take
        # longer than a Tier 1 verdict), with the explicit argument winning and 180s as the floor
        # default. A timeout is a retryable request error, never a quarantine.
        if timeout is None:
            timeout = float(tcfg.timeout_s) if tcfg.timeout_s is not None else 180.0
        if is_openrouter(backend) and backend.protocol != "chat_completions":
            # Only the chat completions body has a place for OpenRouter's privacy options
            # (D-PRIV-39101): a settings file or a restored backup that names another form for
            # that address would send the text without them, so nothing goes.
            raise ExternalBackendError(
                f"backend '{tcfg.backend}' for tier '{tier}' is OpenRouter, which is sent to "
                "only as chat completions so that its privacy options go with every request; "
                "nothing was sent"
            )
        if account_id is not None:
            # The plan's allowed Responses fields differ from API-key Responses requests.
            # Rebuild input turns from the sealed role and content only.
            if any(
                not isinstance(msg, dict) or msg.get("role") not in ("system", "user", "assistant")
                or not isinstance(msg.get("content"), str) for msg in messages
            ):
                raise OnlineSendHeld(chatgpt_plan.ROUTE_HELD, chatgpt_plan.ROUTE_HELD)
            if schema is not None and (
                not isinstance(schema_name, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", schema_name)
            ):
                raise OnlineSendHeld(chatgpt_plan.ROUTE_HELD, chatgpt_plan.ROUTE_HELD)
            body = build_responses_body(
                model=tcfg.model, messages=[{"role": m["role"], "content": m["content"]}
                                            for m in messages],
                temperature=None, max_tokens=None, schema=schema, schema_name=schema_name,
            )
            body["stream"] = True
            url = f"{backend.base_url}/responses"
        elif backend.protocol == "responses":
            body = build_responses_body(
                model=tcfg.model,
                messages=messages,
                temperature=temp,
                max_tokens=max_out,
                schema=schema,
                schema_name=schema_name,
            )
            url = f"{backend.base_url.rstrip('/')}/responses"
        elif backend.protocol == "messages":
            body = build_messages_body(
                model=tcfg.model,
                messages=messages,
                temperature=temp,
                max_tokens=max_out,
                schema=schema,
                schema_name=schema_name,
                backend=backend,
            )
            url = f"{backend.base_url.rstrip('/')}/messages"
        else:
            body = build_request_body(
                model=tcfg.model,
                messages=messages,
                backend=backend,
                temperature=temp,
                max_tokens=max_out,
                schema=schema,
                schema_name=schema_name,
                reasoning_hint=reasoning_hint,
                caps=self.settings.llm.hosted_model_caps.get(tcfg.model)
                if is_openrouter(backend)
                else None,
                repair=repair,
            )
            url = f"{backend.base_url.rstrip('/')}/chat/completions"
        if account_id is not None:
            from kestrel.llm.chatgpt_auth import PlanError

            if chatgpt_plan.plan_hold(account_id):
                raise ChatGPTPlanLimit("chatgpt", sent=False)
            try:
                headers = await chatgpt_plan.request_headers(account_id, accept="text/event-stream")
            except PlanError:
                raise OnlineSendHeld(chatgpt_plan.SIGN_IN, chatgpt_plan.SIGN_IN) from None
            key = account_id  # non-secret hold identity, stable across access-token refreshes
            timeout = chatgpt_plan.bounded_timeout(timeout, chatgpt_plan.INFERENCE_TIMEOUT)
        else:
            key = _resolve_api_key(backend)
            headers = {"Authorization": f"Bearer {key}", **backend.extra_headers}
        if backend.protocol == "messages":
            # The Messages protocol authenticates with x-api-key and needs a version header; the
            # bearer header is kept because openmodel.ai accepts either. The Claude API itself
            # reads a bearer as an OAuth token, so only x-api-key goes to it.
            headers["x-api-key"] = key
            headers.setdefault("anthropic-version", ANTHROPIC_VERSION)
            if backend.provider == "anthropic":
                headers.pop("Authorization", None)
        held = credit.held_provider(tcfg.backend, key)
        if held is not None:
            # This backend already answered "out of credit" for this key: send nothing more to
            # it, and choose no other provider in its place (D-LLM-8).
            error = ChatGPTPlanLimit if plan else OutOfCredit
            raise error(backend.provider, sent=False)
        t0 = time.perf_counter()
        shared = None if plan else self._shared(backend)
        client = shared or self._new_client(backend)
        if not backend.external and backend.engine == "http":
            note_used(tcfg.model, backend.base_url)  # local dispatch only (D-VRAM-3)
        enter_flight(tcfg.model)

        def _credit_check(exc: ProviderError) -> None:
            if credit.is_out_of_credit(backend.provider, exc.status, exc.codes, exc.message):
                if credit.mark_out_of_credit(tcfg.backend, backend.provider, key):
                    import structlog

                    structlog.get_logger().warning(
                        "llm_out_of_credit", backend=tcfg.backend, provider=backend.provider
                    )
                raise OutOfCredit(backend.provider) from exc

        # The stored state is asked again by egress.send, immediately before the request: the
        # check at the top read this client's settings, which a repair or a retry on the same
        # client still carries after the person chose On this computer (D-PRIV-798 round 2).
        # Inside the try, so a held send releases its flight and closes its client (D-ARCH-13).
        online = backend.external and not confirmed
        # The seal (#230 step 7): a request to an external backend hands the door the messages
        # its body was built from; the seal they carry must cover them. The load-crash retry
        # below is local only, so it has nothing to hand over.
        covered = messages if backend.external else None
        try:
            if go:
                # A stored pick can outlive its privacy policy. Bind this metadata-only
                # read to the key and exact model of this request. The doorway checks the
                # seal and live consent again after the read, just before sending text.
                from kestrel.llm import consent, providers, seal

                await seal.check_at_the_door(messages, approval=approval)
                access = await consent.inference_now(self.settings, require_provider_read=True)
                if not access.allowed:
                    raise OnlineSendHeld(access.sentence or opencode_go.HELD,
                                         consent.SWITCHED_OFF_REFUSAL, consent.REPAIR_OFF_REFUSAL)
                proof = seal.seal_of(messages)
                if (proof is None or _resolve_api_key(backend) != key
                        or not consent.plan_route_current(
                            self.settings, tier, tcfg.backend, body["model"],
                        )):
                    raise OnlineSendHeld(opencode_go.HELD, opencode_go.HELD)
                try:
                    session = opencode_go.new_session(proof.conversation_id)
                    headers = opencode_go.headers(key, session)
                    eligible = await providers.list_models(
                        backend.model_copy(update={"api_key": key}), http=client,
                        purpose="provider_read",
                    )
                except (httpx.HTTPError, RuntimeError, ValueError, AttributeError, TypeError):
                    raise OnlineSendHeld(opencode_go.HELD, opencode_go.HELD) from None
                if not any(m.id == body.get("model") for m in eligible):
                    raise OnlineSendHeld(opencode_go.HELD, opencode_go.HELD)
            async with asyncio.timeout(timeout) if plan else nullcontext():
                r = await egress.send(client, url, purpose="inference", json=body, headers=headers,
                                      request_timeout=timeout, settings=self.settings,
                                      online=online, what=what, covered=covered,
                                      approval=approval, plan_tier=tier if plan or go else None,
                                      backend=backend if backend.external else None)
            if account_id is not None:
                content, prompt_tokens, completion_tokens = chatgpt_plan.completed(r)
                return ChatResult(
                    content=content, prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    latency_ms=int((time.perf_counter() - t0) * 1000), model=tcfg.model,
                    request_body=body,
                )
            if not backend.external and is_load_crash(r.status_code, r.text or ""):
                # Ollama's model server died loading this model, usually with another model
                # still loaded (#112). Free the memory, when it is this computer's (D-VRAM-11),
                # and try once more. Logged: model and status only, never the prompt.
                import structlog

                slog = structlog.get_logger()
                slog.warning("ollama_load_crash", model=tcfg.model, status=r.status_code)
                native = self.settings.llm.ollama_native_url
                unloaded = 0
                if recovery_allowed(native, backend.base_url):
                    unloaded = await unload_loaded_models(
                        client, native, timeout, keep=tcfg.model)
                r = await egress.send(client, url, purpose="inference", json=body,
                                      headers=headers, request_timeout=timeout,
                                      settings=self.settings, online=online, what=what)
                if is_load_crash(r.status_code, r.text or ""):
                    slog.warning(
                        "ollama_load_crash_retry_failed", model=tcfg.model, status=r.status_code,
                        unloaded=unloaded,
                    )
                    raise ModelLoadCrashed(
                        r.status_code, ModelLoadCrashed.PLAIN_MESSAGE, url
                    )
                slog.info("ollama_load_crash_recovered", model=tcfg.model, unloaded=unloaded)
            try:
                raise_for_provider_status(r)
            except ProviderError as exc:
                _credit_check(exc)
                if exc.status == 400 and schema is not None:
                    # The provider refused the structured request itself (a schema keyword it
                    # does not take, a context overflow). The same request would be refused
                    # again, so this is a failed attempt that quarantines with the provider's
                    # text (hard rule 3), not a request error the worker retries forever.
                    raise ModelDeclined(
                        f"the provider rejected the structured request (HTTP 400): "
                        f"{exc.message}",
                        (r.text or "")[:4000],
                        latency_ms=int((time.perf_counter() - t0) * 1000),
                    ) from exc
                raise
            data = r.json()
        except chatgpt_plan.PlanLimitError:
            credit.mark_out_of_credit(tcfg.backend, backend.provider, key)
            raise ChatGPTPlanLimit("chatgpt") from None
        except chatgpt_plan.PlanAuthenticationError:
            if account_id is not None:
                await chatgpt_plan.forget_rejected_access(account_id, headers["Authorization"])
            raise
        except chatgpt_plan.PlanTemporaryError as exc:
            # The provider answered with an admission/availability failure. The queue applies
            # the usual backoff, while the deeper-read reservation still records an egress.
            raise ProviderError(exc.status, chatgpt_plan.UNAVAILABLE, url) from None
        except chatgpt_plan.PlanResponseError as exc:
            raise ModelDeclined(str(exc), "", latency_ms=int((time.perf_counter() - t0) * 1000),
                                external=True) from None
        except (httpx.HTTPError, ConnectionRefusedError, TimeoutError) as exc:
            if plan:
                if _never_left(exc):
                    raise httpx.ConnectError(chatgpt_plan.UNAVAILABLE) from None
                # Once the request may have reached OpenAI, an interrupted response is terminal.
                raise ModelDeclined(chatgpt_plan.REPLY_ERROR, "", external=True,
                                    latency_ms=int((time.perf_counter() - t0) * 1000)) from None
            if not isinstance(exc, (httpx.TransportError, ConnectionRefusedError)):
                raise
            # Ollama could not be reached, or dropped the connection: the same failure, marked
            # EngineUnreachable, so the task waits instead of spending its try and the rest of
            # the cycle leases nothing on Ollama (llm.engine_cycle, D-WORKER-6 round 11).
            lost = engine_cycle.classify(self.settings, backend, exc)
            if lost is None:
                raise
            raise lost from exc
        finally:
            leave_flight(tcfg.model)
            if shared is None:
                await client.aclose()
        if isinstance(data, dict) and data.get("error"):
            # OpenRouter (and others) can answer 200 with only an error object for an upstream
            # failure; without this the guard sees KeyError('choices') and loses the message.
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            codes = tuple(
                str(err[k]) for k in ("code", "type") if isinstance(err, dict) and err.get(k)
            )
            inner = err.get("code") if isinstance(err, dict) else None
            status = inner if isinstance(inner, int) and inner >= 400 else r.status_code
            perr = ProviderError(status, str(msg or "provider error")[:300], url, codes)
            _credit_check(perr)
            raise perr
        usage = data.get("usage") or {}
        spent = {
            "prompt_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
            "completion_tokens": int(
                usage.get("completion_tokens") or usage.get("output_tokens") or 0
            ),
            "cost_usd": float(usage["cost"]) if isinstance(usage.get("cost"), int | float)
            else None,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
        }
        raw_content = ""
        if backend.protocol == "responses":
            content = responses_output_text(data)
            prompt_tokens = usage.get("input_tokens", 0)
            completion_tokens = usage.get("output_tokens", 0)
        elif backend.protocol == "messages":
            problem = messages_stop_problem(data)
            if problem:
                raise ModelDeclined(
                    problem, json.dumps(data)[:4000],
                    truncated=data.get("stop_reason") == "max_tokens",
                    sent_max_tokens=body.get("max_tokens"), external=backend.external, **spent,
                )
            content = messages_output_text(data)
            prompt_tokens = usage.get("input_tokens", 0)
            completion_tokens = usage.get("output_tokens", 0)
        else:
            message = data["choices"][0]["message"]
            problem = chat_stop_problem(
                data,
                body.get("max_tokens") or body.get("max_completion_tokens"),
                reasoning_off=self._reasoning_off(tier, backend, reasoning_hint),
                setting=(
                    f"llm.hosted_tiers.{tier}.max_tokens"
                    if self._hosted_tier(tier, backend)
                    else f"llm.tiers.{tier}.max_tokens" if hosted_tier else None
                ),
            )
            text = reply_text(message.get("content"))
            if problem and not _complete_json(text):
                # A JSON-mode model can finish the object and then pad to the cap with
                # whitespace: that reply is whole, so it goes on to validation, not quarantine.
                # A budget spent on reasoning is checked FIRST: a long legitimate reply (a P7
                # resume import) cut at the cap is not a loop, and re-asking with reasoning off
                # is the one remedy that can help it.
                if reasoning_exhausted(data):
                    raise ModelDeclined(problem, json.dumps(data)[:4000],
                                        reasoning_exhausted=True, **spent)
                from kestrel.llm.guard import degenerate_repeat, loop_limit_for

                loop = degenerate_repeat(text, loop_limit_for(schema_name))
                if loop:
                    # The cap was reached by a loop, not by a long answer: say so, and let the
                    # guard spend its one repair on it (D-LLM-2).
                    raise ModelDeclined(f"{loop}; {problem}", json.dumps(data)[:4000],
                                        degenerate=True, content=text, **spent)
                raise ModelDeclined(
                    problem, json.dumps(data)[:4000],
                    truncated=(choices_finish(data) == "length"),
                    sent_max_tokens=body.get("max_tokens") or body.get("max_completion_tokens"),
                    external=backend.external, **spent,
                )
            if message.get("refusal"):
                # OpenAI structured outputs: a safety refusal comes back in `refusal` with a null
                # `content`; without this it would quarantine as "invalid JSON" and lose the reason.
                raise ModelDeclined(
                    f"{PROVIDER_DECLINED_PREFIX}{str(message['refusal'])[:300]}",
                    json.dumps(data)[:4000],
                    **spent,
                )
            content = reply_text(message.get("content"))
            raw_content = reply_raw(message.get("content"))
            prompt_tokens = usage.get("prompt_tokens", 0)
            completion_tokens = usage.get("completion_tokens", 0)
        cost = usage.get("cost")
        return ChatResult(
            content=content,
            raw_content=raw_content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            model=tcfg.model,
            request_body=body,
            cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        )

    async def embed(
        self, texts: list[str], *, tier: str = "embed", timeout: float = 60.0
    ) -> list[list[float]]:
        """Return raw embedding vectors. Serialize with embeddings.to_bytes.

        Two engines, both on this machine: an HTTP backend's /v1/embeddings (Ollama), or the
        bundled in-process model (`engine: inprocess`, SPEC.md 8.1.1), run in a worker thread so
        the event loop never blocks on it. An external backend is refused unconditionally:
        embeddings have no hosted path (no provider endpoint is wired, no disclosure covers them),
        so neither Hosted mode nor a Tier 3 confirmation can send the operator's text this way."""
        backend, tcfg = self._backend_and_tier(tier)
        if backend.external or tcfg.backend.startswith((
            chatgpt_plan.BACKEND_PREFIX, claude_plan.BACKEND_PREFIX,
        )):
            raise ExternalBackendError(
                f"backend '{tcfg.backend}' for tier '{tier}' is external; embeddings have no "
                "online path. Point llm.tiers.embed.backend at `local` or `inprocess`."
            )
        if backend.engine == "inprocess":
            from kestrel.llm import inprocess_embed

            return await inprocess_embed.embed_async(texts, model=tcfg.model)
        headers = {"Authorization": f"Bearer {_resolve_api_key(backend)}"}
        url = f"{backend.base_url.rstrip('/')}/embeddings"
        body = {"model": tcfg.model, "input": texts}
        shared = self._shared(backend)
        client = shared or self._new_client(backend)
        try:
            # Never online: an external embed backend was refused above.
            r = await egress.send(client, url, purpose="inference", json=body, headers=headers,
                                  request_timeout=timeout, settings=self.settings, online=False,
                                  what=f"backend '{tcfg.backend}' for tier '{tier}'")
            r.raise_for_status()
            data = r.json()
        except (httpx.TransportError, ConnectionRefusedError) as exc:
            # Ollama could not be reached, or dropped the connection: the same failure, marked
            # EngineUnreachable, so the task waits instead of spending its try and the rest of
            # the cycle leases nothing on Ollama (llm.engine_cycle, D-WORKER-6 round 11).
            lost = engine_cycle.classify(self.settings, backend, exc)
            if lost is None:
                raise
            raise lost from exc
        finally:
            if shared is None:
                await client.aclose()
        return [item["embedding"] for item in data["data"]]

    @staticmethod
    def strip_think(text: str) -> str:
        return strip_think_text(text)
