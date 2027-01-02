"""OpenCode Go wire formats. The public catalog alone proves no membership.

See https://opencode.ai/docs/console/go/ and /docs/console/api/models.
This module makes no requests. Go and the pay-as-you-go service have distinct paths.
"""

from __future__ import annotations

import re
import secrets

from kestrel import __version__
from kestrel.config import OPENCODE_GO_BASE, OPENCODE_GO_ENV

NOTICE = (
    "Kestrel checks your Go access and available models. Scoring sends the approved data "
    "and a random session ID. Model retention varies. OpenCode may charge your workspace "
    "balance after plan limits if Use balance is on."
)
HELD = "Kestrel could not verify this OpenCode Go model's privacy settings. No text was sent."
PROVIDER = "opencode-go"
KEY_ENV = OPENCODE_GO_ENV
BASE = OPENCODE_GO_BASE
USAGE = BASE + "/v1/usage"
MODELS = BASE + "/v1/models"
CHAT_BASE = BASE + "/openai/v1"
CHAT = CHAT_BASE + "/chat/completions"
USER_AGENT = f"Kestrel/{__version__}"
_SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,126}")


def valid_usage(body: object) -> bool:
    """Check the authenticated meter shape. A limit is distinct from an invalid key."""
    usage = body.get("usage") if isinstance(body, dict) else None
    return isinstance(usage, dict) and all(
        isinstance(usage.get(k), dict) and usage[k].get("status") in ("ok", "rate-limited")
        for k in ("rolling", "weekly", "monthly")
    )


def eligible(entry: object) -> bool:
    """Require explicitly non-training text chat and a stated retention policy."""
    if not isinstance(entry, dict) or entry.get("type") != "chat":
        return False
    model = entry.get("id")
    privacy = entry.get("go")
    formats = entry.get("modalities")
    return bool(
        isinstance(model, str) and _SLUG.fullmatch(model)
        and isinstance(privacy, dict) and privacy.get("training") is False
        and isinstance(privacy.get("zdr"), bool)
        and isinstance(formats, dict)
        and all(isinstance(formats.get(k), list) and "text" in formats[k]
                for k in ("input", "output"))
    )


def new_session(conversation_id: str | None = None) -> str:
    """One opaque ID per conversation, reused for a retry. Never use a role or machine ID."""
    return "ses_" + (conversation_id or secrets.token_hex(16))


def headers(key: str, session: str | None = None) -> dict[str, str]:
    """Only the credential and client identity for reads. Chat also needs a session."""
    if not re.fullmatch(r"oc_sk_[A-Za-z0-9._~+/=-]{8,512}", key):
        raise ValueError("Check the OpenCode Go key.")
    out = {"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT}
    if session is not None:
        if not re.fullmatch(r"ses_[0-9a-f]{32}", session):
            raise ValueError("Invalid OpenCode Go session.")
        out["x-opencode-session"] = session
    return out
