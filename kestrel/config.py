"""Typed settings and the SPEC.md 4.6 precedence chain.

Precedence, highest first: setting-table row -> environment (KESTREL_*) -> YAML -> code default.
Re-read on every call so a change takes effect without a restart.

Bootstrap ordering (SPEC.md 4.6 / BUILD_PROMPT): paths and logging must resolve BEFORE the
database exists. paths.py depends on nothing here; log_level and any path-shaping key must come
only from environment and YAML, never from the database-override layer. The db_overrides argument
below is therefore the setting-table layer and must exclude bootstrap keys when Phase 1 wires it.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from kestrel import paths, ui_settings
from kestrel.errors import UserFacingError


# ------------------------------------------------------------------------------- LLM settings
class HostedOptions(BaseModel):
    """Provider-specific request options for a hosted (BYOK) backend. Every field is a privacy or
    cost control that rides in the request body; none is a secret. SPEC.md 6.4 / 8.7."""

    # OpenRouter `provider.require_parameters`: route only to endpoints that honor every parameter
    # we send (the JSON schema above all). Without it a request can land on an endpoint that
    # silently ignores response_format and returns prose, which then quarantines.
    require_parameters: bool = True
    # OpenRouter `provider.data_collection`: "deny" excludes providers that store or train on
    # prompts. The default is the private one; the operator relaxes it deliberately.
    data_collection: Literal["allow", "deny"] = "deny"
    # OpenRouter `provider.zdr`: restrict routing to Zero Data Retention endpoints.
    zdr: bool = False
    # OpenRouter `reasoning.effort` for models that expose it. None sends nothing (model default).
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = (
        None
    )
    # OpenRouter sampling penalties against generation loops (D-LLM-2): a free model repeated one
    # enum value in an array until max_tokens. `repetition_penalty` is multiplicative (1.0 = off,
    # above 1.0 penalizes tokens already produced); `frequency_penalty` is additive (-2.0..2.0,
    # 0 = off). Both are documented per-request chat parameters (REFERENCES.md). Sent on the
    # OpenRouter backend only, and only to a model whose supported_parameters list the field
    # (or, when that is unknown, only when require_parameters is off for the request), so a
    # penalty never narrows routing to "no endpoint". None sends nothing. Kept mild: a strong
    # penalty also penalizes the quotes and commas every JSON reply repeats.
    repetition_penalty: float | None = 1.05
    frequency_penalty: float | None = None
    # The guard's repair after a looping reply (D-LLM-5): when the model's supported_parameters
    # lack repetition_penalty but list frequency_penalty, that repair alone sends this value.
    # Never on a first attempt, never to a model that does not list it, and require_parameters
    # is never relaxed for it (that could drop response_format). None sends nothing.
    repair_frequency_penalty: float | None = 0.3
    # Tier 1 triage is a short classification: on a hosted OpenRouter reasoning model whose
    # record says reasoning is optional, and with no effort set above or in the prompt, the FIRST
    # Tier 1 attempt asks for reasoning off (D-LLM-5: 18 of 43 calls spent the 1,200-token cap
    # thinking). False restores the model's default reasoning on that attempt.
    tier1_reasoning_off: bool = True


# How a hosted model is asked for JSON (D-UI-48): "schema" is a strict json_schema
# response_format; "json_object" is JSON mode with the schema in the system prompt; "prompt" is
# neither (the schema in the system prompt only, no JSON guarantee). Validation is identical for
# all three (hard rule 3). "unknown" is recorded when a model was assigned while its record could
# not be fetched: it is sent as "json_object" with require_parameters off, the mode that routes
# on any endpoint taking response_format, never as a strict schema that might route nowhere.
JsonMode = Literal["schema", "json_object", "prompt", "unknown"]


class HostedModelCaps(BaseModel):
    """What the provider's model list said about one hosted model, recorded when it is assigned
    (Connect, Models page overrides) so the request builder and the description trim can use it
    without a network call. Keyed by model id under `llm.hosted_model_caps`, so a model changed
    elsewhere simply has no entry and gets the backend defaults (a strict schema)."""

    json_mode: JsonMode = "schema"
    context_length: int | None = None
    # The provider's supported_parameters, None when it does not say.
    params: list[str] | None = None
    # The model record's reasoning.mandatory (OpenRouter): True when reasoning cannot be turned
    # off, so effort "none" would be rejected. None when the record does not say.
    reasoning_mandatory: bool | None = None


INPROCESS_ENGINE = "inprocess"
OPENCODE_GO_BASE = "https://opencode.ai/inference/go"
OPENCODE_GO_ENV = "OPENCODE_GO_API_KEY"
CHATGPT_PLAN_URL = "https://api.openai.com/v1"
CHATGPT_ACCOUNT_ID = re.compile(r"[a-f0-9]{24}")


def one_address(value: Any) -> Any:
    """The one normalization of a model server address (D-VRAM-3 round 3): surrounding
    whitespace dropped where settings are read, so the consent decision (kestrel.netloc) and
    every request builder read the same text. Whitespace or a control character left INSIDE is
    not removed here; netloc classifies such an address as the internet (fail closed)."""
    return value.strip() if isinstance(value, str) else value


class BackendConfig(BaseModel):
    # `external` is read as a property (below): the declared flag OR an address on the internet.
    model_config = ConfigDict(populate_by_name=True, hide_input_in_errors=True)

    # Empty for the in-process engine, which has no endpoint.
    base_url: str = ""

    _base_url_one_address = field_validator("base_url", mode="before")(one_address)
    # "http" is every backend that answers over HTTP (Ollama, OpenRouter, the direct APIs).
    # "inprocess" is the bundled CPU embedding model (kestrel.llm.inprocess_embed, SPEC.md 8.1.1):
    # it serves the embed tier only, never sends anything anywhere, and needs no Ollama. The
    # shipped settings.yml defines it as the backend named `inprocess`.
    engine: Literal["http", "inprocess", "claude-code"] = "http"
    api_key: str | None = None
    api_key_env: str | None = None
    json_mode: Literal["json_schema", "json_object"] = "json_schema"
    thinking_control: Literal["reasoning_effort", "chat_template_kwargs", "none"] = (
        "reasoning_effort"
    )
    requires_num_ctx_modelfile: bool = False
    # Static headers sent with every request to this backend, e.g. OpenRouter's HTTP-Referer and
    # X-Title attribution headers. Never put a secret here; the API key comes from api_key_env.
    extra_headers: dict[str, str] = {}
    # True marks the ONLY kind of backend permitted to transmit operator data off the machine
    # (hard rule 1). Reachable through operator-confirmed Tier 3 escalation, or by any tier once
    # the operator has turned on Hosted mode (LLMSettings.hosted_mode, SPEC.md 6.4). Several
    # backends may be external (OpenRouter, OpenModel, Anthropic, OpenAI); a tier names at most one.
    external_flag: bool = Field(False, alias="external")
    # Wire protocol. "chat_completions" is /v1/chat/completions (Ollama, OpenRouter, any
    # OpenAI-compatible server). "responses" is the OpenAI Responses protocol (/v1/responses),
    # which is the only one openmodel.ai serves; its chat-completions endpoint was removed.
    # "messages" is the Anthropic Messages protocol (/v1/messages), which openmodel.ai also serves
    # (https://docs.openmodel.ai/en/docs/api-reference/messages); a model's `supported_protocols`
    # in its model list says which of the two it speaks, and the Settings page picks per model.
    protocol: Literal["chat_completions", "responses", "messages"] = "chat_completions"
    # Which provider's conventions to apply on top of the protocol (key check endpoint, model list
    # shape, privacy routing fields). "generic" sends nothing provider-specific. "anthropic" is
    # the Claude API direct (Messages protocol, x-api-key, output_config structured output, no
    # sampling parameters); "openai" is the OpenAI API direct (chat completions with
    # max_completion_tokens and a strict json_schema response_format).
    provider: Literal[
        "generic", "openrouter", "openmodel", "anthropic", "openai", "chatgpt", "opencode-go",
        "claude-code"
    ] = "generic"
    # A local account binding only. Authentication material lives in the plan credential store.
    chatgpt_account_id: str | None = None
    claude_account_id: str | None = None
    # A picker preference only. Never a route, grant or substitute for a live model list.
    last_plan_model: str | None = Field(default=None, max_length=128, repr=False,
                                        exclude_if=lambda value: value is None)
    hosted: HostedOptions = HostedOptions()
    # The kind of model server at a home-network address the person added on the Models page
    # (kestrel.services.lan_servers): it sets the JSON and thinking presets above and decides
    # whether Kestrel may download or build models there (Ollama only). None for the shipped
    # backends.
    server_kind: Literal["ollama", "omlx", "vllm", "llamacpp", "other"] | None = None

    @property
    def external(self) -> bool:
        """True when a call here can leave the local network: the declared flag, or a base URL
        whose ADDRESS is on the internet (kestrel.netloc). The flag can no longer make an internet
        address look local (D-LLM-15); a loopback or home-network server is not external."""
        if self.external_flag or self.provider in ("chatgpt", "opencode-go", "claude-code"):
            return True
        if self.engine != "http" or not (self.base_url or "").strip():
            return False
        from kestrel import netloc

        return netloc.classify_url(self.base_url) == netloc.INTERNET

    @external.setter
    def external(self, value: bool) -> None:
        self.external_flag = bool(value)

    def plan_account(self) -> str | None:
        """The plan binding only when the backend still has its fixed transport shape."""
        account_id = self.chatgpt_account_id
        if (
            self.provider == "chatgpt"
            and isinstance(account_id, str) and CHATGPT_ACCOUNT_ID.fullmatch(account_id)
            and self.base_url == CHATGPT_PLAN_URL
            and self.engine == "http" and self.protocol == "responses" and self.external_flag
            and self.api_key is None and self.api_key_env is None
            and not self.extra_headers and self.server_kind is None
            and not self.requires_num_ctx_modelfile
        ):
            return account_id
        return None

    def claude_account(self) -> str | None:
        """The native Claude Code route cannot be redirected or supplied an API key."""
        account = self.claude_account_id
        if (
            self.provider == self.engine == "claude-code"
            and isinstance(account, str) and re.fullmatch(r"[a-f0-9]{24}", account)
            and self.base_url == "" and self.protocol == "messages" and self.external_flag
            and self.api_key is None and self.api_key_env is None
            and not self.extra_headers and self.server_kind is None
            and not self.requires_num_ctx_modelfile and self.chatgpt_account_id is None
        ):
            return account
        return None

    @model_validator(mode="after")
    def _validate_claude_backend(self) -> BackendConfig:
        if self.claude_account_id is not None or "claude-code" in (self.engine, self.provider):
            if self.claude_account() is None:
                raise ValueError("invalid Claude plan backend")
        return self

    def valid_go_backend(self) -> bool:
        """The Go key stays on the fixed Go route, including after a settings edit."""
        return (
            self.provider == "opencode-go" and self.base_url == OPENCODE_GO_BASE + "/openai/v1"
            and self.api_key_env == OPENCODE_GO_ENV and self.external_flag
            and self.engine == "http" and self.protocol == "chat_completions"
            and not self.extra_headers and self.server_kind is None
        )

    @model_validator(mode="after")
    def _validate_go_backend(self) -> BackendConfig:
        if self.provider == "opencode-go" or self.api_key_env == OPENCODE_GO_ENV:
            if not self.valid_go_backend():
                raise ValueError("invalid OpenCode Go backend")
        return self

    @model_validator(mode="after")
    def _validate_chatgpt_backend(self) -> BackendConfig:
        if ((self.provider == "chatgpt" and self.plan_account() is None)
                or (self.provider != "chatgpt" and self.chatgpt_account_id is not None)):
            raise ValueError("invalid ChatGPT plan backend")
        return self

    @model_validator(mode="after")
    def _no_online_key_on_a_local_backend(self) -> BackendConfig:
        """A backend on this computer or the local network never carries an online provider's
        key (D-SEC-11): a settings file or restored backup that pointed such a backend's
        `api_key_env` at OPENROUTER_API_KEY and its address at a home IP would send the real key
        there without consent. The reference is dropped and logged."""
        if not self.api_key_env:
            return self
        from kestrel.llm.providers import online_key_env_names, own_key_elsewhere

        # Nor does any backend carry the key of a service of the person's own unless it sits
        # at the address that key was entered for (issue 321): every path reads the key
        # through this reference, the command line included.
        if (self.api_key_env in online_key_env_names() if not self.external
                else bool(self.base_url) and own_key_elsewhere(self.api_key_env, self.base_url)):
            import structlog

            structlog.get_logger().warning("local_backend_online_key_dropped",
                                           env=self.api_key_env)
            self.api_key_env = None
        return self

    def model_copy(self, *, update: Any = None, deep: bool = False) -> BackendConfig:
        """`update={"external": True}` sets the declared flag (the field's alias)."""
        if update and "external" in update:
            update = {("external_flag" if k == "external" else k): v for k, v in update.items()}
        return super().model_copy(update=update, deep=deep)

    @property
    def location(self) -> str:
        """netloc.THIS_COMPUTER, LOCAL_NETWORK or INTERNET for this backend's address."""
        from kestrel import netloc

        if self.engine == "claude-code" or self.provider == "claude-code":
            return netloc.INTERNET
        if self.engine != "http":
            return netloc.THIS_COMPUTER
        loc = netloc.classify_url(self.base_url)
        return netloc.INTERNET if self.external_flag else loc


class TierConfig(BaseModel):
    backend: str = "local"
    model: str
    temperature: float | None = None
    max_tokens: int | None = None
    # Per-request HTTP timeout for this tier's calls (seconds). None = the client default (180).
    timeout_s: float | None = None


# The Tier 1 description head (SPEC.md 6.2), stated in the disclosure. Equal to
# kestrel.pipeline.context.TIER1_HEAD_TOKENS (a test keeps the two the same).
HOSTED_TIER1_HEAD_TOKENS = 1200

# What each hostable tier transmits once it is routed to a hosted backend: the one source for the
# disclosure on Settings > Hosted, `kestrel setup --hosted`, and the acknowledgement record
# (HostedMode.disclosure_terms). `{t1}`/`{t2}` are the Tier 1 head and the Tier 2 ceiling.
# Each line names every kind of data its step's request carries (#363: before 0.7.9 the Tier 1
# line left out the profile, and the Tier 2 line the job's history, pay on similar jobs, source,
# link and trigger event). tests/test_disclosure_names_what_is_sent_363.py captures each request
# and fails when it carries something its line does not name. No apostrophes in these long lines:
# pages and tests compare them with rendered HTML, where an apostrophe is escaped.
_HOSTED_TIER1_SENDS = (
    "the title, organization, location, employment type, posted pay and posted date of the job, "
    "and the first {t1} tokens of the description; a short form of your profile (your headline "
    "and level, target and excluded titles, work modes, where you will work, remote and "
    "relocation, work authorization, must haves and must avoids, and your pay floor and target "
    "when the posted pay can be compared with them); and, for the consulting track, the sector, "
    "size and ownership of the organization, the kinds of signals Kestrel has seen on it, the "
    "trigger event with its quoted evidence and the need it implies, and your practice details "
    "(service lines, target organization size and sectors, excluded sectors, day rate floor and "
    "target, minimum engagement)"
)
# The opening of both Tier 2 lines (with and without resume lines): the job, its history and
# the pay on similar jobs, the organization and, for consulting, the trigger event.
_HOSTED_TIER2_JOB = (
    "the description slice (up to {t2} tokens in hosted mode) with the title, organization, "
    "location, employment type, posted pay, posted date, source and link of the job; the "
    "history of the job in Kestrel (how often and when it was seen, how many times its "
    "description changed, and its ghost score); the pay Kestrel has recorded on similar jobs; the "
    "organization context Kestrel has gathered; for the consulting track, the trigger event "
    "with its quoted evidence and source link; "
)
HOSTED_TIER_SENDS: dict[str, str] = {
    "tier1": _HOSTED_TIER1_SENDS,
    "tier2": (
        _HOSTED_TIER2_JOB + "your confirmed labels used as examples, your full profile, and "
        "the corrections you made to how Kestrel read a requirement, with their notes; and, "
        "only when you click Assess on Profile > Documents or Suggest again on Profile, "
        "your resume text"
    ),
    "tier3": (
        "the opportunity, the research gathered on it, and your profile, for cover letters, "
        "engagement outlines, research summaries, contact finding and negotiation prep; for a "
        "follow-up, also the application's stage, dates and next-action note"
    ),
    "docsel": "your resume variant texts and the opportunity summary",
    "trigger": (
        "the public filing or feed item being classified for the consulting track (SEC EDGAR, "
        "RSS, PE portfolio pages)"
    ),
    "frontier": ("the Tier 2 prompt for one opportunity, only after you preview and confirm it"),
}
# The Deeper read line while the active Tier 2 prompt places the resume digest (v4, v5): the
# approved words (owner, 2026-12-18) sit before the confirm clause (D-PRIV-36304 amendment 2).
HOSTED_FRONTIER_SENDS_V4 = (
    "the Tier 2 prompt for one opportunity, and lines from your current resume (your skills "
    "groups and up to 20 of your bullets, as you wrote them), only after you preview and "
    "confirm it"
)


# The short form of the disclosure on Settings > Online models (#273; owner-approved wording,
# 2026-11-24, with item 79 of 2026-11-26 for the lead). It is NOT part of the acknowledgement
# record (HostedMode.disclosure_terms): the full text above stays the record, shown word for word
# under "Full disclosure", so changing this text asks nobody to tick again. One line per send in
# HOSTED_TIER_SENDS, by the same keys (a test holds the two together).
HOSTED_SUMMARY_LEAD = (
    "With online models on, Kestrel sends job and profile text to the provider you pick, under "
    "your own key. With Online model chosen, most steps send on their own as you work. Deeper "
    "reads always ask first. Local models send nothing on their own."
)
HOSTED_TIER_SUMMARY: dict[str, str] = {
    "tier1": (
        "the job's title, company, location, type, pay, posted date and the start of its "
        "description, and a short form of your profile (your titles, level, pay floor and "
        "target, work preferences, work authorization, must haves and must avoids). For "
        "consulting, also the company's sector, size and ownership, the signals Kestrel has seen "
        "on it, the trigger event and your practice details."
    ),
    "tier2": (
        "the job description and its title, company, location, type, pay, posted date, source "
        "and link, how often Kestrel has seen it and its ghost score, pay Kestrel recorded on "
        "similar jobs, what Kestrel has gathered about the company (and, for consulting, the "
        "trigger event), your profile, your corrections and labeled examples{resume_lines}."
    ),
    "tier3": (
        "the job, the research on it and your profile, for cover letters, outlines, summaries, "
        "contact finding and negotiation prep. For a follow-up, also the application's stage, "
        "dates and next-action note."
    ),
    "docsel": "your resume versions and the job summary.",
    "trigger": "the public filing or feed item being checked (SEC EDGAR, RSS, PE portfolio pages).",
    "frontier": (
        "the Full review request for one job{resume_lines}, only after you preview it and confirm."
    ),
}
# The Full review line's resume part, shown only while the active prompt sends it (the same flag
# the acknowledgement record reads, HostedMode.resume_lines).
HOSTED_TIER2_SUMMARY_RESUME = (
    ", and some lines from your resume (your skills groups and up to 20 bullets)"
)
HOSTED_RESUME_TEXT_SUMMARY = (
    "Your full resume text",
    "only when you click Assess on Profile > Documents or Suggest again on Profile.",
)
HOSTED_GOOD_TO_KNOW: tuple[str, ...] = (
    "The provider's own rules decide how long it keeps what you send. Kestrel can't take it back.",
    "OpenRouter free models may train on what you send, unless data collection is set to deny. "
    "With deny on, there may be no free model left.",
    "Your current employer is hidden only if confidential mode is on and you have chosen it "
    "(Settings > Privacy and access). With confidential mode on and no employer chosen, nothing "
    "is sent and the job waits in quarantine.",
    "Kestrel also checks the provider's model list and your balance from time to time. Nothing "
    "else is sent.",
    "Your key stays on this computer and goes only to the provider.",
)


def disclosure_summary(hm: HostedMode) -> dict[str, Any]:
    """The short form as the page shows it: the lead, one line per send (in the record's order,
    keyed like it), the resume text line and the Good to know points."""
    resume = HOSTED_TIER2_SUMMARY_RESUME if hm.resume_lines else ""
    return {
        "lead": HOSTED_SUMMARY_LEAD,
        "steps": [(k, v.format(resume_lines=resume)) for k, v in HOSTED_TIER_SUMMARY.items()
                  if k in hm.disclosure_terms()["sends"]],
        "resume_text": HOSTED_RESUME_TEXT_SUMMARY,
        "good": HOSTED_GOOD_TO_KNOW,
    }


# The provider reads online models make on their own, stated in the disclosure the person ticks
# (D-REL-41): the model list (held about a day) and, on OpenRouter, the balance (held five
# minutes), each with the saved key only, and only while online models are in use.
HOSTED_PROVIDER_READS = (
    "Online models will periodically check the model list and your balance with your provider. "
    "Nothing else is sent."
)


# The Tier 2 line when the evaluate/v4 prompt is active (scoring.evaluate_version, D-SCORE-29): it
# also sends the resume digest (D-SCORE-25). The disclosure lists exactly what the active version
# sends, so turning v4 on asks for Hosted mode again (D-SCORE-30 amendment).
HOSTED_TIER2_SENDS_V4 = (
    _HOSTED_TIER2_JOB + "your confirmed labels used as examples, your full profile, "
    "lines from your current resume (your skills groups and up to 20 of your bullets, as "
    "you wrote them), and the corrections you made to how Kestrel read a requirement, with "
    "their notes; and, only when you click Assess on Profile > Documents or Suggest again on "
    "Profile, your resume text"
)


def bind_disclosure(settings: Any) -> None:
    """Point the Hosted disclosure at the active Tier 2 prompt version. Settings calls it on every
    validation; a caller that changes `scoring.evaluate_version` on a live copy calls it again."""
    hm = getattr(getattr(settings, "llm", None), "hosted_mode", None)
    if hm is not None:
        hm.resume_lines = sends_resume_lines(f"evaluate/{settings.scoring.evaluate_version}")


def sends_resume_lines(prompt_version: str) -> bool:
    """Whether a Tier 2 prompt version places the resume digest: the one rule the app's
    disclosure and `kestrel bench` both use (D-SCORE-30)."""
    return str(prompt_version).rsplit("/", 1)[-1] in ("v4", "v5")


class HostedMode(BaseModel):
    """Hosted mode (SPEC.md 6.4): the operator's explicit, informed opt-in to run ANY tier on a
    hosted model through their own key. Off by default. A tier that names an external backend is
    only USED when `enabled` and `acknowledged_at` are both set; otherwise the client refuses it
    exactly as it always has (ExternalBackendError). Tier 3 escalation is unaffected: it carries
    its own per-item confirmation and does not need this."""

    enabled: bool = False
    # Whether the active Tier 2 prompt sends resume lines (evaluate/v4). A validated field, so it
    # survives every model_dump/model_validate rebuild (the worker's _hosted_now); Settings always
    # sets it from scoring.evaluate_version, and no file or setting row may set it (D-SCORE-30).
    # The unbound default describes the default install (Scoring.evaluate_version "v4",
    # D-SCORE-32), so a HostedMode() built outside Settings never under-states what is sent.
    resume_lines: bool = True
    # ISO timestamp written when the operator accepts the disclosure on Settings > Hosted. Kept
    # separate from `enabled` so a bare `enabled: true` in YAML cannot skip the acknowledgement.
    acknowledged_at: str | None = None
    # With confidential mode on, redact the current employer before a hosted send and REFUSE the
    # send when there is no redaction map (same rule as Tier 3). False means the operator has
    # chosen to send unredacted; it is not exposed in the UI and must be set deliberately.
    redact_confidential: bool = True
    # The description slice on a tier whose backend is external (D-LLM-3). The slice is sized to
    # the chosen model's context window (llm.hosted_model_caps) minus the prompt and the output
    # budget, never below `max_jd_tokens` (the floor) and never above `jd_ceiling_tokens` (the
    # cost bound the disclosure states). Unknown context: the local budget, at least the floor.
    # Tier 2 keeps the head and a tail window (comp and location often sit at the end).
    max_jd_tokens: int = 3000
    jd_ceiling_tokens: int = 16000
    # The "Free models only" choice made on the last Connect (Settings > Hosted or
    # `kestrel setup --hosted --free`). Recorded so the form shows the standing choice and the
    # operator can see, and reverse, it; the picks themselves are the per-tier rows.
    free_only: bool = False
    # What the disclosure said when it was accepted (disclosure_terms(): the Tier 1 head, the
    # Tier 2 ceiling, and the filled per-tier "sends" lines). Written with acknowledged_at. When
    # the current disclosure differs (a raised ceiling, a new item sent) the acknowledgement is
    # void: `active` is False and the client refuses every hosted send until the operator
    # accepts the new disclosure (Privacy: what is sent is stated before the operator confirms).
    acknowledged_terms: dict[str, Any] | None = None
    # The run card's stored rows (`setup.run_choice` and the stored `llm.mode`) as the setting
    # table held them when these settings were loaded, so the one rule for online sends
    # (kestrel.llm.consent.online_send_held, D-PRIV-798) can be asked of a Settings object
    # alone. Not a setting: no YAML key or row can supply it (load_settings sets it from
    # RUN_CARD_OVERRIDE, which only setting_overrides.overrides_from_rows writes). None means
    # these settings were not built from the setting rows at all.
    _run_card: dict[str, Any] | None = PrivateAttr(default=None)

    def disclosure_terms(self) -> dict[str, Any]:
        """The disclosure as it reads now, in comparable form."""
        t1 = min(HOSTED_TIER1_HEAD_TOKENS, self.max_jd_tokens)
        t2 = max(self.max_jd_tokens, self.jd_ceiling_tokens)
        sends = dict(HOSTED_TIER_SENDS)
        if self.resume_lines:
            sends["tier2"] = HOSTED_TIER2_SENDS_V4
            sends["frontier"] = HOSTED_FRONTIER_SENDS_V4
        return {
            "tier1_head_tokens": t1,
            "tier2_ceiling_tokens": t2,
            "sends": {k: v.format(t1=t1, t2=t2) for k, v in sends.items()},
            "provider_reads": HOSTED_PROVIDER_READS,
        }

    def current_receipt(self) -> tuple[str, dict[str, Any]] | None:
        """The original receipt for resuming an explicitly paused, still-current approval."""
        if self.acknowledgement_current and self.acknowledged_at and self.acknowledged_terms:
            return self.acknowledged_at, self.acknowledged_terms
        return None

    @property
    def acknowledgement_current(self) -> bool:
        """The operator accepted THIS disclosure, not an earlier one."""
        return bool(self.acknowledged_at) and self.acknowledged_terms == self.disclosure_terms()

    @property
    def active(self) -> bool:
        return self.enabled and self.acknowledgement_current


RunMode = Literal["local", "hosted", "both"]
# The rows the run card is read from (kestrel.llm.consent.CHOICE_KEY, MODE_KEY) and the reserved
# entry the setting-table layer carries them under (HostedMode._run_card, D-PRIV-798).
RUN_CARD_KEYS: tuple[str, ...] = ("setup.run_choice", "llm.mode")
RUN_CARD_OVERRIDE = "__run_card__"
MODES: tuple[str, ...] = ("local", "hosted")
# What ONE run may be asked for (Runs "This run only", D-UI-103): "both" runs the quick screen on
# this computer and sends only the full rating to the online model. It is never a stored mode.
RUN_CHOICES: tuple[str, ...] = ("local", "hosted", "both")
# The tiers an online run sends under each choice.
BOTH_ONLINE_TIERS: tuple[str, ...] = ("tier2",)


class LLMSettings(BaseModel):
    backends: dict[str, BackendConfig]
    # The LOCAL tier set: the active hardware profile's derived models. What the pipeline reads
    # (`settings.llm.tiers[...]`) is this set, overlaid tier by tier with `hosted_tiers` when the
    # effective mode is "hosted" (load_settings / apply_mode, SPEC.md 6.4, D-HOSTED-2).
    tiers: dict[str, TierConfig]
    # The HOSTED tier set: which external backend and model each tier uses under mode "hosted".
    # A tier absent here stays local in either mode. `embed` is never hosted: it runs on Ollama
    # or on the in-process engine (the hosted_only profile routes it there in `llm.tiers`).
    # Written by Settings > Hosted and `kestrel setup --hosted`; never read directly by the
    # pipeline.
    hosted_tiers: dict[str, TierConfig] = {}
    # The switch: "local" runs every tier on this machine; "hosted" overlays hosted_tiers. A run
    # may override it for its own duration (Worker.run(mode=...), `kestrel run --hosted|--local`,
    # POST /api/run/now). "hosted" is only honored with hosted_mode acknowledged AND tier1 and
    # tier2 assigned; otherwise the effective mode is local (hosted_mode_problem says why).
    mode: RunMode = "local"
    ollama_native_url: str = "http://127.0.0.1:11434"
    _native_url_one_address = field_validator("ollama_native_url", mode="before")(one_address)
    hosted_mode: HostedMode = HostedMode()
    # Per hosted model id: how to ask it for JSON and its context window (HostedModelCaps).
    # One setting row holds the whole map (model ids contain dots, which a dotted key cannot).
    hosted_model_caps: dict[str, HostedModelCaps] = {}
    # Why a STORED online choice (Online or Both) fell back to local when these settings were
    # resolved (apply_mode), or None: the run says so instead of switching silently (#240,
    # D-PRIV-942). Not set when online models are switched off: that is the person's own choice.
    # Not a setting and never saved.
    _fell_back: str | None = PrivateAttr(default=None)


# --------------------------------------------------------------------------- pipeline / scoring
class Concurrency(BaseModel):
    tier1: int = Field(default=4, ge=1, le=16, strict=True)
    tier2: int = Field(default=2, ge=1, le=16, strict=True)
    # Embedding is a small, fast model (nomic-embed-text) and does not contend with the tier
    # models for VRAM the way tier1/tier2 do, so it can run wider without causing swap thrash.
    # The in-process engine serializes its own runs, so a wider setting only queues there.
    embed: int = Field(default=4, ge=1, le=16, strict=True)
    # Whether the person chose tier2 themselves (a saved setting, an environment variable, or a
    # value other than the shipped 2). Set by load_settings; a Concurrency built any other way
    # counts as chosen, so nothing is changed for it. Not a setting and never saved.
    _tier2_chosen: bool = PrivateAttr(default=True)
    # Every count the person chose, by the same rule (D-VRAM-1); `_tier2_chosen` is
    # "tier2" in it. A count not in it follows the hardware profile on a local model.
    _chosen: frozenset[str] = PrivateAttr(default=frozenset({"tier1", "tier2", "embed"}))

    @field_validator("tier1", "tier2", "embed", mode="before")
    @classmethod
    def _whole_number_text(cls, value: object) -> object:
        """Environment variables arrive as text (`KESTREL_CONCURRENCY__TIER1=4`). A whole-number
        string is read as that integer; the strict int field still rejects fractions, booleans,
        floats and out-of-range values."""
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            return int(value.strip())
        return value


# Tier 2 on an ONLINE model runs this many requests at once unless the person chose a number
# (#92): hosted calls do not share this computer's memory, so the local default of 2 (which
# protects a 16 GB card from model swap thrash) only slows them. Local defaults never change.
ONLINE_TIER2_CONCURRENCY = 4


def _tier2_chosen(parsed: Settings, db_overrides: dict | None) -> bool:
    """Whether the person set the Tier 2 parallel count (`_chosen_counts`)."""
    return "tier2" in _chosen_counts(parsed, db_overrides)


def _chosen_counts(parsed: Settings, db_overrides: dict | None) -> frozenset[str]:
    """The parallel counts the person set: a saved setting, an environment variable
    (KESTREL_CONCURRENCY__<TIER>, or the whole KESTREL_CONCURRENCY), or any value other than the
    shipped default. The shipped file itself says the defaults, so those values alone are not a
    choice (D-VRAM-1)."""
    saved = (db_overrides or {}).get("concurrency")
    names = {k.upper() for k in os.environ}
    chosen: set[str] = set()
    for tier in ("tier1", "tier2", "embed"):
        if isinstance(saved, dict) and tier in saved:
            chosen.add(tier)
        elif {f"KESTREL_CONCURRENCY__{tier.upper()}", "KESTREL_CONCURRENCY"} & names:
            chosen.add(tier)
        elif getattr(parsed.concurrency, tier) != Concurrency.model_fields[tier].default:
            chosen.add(tier)
    return frozenset(chosen)


# The record of the hardware profile `kestrel setup` chose, in config_dir (kestrel.llm.profiles
# writes it; this module only reads its name, so the settings layer needs nothing above it).
ACTIVE_PROFILE_FILENAME = "hardware_profile.json"
# The active profile's limits, kept while hardware_profile.json is unchanged: settings are loaded
# on every request, and this saves two file reads and a parse each time (D-VRAM-1).
_counts_cache: dict[str, Any] = {"key": None, "value": None}


def recorded_memory_gb(hardware: Any) -> float | None:
    """GB the models may use on the computer in a hardware_profile.json record, or None when it
    names none. The number of kestrel.llm.profiles.memory_budget_gb, which this module cannot
    import; tests/test_vram_profiles.py holds the two to the same answer."""
    hw = hardware if isinstance(hardware, dict) else {}
    ram, vram = (v if isinstance(v, int | float) and v is not True and v > 0 else None
                 for v in (hw.get("ram_gb"), hw.get("vram_gb")))
    if hw.get("gpu_vendor") == "nvidia" and vram:
        return vram
    return round(ram * 0.75, 1) if ram else None


def _profile_limits_for(name: str, hardware: Any = None) -> tuple[int, int, int | None] | None:
    """(tier1, tier2, parallel) of models.yml profile `name`: its two counts as written, and the
    most requests at once its models fit at (None when it declares none; D-LLM-38201).
    On a recorded computer with less memory than the profile's `parallel_needs_gb` it is 1
    (D-LLM-38202). None as `profile_counts_for` says."""
    import yaml

    try:
        raw = (paths.packaged_config() / "models.yml").read_text(encoding="utf-8")
        prof = (yaml.safe_load(raw) or {}).get("profiles", {}).get(name)
    except (OSError, yaml.YAMLError, AttributeError):
        return None
    if not isinstance(prof, dict) or prof.get("kind") == "hosted":
        return None
    models = prof.get("models")
    if not isinstance(models, dict) or not any(models.values()):
        return None
    counts = prof.get("concurrency")
    if not isinstance(counts, dict):
        return None
    t1, t2 = counts.get("tier1"), counts.get("tier2")
    if type(t1) is not int or type(t2) is not int or t1 < 1 or t2 < 1:
        return None
    if "parallel" not in counts:
        return t1, t2, None
    cap = counts["parallel"]
    if type(cap) is not int or cap < 1:
        return None
    memory, needs = recorded_memory_gb(hardware), counts.get("parallel_needs_gb")
    if memory is not None and isinstance(needs, int | float) and memory < needs:
        cap = 1
    return t1, t2, cap


def profile_counts_for(name: str) -> tuple[int, int] | None:
    """(tier1, tier2) of models.yml profile `name`, each at most its declared `parallel`, or None
    for a name that is not a profile, a profile that runs nothing on this computer (kind hosted,
    or no local model) or counts that are not whole numbers of at least 1. kestrel.llm.profiles
    parses the same file into its catalog; tests/test_vram_safe.py holds the two to the same
    answer for every profile."""
    limits = _profile_limits_for(name)
    if limits is None:
        return None
    t1, t2, cap = limits
    return (t1, t2) if cap is None else (min(t1, cap), min(t2, cap))


def profile_limits() -> tuple[int, int, int | None] | None:
    """The active hardware profile's (tier1, tier2, parallel) on the computer it was recorded for
    (`_profile_limits_for`), or None when no profile is recorded or its record cannot be read."""
    import json

    p = paths.config_dir() / ACTIVE_PROFILE_FILENAME
    try:
        st = p.stat()
        key: tuple | None = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None and _counts_cache["key"] == key:
        return _counts_cache["value"]
    value: tuple[int, int, int | None] | None = None
    if key is not None:
        try:
            record = json.loads(p.read_text(encoding="utf-8"))
            name, hardware = record.get("profile"), record.get("hardware")
        except (OSError, ValueError, AttributeError):
            name = hardware = None
        if isinstance(name, str):
            value = _profile_limits_for(name, hardware)
    _counts_cache.update(key=key, value=value)
    return value


def runs_on_ollama(backends: Any, tier_cfg: Any) -> bool:
    """Whether one tier runs on Ollama: the `local` backend, or a local HTTP model server that is
    Ollama or does not say what it is (kestrel.llm.profiles.ollama_needed asks this per tier)."""
    if tier_cfg.backend == "local":
        return True
    b = backends.get(tier_cfg.backend)
    return bool(b is not None and not b.external and getattr(b, "engine", "http") == "http"
                and getattr(b, "server_kind", None) in (None, "ollama")
                and (b.base_url or "").lower().startswith("http"))


def runs_on_this_computer(backends: Any, tier_cfg: Any) -> bool:
    """`runs_on_ollama`, and at an address on this computer: a server elsewhere has a card Kestrel
    knows nothing of (D-LLM-38208), and a network name is never looked up, so it is elsewhere too
    (D-LLM-39401)."""
    from kestrel import netloc

    if not runs_on_ollama(backends, tier_cfg):
        return False
    b = backends.get(tier_cfg.backend)
    return b is None or b.location == netloc.THIS_COMPUTER


def apply_profile_concurrency(settings: Settings) -> None:
    """D-VRAM-1: a tier on a local model whose count the person did not choose runs at most the
    hardware profile's count (models.yml `concurrency`), so a smaller computer is not sent the
    16 GB card's 4 and Kestrel offers an Ollama parallel setting its profile was sized for. The
    embed tier, which the profile does not name, is held to the larger of the two, since Ollama's
    parallel setting covers every model at once. On this computer no such count passes the
    profile's `parallel` (D-LLM-38201). Only ever lowers; an online tier, a chosen count and an
    install with no local profile are unchanged."""
    cap = profile_limits()
    if cap is None:
        return
    c = settings.concurrency
    t1, t2, fits = cap
    limits = {"tier1": t1, "tier2": t2, "embed": max(t1, t2)}
    for tier, limit in limits.items():
        cfg = settings.llm.tiers.get(tier)
        if tier in c._chosen or cfg is None or not runs_on_ollama(settings.llm.backends, cfg):
            continue
        if fits is not None and runs_on_this_computer(settings.llm.backends, cfg):
            limit = min(limit, fits)
        setattr(c, tier, min(getattr(c, tier), limit))


class Pipeline(BaseModel):
    tier1_min_confidence: float = 0.6
    max_jd_tokens: int = 6000
    # Roles from a found company board that the smart filter did not keep are scored in the
    # background, at most this many a day (D-SRC-8). 0 turns the background scoring off.
    lane_daily_cap: int = 200


class EmploymentWeights(BaseModel):
    role_fit: float = 0.30
    domain_match: float = 0.20
    company_context: float = 0.20
    comp_logistics: float = 0.15
    trajectory: float = 0.15


class ConsultingWeights(BaseModel):
    engagement_fit: float = 0.30
    buyer_access: float = 0.20
    economics: float = 0.20
    delivery_feasibility: float = 0.15
    strategic_value: float = 0.15


class ScoringWeights(BaseModel):
    employment: EmploymentWeights = EmploymentWeights()
    consulting: ConsultingWeights = ConsultingWeights()


class Scoring(BaseModel):
    divergence_flag: float = 0.75
    weights: ScoringWeights = ScoringWeights()
    # The Tier 2 and Tier 3 prompt version (issue #208, D-SCORE-29): v4 adds the plain floor and
    # target wording, the resume digest and worth_checking. v4 is the default (owner, D-SCORE-32).
    # INTERNAL setting, not a user choice: no page or route writes it. It exists for the bench
    # (whose --prompt-version is separate) and for support, who may set it in the settings file;
    # it stays local only (settings_io.LOCAL_ONLY_EXACT) because it decides what goes online.
    evaluate_version: Literal["v3", "v4", "v5"] = "v5"


class Thresholds(BaseModel):
    apply: float = 4.0
    consider: float = 3.0


class ConsultingSettings(BaseModel):
    min_trigger_confidence: float = 0.5
    max_trigger_age_days: int = 120


class Learning(BaseModel):
    min_labels_for_calibration: int = 30
    few_shot_k: int = 3
    # Retrieval benefits from far fewer examples than regression, so this bar (PROMPTS.md FEW_SHOT)
    # is deliberately lower than min_labels_for_calibration.
    min_labels_for_few_shot: int = 15
    min_labels_for_reranker: int = 200
    reranker_max_mae: float = 0.6
    reranker_uncertain_band: float = 0.4
    drift_threshold: float = 0.8
    # The three switches on Settings > Scoring and learning (D-UI-108). Each stage still waits for
    # its own floor above; a switch only lets the operator turn a stage off. On by default.
    use_examples: bool = True
    tune_weights: bool = True
    build_model: bool = True


class Tier0(BaseModel):
    """Which hard-blocker rules the operator switched off, per track (Settings > Which roles you
    see, D-UI-106). Rule ids are the ids in filters.yml. An unknown id is ignored, so a rule
    removed in a later version never breaks loading. Nothing a rule had set aside is deleted."""

    rules_off: dict[str, list[str]] = {}


class Stories(BaseModel):
    merge_threshold: float = 0.88


_INT = TypeAdapter(int)  # pydantic's own int rules, so a value that loaded keeps loading


class Docs(BaseModel):
    max_pages: int = 2

    @field_validator("max_pages", mode="before")
    @classmethod
    def _usable_page_limit(cls, value: object) -> object:
        """A value that loaded as a whole number of at least 1 before this validator loads as the
        same number now (3, "3", 3.0 and "3.0" are all 3; a larger number stays as typed). Only
        what could not load as a positive whole number reads as the default 2: text that is not a
        number, a list, a mapping, null, a bool, NaN, infinity, a fraction, and anything below 1.
        So one bad value (a hand edit, or a restored row from a file that is not Kestrel's own)
        never stops every page from loading (D-DOC-972). The Settings row accepts 1 to 5 on save;
        the guard does not enforce that on a hand edit."""
        if isinstance(value, bool):
            return 2
        try:
            number = _INT.validate_python(value)
        except ValidationError:
            return 2
        return number if number >= 1 else 2


class Liveness(BaseModel):
    cadence_days: int = 3
    recheck_hours: int = 24  # a posting with one expired read is read again after this long


class Notify(BaseModel):
    enabled: bool = True
    high_score: float = 4.5
    ntfy_topic: str | None = None
    webhook_url: str | None = None
    toast: bool = True  # Windows toast via win11toast, default on
    # Per-item scored notifications MUST stay off by default: a tool that pings on every item gets
    # muted and then the useful notifications never land either (SPEC-INTERFACES 6).
    per_item_scored: bool = False
    # Per-event-kind toggles; a kind absent from the map is on. Every event is individually
    # toggleable (SPEC-INTERFACES 6). The delivery layer batches to at most one per minute.
    events: dict[str, bool] = {}
    batch_seconds: int = 60  # never more than one delivered notification per this window
    # The notification sound (D-UI-95): on by default with Chime. Bad stored values read as the
    # default and a volume is clamped (kestrel.ui_settings), so a stray row never breaks loading.
    sound: Annotated[bool, BeforeValidator(ui_settings.lenient(ui_settings.flag, True))] = True
    sound_name: Annotated[
        str, BeforeValidator(ui_settings.lenient(ui_settings.sound_name, ui_settings.DEFAULT_SOUND))
    ] = ui_settings.DEFAULT_SOUND
    sound_volume: Annotated[
        float,
        BeforeValidator(ui_settings.lenient(ui_settings.sound_volume, ui_settings.DEFAULT_VOLUME)),
    ] = ui_settings.DEFAULT_VOLUME
    # Quiet hours hold back pop-ups and sounds; the bell still collects (SPEC-INTERFACES 6).
    quiet_hours: Annotated[
        dict,
        BeforeValidator(
            ui_settings.lenient(ui_settings.quiet_hours, ui_settings.default_quiet_hours)
        ),
    ] = ui_settings.default_quiet_hours()


class Research(BaseModel):
    searx_url: str | None = None


class MCP(BaseModel):
    enabled: bool = False
    port: int = 9110


class Server(BaseModel):
    host: str = "127.0.0.1"
    bind_all: bool = False
    # Hostnames at which the operator publishes Kestrel through a reverse tunnel (docs/WEBAPP.md:
    # Cloudflare Tunnel + Access). A request arriving through the tunnel reaches loopback but
    # carries the public hostname as Host and as Origin on HTMX POSTs, so both guards need to
    # know it. Exact hostnames only, never wildcards; https origins only.
    public_hostnames: list[str] = []
    # #153: how long Quit lets a model call that is already running finish before it is cut off
    # and its task handed back (refunded, not failed). Idle work stops at once either way.
    quit_grace_s: float = 5.0

    @field_validator("quit_grace_s")
    @classmethod
    def _grace_bounds(cls, v: float) -> float:
        return min(max(float(v), 0.0), 30.0)  # clamp, never reject; 30 s is the quit ceiling

    @field_validator("public_hostnames")
    @classmethod
    def _exact_hostnames(cls, v: list[str]) -> list[str]:
        """Starlette's TrustedHost treats a leading `*` as a suffix wildcard, which would re-open
        DNS rebinding on the loopback bind where the LAN key is exempt. Refuse anything that is not
        a plain, lowercase hostname; a bad entry fails config load loudly rather than silently
        widening the guard."""
        out: list[str] = []
        for raw in v:
            h = (raw or "").strip().lower()
            if not h:
                continue
            if any(ch in h for ch in "*/:@? \t") or h.startswith(".") or h.endswith("."):
                raise ValueError(f"server.public_hostnames: {raw!r} is not an exact hostname")
            out.append(h)
        return out


class Ingest(BaseModel):
    # Descriptive User-Agent with a contact address (mandatory for SEC EDGAR; polite everywhere).
    user_agent: str = "Kestrel/1.0 (+https://kestrelapp.co)"
    default_rate_per_sec: float = 2.0
    workday_rate_per_sec: float = 1.0
    sec_rate_per_sec: float = 10.0
    detail_concurrency: int = 4
    request_timeout_s: float = 60.0
    respect_robots: bool = True


class Pursuits(BaseModel):
    # Default ghosting threshold until outcome data sets it empirically (SPEC-MODULES.md 5.6).
    ghosting_days: int = 21


UI_SCHEMES: tuple[str, ...] = ("indigo", "teal", "plum", "graphite", "contrast")


class Updates(BaseModel):
    """The update checker (SPEC-INTERFACES.md 1.5). It only asks; it never downloads."""

    enabled: bool = True
    # Literal rather than importing updater.FEED_URL: keep config free of service imports.
    # Must match kestrel.services.updater.FEED_URL (a test pins it).
    feed_url: str = "https://kestrelapp.co/latest.json"
    check_hours: int = 24


class UI(BaseModel):
    """Appearance (docs/UI_PROPOSAL.html). `scheme` is the color scheme the server renders as
    `data-scheme` on <html> for the first paint; the browser's own localStorage copy then wins.
    Light/dark/system is per browser only and never stored here."""

    scheme: Literal["indigo", "teal", "plum", "graphite", "contrast"] = "indigo"
    # Desktop window: closing it hides Kestrel to the tray (the worker keeps running) instead of
    # quitting. On by default; Settings > Appearance turns it off (D-UI-8).
    close_to_tray: bool = True
    # The scene behind the page title and the seasonal touches over it (D-UI-110, D-UI-111). The
    # scene follows the install, never the browser. Change daily cycles the checked scenes by
    # local date. A touch group off turns all of its touches off; touches_off names single ones.
    scene: Annotated[
        str, BeforeValidator(ui_settings.lenient(ui_settings.scene, ui_settings.DEFAULT_SCENE))
    ] = ui_settings.DEFAULT_SCENE
    scene_daily: Annotated[bool, BeforeValidator(ui_settings.lenient(ui_settings.flag, True))] = (
        True
    )
    scene_rotation: Annotated[
        list[str],
        BeforeValidator(
            ui_settings.lenient(ui_settings.scene_rotation, lambda: list(ui_settings.SCENES))
        ),
    ] = list(ui_settings.SCENES)
    scene_animate: Annotated[bool, BeforeValidator(ui_settings.lenient(ui_settings.flag, True))] = (
        True
    )
    touches_enabled: Annotated[
        bool, BeforeValidator(ui_settings.lenient(ui_settings.flag, True))
    ] = True
    touches_off: Annotated[
        list[str], BeforeValidator(ui_settings.lenient(ui_settings.touches_off, list))
    ] = []
    touch_groups_off: Annotated[
        list[str], BeforeValidator(ui_settings.lenient(ui_settings.touch_groups_off, list))
    ] = []
    # Your picture (D-UI-112): a lettered initial, one of six drawn marks, or a photo (the file
    # lives in the data folder, never in a resume or export).
    avatar: Annotated[
        str, BeforeValidator(ui_settings.lenient(ui_settings.avatar, "initial"))
    ] = "initial"
    text_size: Annotated[
        str, BeforeValidator(ui_settings.lenient(ui_settings.text_size, "default"))
    ] = "default"
    reduce_motion: Annotated[
        bool, BeforeValidator(ui_settings.lenient(ui_settings.flag, False))
    ] = False
    # Classic page loads (D-UI-220): a new document for every page change instead of the
    # in-place swap. A fallback, off by default.
    classic_nav: Annotated[
        bool, BeforeValidator(ui_settings.lenient(ui_settings.flag, False))
    ] = False
    # Details for support on a role's Evaluation tab (#214, D-PRIV-953): IDs and states only,
    # shown on this computer only. Off by default.
    support_details: Annotated[
        bool, BeforeValidator(ui_settings.lenient(ui_settings.flag, False))
    ] = False


class Region(BaseModel):
    """Region (D-UI-109): country is the United States and currency US dollars, both fixed, so
    neither is a setting. The date format and 12 or 24 hour time are editable and apply to every
    date and time the interface prints."""

    date_format: Annotated[
        str,
        BeforeValidator(
            ui_settings.lenient(ui_settings.date_format, ui_settings.DEFAULT_DATE_FORMAT)
        ),
    ] = ui_settings.DEFAULT_DATE_FORMAT
    time_format: Annotated[
        str, BeforeValidator(ui_settings.lenient(ui_settings.time_format, "12h"))
    ] = "12h"


# --------------------------------------------------------------------------------- top-level
class _MissingBackendsSource(PydanticBaseSettingsSource):
    """The packaged `llm.backends` entries whose names the seeded settings.yml does not define."""

    def __init__(self, settings_cls, seeded: str, packaged: Path) -> None:
        super().__init__(settings_cls)
        mine = YamlConfigSettingsSource(settings_cls, yaml_file=seeded)()
        shipped = YamlConfigSettingsSource(settings_cls, yaml_file=str(packaged))()
        have = set((mine.get("llm") or {}).get("backends") or {})
        extra = {
            name: cfg
            for name, cfg in ((shipped.get("llm") or {}).get("backends") or {}).items()
            if name not in have
        }
        self._data = {"llm": {"backends": extra}} if extra else {}

    def get_field_value(self, field, field_name):  # pragma: no cover - __call__ is used
        return self._data.get(field_name), field_name, False

    def __call__(self) -> dict:
        return self._data


# Holds the resolved settings.yml path for the YAML source (set per load_settings call so the
# path stays dynamic and re-readable).
_yaml_path: dict[str, str | None] = {"path": None}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KESTREL_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    llm: LLMSettings
    concurrency: Concurrency = Concurrency()
    pipeline: Pipeline = Pipeline()
    scoring: Scoring = Scoring()
    thresholds: Thresholds = Thresholds()
    consulting: ConsultingSettings = ConsultingSettings()
    learning: Learning = Learning()
    tier0: Tier0 = Tier0()
    stories: Stories = Stories()
    docs: Docs = Docs()
    liveness: Liveness = Liveness()
    notify: Notify = Notify()
    research: Research = Research()
    mcp: MCP = MCP()
    server: Server = Server()
    ingest: Ingest = Ingest()
    pursuits: Pursuits = Pursuits()
    ui: UI = UI()
    region: Region = Region()
    updates: Updates = Updates()

    # Top-level so Tier 0 rules can read `settings.max_posting_age_days` exactly as SPEC.md 6.1
    # writes it (its sibling is nested as `settings.consulting.max_trigger_age_days`).
    max_posting_age_days: int = 45
    confidential_mode: bool = False
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _bind_disclosure_to_the_prompt_version(self) -> Settings:
        """The Hosted disclosure lists what the active Tier 2 prompt sends (D-SCORE-30 amendment):
        resume lines only while scoring.evaluate_version is v4."""
        bind_disclosure(self)
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        # Precedence, first wins: init (setting-table row) > env > dotenv > YAML > field defaults.
        sources = [init_settings, env_settings, dotenv_settings]
        yaml_file = _yaml_path["path"]
        if yaml_file:
            sources.append(YamlConfigSettingsSource(settings_cls, yaml_file=yaml_file))
        # Seeding never overwrites the operator's file, so a backend shipped in a later version
        # (a new hosted provider) is added from the packaged copy by name. Only whole missing
        # backends: nothing fills fields into an entry the seeded file has, and nothing else
        # (tiers included) comes back (D-CONFIG-LAYER).
        packaged = Path(str(paths.packaged_config() / "settings.yml"))
        if yaml_file and packaged.is_file() and str(packaged) != yaml_file:
            sources.append(_MissingBackendsSource(settings_cls, yaml_file, packaged))
        sources.append(file_secret_settings)
        return tuple(sources)


# The data-home `.env` is the ONLY place a secret may live (CLAUDE.md). pydantic-settings' dotenv
# source only feeds Settings fields, and an API key is not a field: the backend names its env var
# (`api_key_env`). The file is read here once per change. A secret (is_secret_name) is
# held in a private store and NEVER placed in the process environment, so no program Kestrel
# launches inherits it, and a same-named system variable (an OPENAI_API_KEY other tools use) is
# ignored unless KESTREL_USE_SYSTEM_KEYS=1; even then the key saved in Kestrel wins (D-BYOK-11).
# Any other name is configuration and goes to os.environ without overriding a real variable.
_dotenv_state: dict[str, object] = {
    "path": None, "mtime": None, "owned": set(), "secrets": {},
}
SECRET_SUFFIXES: tuple[str, ...] = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
# KESTREL_* and OLLAMA_* names are configuration read from the environment, never credentials.
CONFIG_PREFIXES: tuple[str, ...] = ("KESTREL_", "OLLAMA_")
USE_SYSTEM_KEYS_ENV = "KESTREL_USE_SYSTEM_KEYS"


def is_secret_name(name: str) -> bool:
    return name.upper().endswith(SECRET_SUFFIXES) and not name.upper().startswith(CONFIG_PREFIXES)


def use_system_keys() -> bool:
    import os

    return os.environ.get(USE_SYSTEM_KEYS_ENV, "").strip().lower() in ("1", "true", "yes")


def get_secret(name: str | None) -> str | None:
    """The secret saved in Kestrel's `.env`; the system environment only with the opt-out."""
    import os

    if not name:
        return None
    load_dotenv_into_environ()
    secrets: dict[str, str] = _dotenv_state["secrets"]  # type: ignore[assignment]
    if secrets.get(name):
        return secrets[name]
    return (os.environ.get(name) or None) if use_system_keys() else None


def secret_saved_in_kestrel(name: str | None) -> bool:
    load_dotenv_into_environ()
    return bool(name) and bool(_dotenv_state["secrets"].get(name))  # type: ignore[union-attr]


def system_secret_ignored(name: str | None) -> bool:
    """A same-named system variable exists and Kestrel is not using it."""
    import os

    return bool(name and os.environ.get(name)) and not use_system_keys()


def load_dotenv_into_environ() -> bool:
    """Load `<data home>/.env`: secrets into the private store, everything else into os.environ,
    where a variable already set by the real environment wins and is never touched; a variable
    this loader itself set is refreshed when the file changes, so rotating a key in `.env` takes
    effect without a restart. Returns True when the file was (re)read. Cheap on the hot path:
    stat only, unless the mtime moved."""
    import os

    from dotenv import dotenv_values

    path = paths.dotenv_path()
    owned: set[str] = _dotenv_state["owned"]  # type: ignore[assignment]
    try:
        mtime = path.stat().st_mtime
    except OSError:
        for key in owned:
            os.environ.pop(key, None)
        owned.clear()
        _dotenv_state["secrets"] = {}
        _dotenv_state.update(path=str(path), mtime=None)
        return False
    if _dotenv_state["path"] == str(path) and _dotenv_state["mtime"] == mtime:
        return False
    values = {k: v for k, v in dotenv_values(path).items() if v is not None}
    # Swapped in whole, so a reader on another thread never sees a half-filled store.
    _dotenv_state["secrets"] = {k: v for k, v in values.items() if is_secret_name(k) and v}
    values = {k: v for k, v in values.items() if not is_secret_name(k)}
    for key in owned - set(values):
        os.environ.pop(key, None)
    for key, value in values.items():
        if key in owned or key not in os.environ:
            os.environ[key] = value
            owned.add(key)
    owned.intersection_update(values)
    _dotenv_state.update(path=str(path), mtime=mtime)
    return True


class HostedModeError(UserFacingError, ValueError):
    """Mode "hosted" was asked for explicitly but cannot run; str(exc) is the reason."""

    code = "ONL-007"


# The tiers a hosted assignment must cover before mode "hosted" means anything: without both, a
# "hosted" run would score on local models while the page said hosted.
HOSTED_REQUIRED_TIERS: tuple[str, ...] = ("tier1", "tier2")


# The output budget a hosted tier gets when `llm.hosted_tiers.<tier>.max_tokens` is unset
# (D-LLM-1, SPEC.md 8.1). Under Hosted mode this is a floor under the prompt's own max_tokens,
# which is sized for the local models: a hosted reasoning model spends tokens thinking before it
# writes, and the local 300 (tier1) and 4000 (tier2) budgets quarantined every reply with
# finish_reason "length". A cap only bounds the bill; the provider charges what is written.
# Local tier budgets are untouched.
HOSTED_MAX_TOKENS: dict[str, int] = {
    "tier1": 1200, "trigger": 1200, "tier2": 8000, "tier3": 8000, "docsel": 4000,
}


# The one place a person confirms what is sent to an online model (D-SCORE-60): the consent
# form of the online model choice, on the setup walkthrough's Models step. Every message that
# asks for that confirmation names it with these words.
# Owner, round 2 of D-REL-41 (D-PRIV-796): the place is Settings > Online models
# (/settings/hosted/review), linked from Settings > This computer, the Models page while online is
# paused, and the provider-reads notice. Its controls carry these names.
ONLINE_CONSENT_HOW = (
    "under Settings > Online models (linked from Settings > This computer), read what is sent, "
    "then press Accept and turn on online models. To connect with an API key, tick "
    "I understand what each online step sends and press Connect"
)

HOSTED_DISCLOSURE_CHANGED = (
    "the online models disclosure changed since you accepted it (what is sent, or how much of "
    f"a description); before anything is sent online, {ONLINE_CONSENT_HOW}"
)

# The refusal the Models page and Model check show while that confirmation is missing.
ONLINE_APPROVE_FIRST = (
    f"Online models need your approval first: {ONLINE_CONSENT_HOW}. Then try again."
)


# The owner's predicates for the online switch and its tick (#230 step 3). The only reads of
# those fields outside HostedMode: defined here, beside the fields, so this module's own rules ask
# them; services/setup_state.py (the owner) imports them and every caller asks them there.
def switched_on(settings: Settings) -> bool:
    """The online switch as these settings hold it (Settings > Online models, Turn on)."""
    return bool(settings.llm.hosted_mode.enabled)


def ticked(settings: Settings) -> bool:
    """The disclosure was ticked at some point (under any wording)."""
    return bool(settings.llm.hosted_mode.acknowledged_at)


def ever_ticked(settings: Settings) -> bool:
    """The disclosure was ticked at some point, even when the tick was withdrawn since
    (`consent.clear_tick` on a changed service address leaves what it said then). It decides
    only who is owed a notice about past sends, never whether anything may be sent
    (D-PRIV-36802)."""
    return ticked(settings) or settings.llm.hosted_mode.acknowledged_terms is not None


def tick_current(settings: Settings) -> bool:
    """The disclosure is ticked, and ticked as it reads now (not under an older one)."""
    return settings.llm.hosted_mode.acknowledgement_current


def tick_stale(settings: Settings) -> bool:
    """The disclosure was ticked once, under an older wording: online sends are paused until it
    is ticked again as it reads now (D-REL-41)."""
    return ticked(settings) and not tick_current(settings)


def disclosure_reaccept_needed(settings: Settings) -> bool:
    """Online models are switched on but were accepted under an older disclosure, so online sends
    are paused until the person ticks the text as it reads now (D-REL-41, D-PRIV-795). Read from
    the stored rows the caller loaded (load_settings_with_db), never from the request."""
    return switched_on(settings) and tick_stale(settings)


def hosted_mode_problem(settings: Settings) -> str | None:
    """Why mode "hosted" cannot be used right now, or None when it can. One rule for the Settings
    switch, the CLI flags, the run queue and load-time resolution, so they never disagree."""
    if not ticked(settings):
        return f"the online models disclosure has not been accepted: {ONLINE_CONSENT_HOW}"
    if not tick_current(settings):
        return HOSTED_DISCLOSURE_CHANGED
    if not switched_on(settings):
        return "online models are turned off under Settings > This computer"
    missing = [t for t in HOSTED_REQUIRED_TIERS if t not in settings.llm.hosted_tiers]
    if missing:
        return (
            f"no online model is assigned for {' and '.join(missing)} "
            "(the Models page, Scoring steps)"
        )
    return None


def apply_mode(settings: Settings, mode: str | None = None) -> Settings:
    """Resolve the effective mode and overlay `hosted_tiers` onto `tiers` when it is "hosted".

    `mode` is an explicit request (a run, a CLI flag) and wins over `settings.llm.mode`; an
    explicit "hosted" that cannot run raises HostedModeError with the reason, while a stored
    "hosted" that cannot run falls back to local (the Settings page and doctor show the reason)
    rather than failing every settings load. The overlay is tier by tier and additive: a tier
    present in hosted_tiers takes its backend and model from there, keeping the local tier's
    other fields except max_tokens, which falls to HOSTED_MAX_TOKENS when the hosted entry sets
    none (D-LLM-1); a tier absent from hosted_tiers stays exactly as it is. `settings.llm.mode`
    is left holding the EFFECTIVE mode."""
    requested = mode if mode is not None else settings.llm.mode
    if requested not in RUN_CHOICES:
        raise ValueError(
            f"unknown run mode {requested!r}; expected one of {', '.join(RUN_CHOICES)}"
        )
    if requested in ("hosted", "both"):
        problem = hosted_mode_problem(settings)
        if problem is not None:
            if mode is not None:
                raise HostedModeError(problem)
            settings.llm.mode = "local"
            if switched_on(settings):
                settings.llm._fell_back = problem  # said, never a silent switch (D-PRIV-942)
            apply_profile_concurrency(settings)  # it runs on this computer after all
            return settings
        for tier, hosted in settings.llm.hosted_tiers.items():
            if requested == "both" and tier not in BOTH_ONLINE_TIERS:
                continue  # Both: the quick screen stays on this computer
            local = settings.llm.tiers.get(tier)
            overlay = hosted.model_dump(exclude_unset=True)
            if overlay.get("max_tokens") is None and tier in HOSTED_MAX_TOKENS:
                # The local budget is sized for a non-reasoning local model; a hosted model,
                # often a reasoning one, needs its own (D-LLM-1, SPEC.md 8.1).
                overlay["max_tokens"] = HOSTED_MAX_TOKENS[tier]
            settings.llm.tiers[tier] = (
                local.model_copy(update=overlay)
                if local is not None
                # No local entry (a user settings.yml that omits the tier): the hosted entry
                # still takes the hosted budget default, not None (the client default).
                else hosted.model_copy(update=overlay)
            )
    settings.llm.mode = requested  # type: ignore[assignment]
    t2 = settings.llm.tiers.get("tier2")
    t2_backend = settings.llm.backends.get(t2.backend) if t2 is not None else None
    if t2_backend is not None and t2_backend.external and not settings.concurrency._tier2_chosen:
        settings.concurrency.tier2 = ONLINE_TIER2_CONCURRENCY  # #92: only when nothing was chosen
    apply_profile_concurrency(settings)
    return settings


# The parsed Settings, before the run mode is resolved, kept while nothing that feeds it has
# changed (D-PERF-2). Every input is in the key: both YAML files (path, mtime_ns, size, inode, so
# an atomic replace shows, and a digest of the bytes), the KESTREL_* environment, the private URL
# secret other_service reads, and the setting-table overrides themselves (their content, so a write
# from any path, in this process or another, is seen on the next load: SPEC 4.6). Callers get a
# deep copy, so nothing they change reaches the cache.
_parsed: dict[str, Any] = {"entry": None}  # (key, Settings), swapped in whole


def _file_sig(path: Path | str | None) -> tuple[object, ...]:
    """What identifies a file's current content: mtime_ns, size and inode (an atomic replace
    shows), plus a digest of the bytes of a config file (a few KB), so an edit that keeps size and
    timestamp, or a copy that preserves the old mtime (a restore), is still seen."""
    if not path:
        return ()
    try:
        st = os.stat(path)
        digest = hashlib.blake2b(Path(path).read_bytes(), digest_size=8).hexdigest()
    except OSError:
        return ("missing", str(path))
    return (str(path), st.st_mtime_ns, st.st_size, st.st_ino, digest)


def _parse_key(path: Path | None, db_overrides: dict | None) -> str:
    import json

    from kestrel.services.other_service import cache_key

    packaged = paths.packaged_config() / "settings.yml"
    env = tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith("KESTREL_")))
    secret = cache_key()  # every own service: addresses, names, acceptances; never a key
    return json.dumps(
        [_file_sig(path), _file_sig(str(packaged)), env, secret, db_overrides or {}],
        sort_keys=True, default=repr,
    )


def load_settings(*, db_overrides: dict | None = None, mode: str | None = None) -> Settings:
    """Build Settings, applying the full precedence chain, then resolve the run mode
    (apply_mode). db_overrides is the setting-table layer (highest); never carries bootstrap
    keys. `mode` overrides the stored `llm.mode` for this Settings object only. The parse (YAML,
    environment, validation) is reused while its inputs are unchanged (D-PERF-2); the object
    returned is always the caller's own copy."""
    load_dotenv_into_environ()
    path = paths.config_file("settings.yml")
    _yaml_path["path"] = str(path) if path else None
    from kestrel.services.other_service import apply as apply_other_service

    key = _parse_key(path, db_overrides)
    entry = _parsed["entry"]
    if entry is not None and entry[0] == key:
        return apply_mode(entry[1].model_copy(deep=True), mode)
    layer = dict(db_overrides or {})
    card = layer.pop(RUN_CARD_OVERRIDE, None)
    parsed = apply_other_service(Settings(**layer))
    chosen = _chosen_counts(parsed, layer)
    parsed.concurrency._chosen = chosen
    parsed.concurrency._tier2_chosen = "tier2" in chosen
    parsed.llm.hosted_mode._run_card = dict(card) if isinstance(card, dict) else None
    _parsed["entry"] = (key, parsed.model_copy(deep=True))
    return apply_mode(parsed, mode)


def get_settings() -> Settings:
    """Re-read settings on every call (SPEC.md 4.6: a change takes effect with no restart)."""
    return load_settings()
