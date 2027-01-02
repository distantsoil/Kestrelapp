"""Bounded request decoding for the local ChatGPT plan action form."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl

from fastapi import Request

_ACTIONS = {
    "start", "different", "cancel", "disconnect", "load", "save", "check", "finish", "apply",
}


async def action_form(request: Request) -> dict[str, str]:
    from kestrel.llm import chatgpt_plan, providers

    media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media != "application/x-www-form-urlencoded":
        raise ValueError
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 512:
            raise ValueError
        body.extend(chunk)
    pairs = parse_qsl(body.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                      max_num_fields=6, errors="strict")
    form = dict(pairs)
    op = form.get("op", "")
    if len(form) != len(pairs) or op not in _ACTIONS:
        raise ValueError
    if not re.fullmatch(r"[a-f0-9]{64}", form.get("stamp", "")):
        raise ValueError
    fields = {"op", "stamp", "model", "ack", "enable", "tier"} if op == "save" else {"op", "stamp"}
    if form.keys() - fields or any(form.get(key, "on") != "on" for key in ("ack", "enable")):
        raise ValueError
    if op == "save" and not chatgpt_plan.valid_model(form.get("model")):
        raise ValueError
    if "tier" in form:
        if (request.query_params.get("steps") != "1"
                or form["tier"] not in ("all", *providers.HOSTED_TIERS)):
            raise ValueError
        if form["tier"] == "all":
            del form["tier"]
    return form
