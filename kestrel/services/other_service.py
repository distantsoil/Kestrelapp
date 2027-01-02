"""The person's own online services: private address, key, name and acceptance for each (issue
321), with the existing hosted client and consent. The first one is "Other service"."""

from __future__ import annotations

import base64
import binascii
import contextlib
import ipaddress
import re
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, field_validator

from kestrel.config import BackendConfig
from kestrel.llm.consent import normal_address

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from kestrel.config import Settings

URL_ENV = "OTHER_SERVICE_URL_SECRET"
KEY_ENV = "OTHER_SERVICE_API_KEY"
BACKEND = "other"
PRESET = {
    "backend": BACKEND,
    "label": "Other service",
    "key_prefix": "",
    "console": "/settings#computer",
    "privacy": "/settings#computer",
}

# ----------------------------------------------------------------- the store (D-UI-32101)
# Every entry of a service lives in the private key store under one stem: "OTHER_SERVICE_" for
# the first service (backend `other`, the names an old install already holds) and
# "OTHER_SERVICE_<ID>_" for each further one (backend `other_<id>`, six hex characters).
SERVICE_ID = re.compile(r"^other(?:_[0-9a-f]{6})?$")
_ENTRY = re.compile(
    r"^OTHER_SERVICE_(?:([0-9A-F]{6})_)?(URL_SECRET|API_KEY|NAME_SECRET|ACCEPTED_SECRET)$")
NEW = "new"
NAME_MAX = 40
REMOVED_LABEL = "A removed service"
ADDRESS_CHANGED = ("The service address changed since this page was opened. Read it again, "
                   "then try again. Nothing was sent or saved.")


@dataclass(frozen=True)
class Service:
    id: str  # the backend name
    name: str
    address: str  # in its one form; "" when the entry is missing
    has_key: bool
    accepted: bool


def is_service(backend_id: object) -> bool:
    return isinstance(backend_id, str) and bool(SERVICE_ID.match(backend_id))


def _stem(backend_id: str) -> str:
    return "OTHER_SERVICE_" + (backend_id[6:].upper() + "_" if backend_id != BACKEND else "")


def key_env(backend_id: str) -> str:
    return _stem(backend_id) + "API_KEY"


def _store() -> dict[str, str]:
    """The private store only: never YAML, a setting row or a system variable."""
    from kestrel.config import _dotenv_state, load_dotenv_into_environ

    load_dotenv_into_environ()
    return _dotenv_state["secrets"]  # type: ignore[return-value]


def _name(store: dict[str, str], backend_id: str) -> str:
    raw = store.get(_stem(backend_id) + "NAME_SECRET", "")
    try:
        name = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except (binascii.Error, ValueError):
        name = ""
    return name or PRESET["label"]


def services(store: dict[str, str] | None = None) -> list[Service]:
    """Every service with ANY entry in the store, the first service first, then by name: a save
    or a remove that stopped part way still shows, so it can be removed."""
    store = _store() if store is None else store
    ids = {"other_" + m[1].lower() if m[1] else BACKEND
           for m in map(_ENTRY.match, store) if m}
    out = []
    for sid in ids:
        stem = _stem(sid)
        # One form of an address everywhere (consent.normal_address): what is listed, what
        # the backend is built from, and what the duplicate check and the acceptance compare.
        address = normal_address(store.get(stem + "URL_SECRET", ""))
        accepted = normal_address(store.get(stem + "ACCEPTED_SECRET"))
        out.append(Service(
            sid, _name(store, sid), address, bool(store.get(stem + "API_KEY")),
            bool(address) and accepted == address,
        ))
    return sorted(out, key=lambda s: (s.id != BACKEND, s.name.casefold(), s.id))


def label(backend_id: object, *, address: bool = False) -> str | None:
    """The person's name for the service `backend_id`, with its address when `address` (a text
    that asks before sending names both). None when it is not a service of the person's own.
    Never the id: that is ours, not the person's."""
    if not is_service(backend_id):
        return None
    found = next((s for s in services() if s.id == backend_id), None)
    if found is None:
        return PRESET["label"] if backend_id == BACKEND else REMOVED_LABEL
    return f"{found.name} ({found.address})" if address and found.address else found.name


def backend_label(name: str | None, *, address: bool = False) -> str:
    """What a page calls the backend `name`, decided in this one place: a shipped provider by
    its label, a service of the person's own by the name the person gave it (with its address
    when `address`, for a text that asks before sending), anything else by `name` itself."""
    from kestrel.llm import providers as prov

    if name and re.fullmatch(r"chatgpt_[0-9a-f]{24}", name):
        return "ChatGPT plan"
    if name and re.fullmatch(r"claude-plan-[0-9a-f]{24}", name):
        return "Claude plan"
    shipped = next(
        (str(p["label"]) for p in prov.PRESETS.values() if p["backend"] == name), None)
    return shipped or label(name, address=address) or name or ""


def used_backend(settings: Settings) -> str | None:
    """The online backend the Full review uses (in Both, the one saved for it online), for a
    page that names the online model in use: never merely the first one there is."""
    external = {name for name, b in settings.llm.backends.items() if b.external}
    steps = (settings.llm.tiers.get("tier2"), settings.llm.hosted_tiers.get("tier2"))
    return next((t.backend for t in steps if t is not None and t.backend in external), None)


def key_env_names() -> set[str]:
    """The key name of every saved service (and the first one's, saved or not), for D-SEC-11."""
    return {KEY_ENV} | {key_env(s.id) for s in services()}


def cache_key() -> list[tuple[str, str]]:
    """What the parsed settings depend on here: every entry but the keys' values."""
    return sorted((k, "" if k.endswith("API_KEY") else v)
                  for k, v in _store().items() if _ENTRY.match(k))


def presets(settings: Settings) -> dict[str, dict[str, str]]:
    """One provider entry per own-service backend in `settings`, labelled with its name."""
    names = {s.id: s.name for s in services()}
    return {
        b: {**PRESET, "backend": b,
            "label": names.get(b) or (PRESET["label"] if b == BACKEND else REMOVED_LABEL)}
        for b in settings.llm.backends if is_service(b)
    }


class Connection(BaseModel):
    base_url: str = Field(repr=False)
    api_key: str = Field(default="", repr=False)

    @field_validator("base_url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if (
            "${" in value
            or not value
            or any(c.isspace() or c in "\\\"'" or ord(c) < 32 for c in value)
        ):
            raise ValueError("Enter a service address without spaces or quotes.")
        try:
            url = urlsplit(value)
            host = url.hostname
            port = url.port
        except ValueError:
            raise ValueError("Enter a valid service address.") from None
        if (
            not host
            or url.username is not None
            or url.password is not None
            or "?" in value
            or "#" in value
            or (port is not None and port == 0)
        ):
            raise ValueError("Use a service address without a login, query or fragment.")
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host.lower() == "localhost"
        if url.scheme != "https" and not (url.scheme == "http" and loopback):
            raise ValueError("Use HTTPS. HTTP is allowed only on this computer.")
        try:
            return normal_address(str(httpx.URL(value)))
        except httpx.InvalidURL:
            raise ValueError("Enter a valid service address.") from None

    @field_validator("api_key")
    @classmethod
    def valid_key(cls, value: str) -> str:
        if (
            any(c in value for c in "\r\n")
            or "${" in value
            or any(c.isspace() or ord(c) < 32 or c in "\\\"'" for c in value.strip())
        ):
            raise ValueError("Enter a key without spaces, quotes or control characters.")
        return value.strip()

    def backend(self, key_name: str = KEY_ENV) -> BackendConfig:
        return BackendConfig(
            base_url=self.base_url,
            api_key=self.api_key or None,
            api_key_env=key_name,
            external=True,
            provider="generic",
            protocol="chat_completions",
            # Nothing about thinking is sent: whether a service accepts either switch is not
            # verified here, like the four shipped online backends (D-LLM-991).
            thinking_control="none",
        )


def apply(settings: Settings) -> Settings:
    """Read only the private .env store, never a YAML/DB URL or a system variable. One backend
    per service, built from that service's own address and key name (D-UI-32101)."""
    from kestrel.config import _dotenv_state

    store: dict[str, str] = _dotenv_state["secrets"]  # type: ignore[assignment]
    wanted = {s.id: s for s in services(store)}
    named = {
        t.backend
        for t in (*settings.llm.tiers.values(), *settings.llm.hosted_tiers.values())
        if is_service(t.backend)
    }
    existing = {name for name in settings.llm.backends if is_service(name)}
    saved = {name for name, s in wanted.items() if s.address}
    for name in sorted(existing | named | saved):
        settings.llm.backends.pop(name, None)
        # A removed or damaged entry holds sends instead of falling back to a previously
        # configured URL or to another service: the stand-in has no address.
        backend = BackendConfig(external=True, api_key_env=key_env(name), thinking_control="none")
        value = wanted[name].address if name in wanted else ""
        if value:
            from kestrel.private_logging import install

            install()
            from pydantic import ValidationError

            try:
                backend = Connection(base_url=value).backend(key_env(name))
            except ValidationError:
                pass
        settings.llm.backends[name] = backend
    return settings


def _name_problem(name: str, target: str | None, saved: list[Service]) -> str | None:
    from kestrel.llm import providers as prov

    if len(name) > NAME_MAX or any(ord(c) < 32 or ord(c) == 127 for c in name):
        return f"Use a name of up to {NAME_MAX} characters, on one line."
    fold = name.casefold()
    shipped = set(prov.PRESETS) | {p["label"].split(" (")[0].casefold()
                                   for p in prov.PRESETS.values()}
    if fold in shipped:
        return "Kestrel already has a service with this name. Choose another name."
    if any(s.id != target and s.name.casefold() == fold for s in saved):
        return "You already have a service with this name. Choose another name."
    return None


def _steps_on(settings: Settings, backend_id: str) -> list[str]:
    from kestrel.services.hosted_connect import tier_label

    tiers = {**settings.llm.hosted_tiers, **settings.llm.tiers}
    return [tier_label(t) for t, cfg in tiers.items() if cfg.backend == backend_id]


def remove(service: str, settings: Settings) -> dict:
    """Remove one service: its acceptance first, then its key, then its address and name, so a
    stop part way leaves nothing that can be sent and a service that is still listed with its
    Remove button (D-UI-32104). The steps that used it keep their rows and are refused; none
    is moved to another service."""
    from kestrel.llm import consent
    from kestrel.services import hosted_models

    found = next((s for s in services() if s.id == service), None)
    if found is None:
        return {"ok": False, "text": "Choose a service first."}
    stem = _stem(service)
    try:
        consent.withdraw_service(key_env(service))
        for entry in ("API_KEY", "URL_SECRET", "NAME_SECRET"):
            consent.remove_key(stem + entry)
    except (ValueError, OSError):
        return {"ok": False, "name": found.name,
                "text": f"{found.name} was not removed. Press Remove again."}
    hosted_models.clear_cache()
    steps = _steps_on(settings, service)
    tail = (f" These steps used it and send nothing until you choose another model for them on "
            f"Models: {', '.join(steps)}." if steps else "")
    return {"ok": True, "name": found.name, "text": f"Removed {found.name}.{tail}"}


async def key_action(
    op: str, base_url: str, api_key: str, session: AsyncSession, settings: Settings,
    *, service: str = BACKEND, name: str = "", edit: bool = True,
) -> dict:
    """Test writes nothing. Save stores the values privately; no model sends or consent. A key
    is only tested against, and kept for, the address it was entered for (D-UI-32103). With
    `edit` false (the Models page, which has no address field) `base_url` is the address the
    page showed: when it is not the saved one now, nothing is tested or saved. Save and Remove
    take the lock Connect writes under, and read what is saved inside it, so two changes at one
    moment happen one after the other (D-UI-37605)."""
    from pydantic import ValidationError

    from kestrel.llm import consent
    from kestrel.llm import providers as prov
    from kestrel.services import hosted_models

    writes_now = op in ("save", "remove")  # a test asks the service and writes nothing
    async with hosted_models.STATE_LOCK if writes_now else contextlib.nullcontext():
        if op == "remove":
            return remove(service, settings)
        saved = services()
        found = next((s for s in saved if s.id == service), None)
        if service != NEW and found is None and service != BACKEND:
            return {"ok": False, "text": "Choose a service first."}
        target = None if service == NEW else service
        try:
            candidate = Connection(base_url=base_url, api_key=api_key)
        except ValidationError as exc:
            # ValidationError itself contains input values. Only our authored reason is safe.
            return {
                "ok": False,
                "text": str(exc.errors(include_input=False)[0]["msg"]).removeprefix(
                    "Value error, "),
            }
        old_address = found.address if found else ""
        changed = old_address != candidate.base_url
        if changed and not edit:
            return {"ok": False, "text": ADDRESS_CHANGED}
        if not candidate.api_key and (changed or not (found and found.has_key)):
            return {"ok": False, "text": "Enter the key again for this address."
                    if old_address and changed else "Paste your service key first."}
        twin = next((s for s in saved if s.id != target and s.address == candidate.base_url), None)
        if twin is not None:
            return {"ok": False,
                    "text": f"You already have a service at this address: {twin.name}."}
        if op == "test":
            from kestrel.private_logging import private_values

            key_name = key_env(target) if target else KEY_ENV
            with private_values(candidate.base_url, candidate.api_key):
                status = await prov.verify_key(candidate.backend(key_name), purpose="key_check")
            return {
                "ok": status.ok,
                "text": "The connection works. Press Save to keep it."
                if status.ok
                else "The connection failed. Check the address and key and try again.",
            }
        if op != "save":
            return {"ok": False, "text": "Choose Test connection or Save."}
        label = name.strip() or (found.name if found else PRESET["label"])
        problem = _name_problem(label, target, saved)
        if problem:
            return {"ok": False, "text": problem}
        if target is None:
            taken = {s.id for s in saved}
            target = next(t for t in iter(lambda: "other_" + secrets.token_hex(3), None)
                          if t not in taken)
        key_name, stem = key_env(target), _stem(target)
        old = settings.llm.backends.get(target)
        # Hold existing assignments before changing their destination, including on a partial write.
        # `settings` was read before the lock, so what is saved now is asked as well.
        if old and (changed or old.base_url != candidate.base_url):
            await consent.clear_tick(session)
            await session.commit()
        writes = [(key_name, candidate.api_key)] if candidate.api_key else []
        address = (stem + "URL_SECRET", candidate.base_url)
        try:
            if changed and found:
                # The acceptance and the key belong to the old address: both go before the new
                # address is written, so no stop in between pairs a key with another address.
                consent.withdraw_service(key_name)
                consent.remove_key(key_name)
                writes.insert(0, address)
            else:
                writes.append(address)  # a first save: the key, then the address, as before
            if label != PRESET["label"] or stem + "NAME_SECRET" in _store():
                writes.append((stem + "NAME_SECRET", base64.urlsafe_b64encode(
                    label.encode("utf-8")).decode("ascii").rstrip("=")))
            for entry, value in writes:
                if entry == key_name:
                    consent.save_key(entry, value)
                else:
                    prov.write_secret(entry, value)
        except (ValueError, OSError):
            return {"ok": False, "id": target, "text": "The connection was not saved. Try again."}
        hosted_models.clear_cache()
        return {
            "ok": True,
            "id": target,
            "text": "Service address and key saved. Choose models and approve "
            "what is sent on Models before using this service.",
        }
