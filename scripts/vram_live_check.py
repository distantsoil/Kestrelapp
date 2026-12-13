"""Measure what Ollama really holds in graphics memory, beside what Kestrel predicts (D-VRAM-2).

Kestrel's fit check (kestrel/llm/profiles.py check_model_fit) and the KV table in
kestrel/resources/config/models.yml are worked out from published model configurations and
Ollama's documentation, not measured. This script reads Ollama's own answer, GET /api/ps
(`size`, `size_vram` and `context_length` per loaded model, docs.ollama.com/api/ps, read
2026-12-04), and, on an NVIDIA card, `nvidia-smi` used and total memory, and prints them next to
the prediction for the same model at the same parallel count. It reads only: it loads, unloads
and changes nothing, and talks to nothing but the Ollama address given (this computer by default).

Run on the PC with the NVIDIA card (not run in the build; no model was loaded there):

  1. Parallel 1. Set OLLAMA_NUM_PARALLEL=1 (Settings > This computer, or the system environment),
     restart Ollama, then load the Tier 2 model with one short call:
         ollama run kestrel-tier2 "Say OK."
     and run:
         uv run --extra dev python scripts/vram_live_check.py
  2. Parallel 4. Set OLLAMA_NUM_PARALLEL=4, restart Ollama, repeat the call and the script.
     The KV figure should grow about four times; `context_length` should read 16384 x 4.
  3. Two runners. With Ollama still running, also call the Tier 3 model:
         ollama run kestrel-tier3 "Say OK."
     and run the script again. Two rows (kestrel-tier2 and kestrel-tier3) with their own
     `size_vram` mean the shared base weights are loaded twice (audit risk 3).
  4. Clean up: `ollama stop kestrel-tier2` and `ollama stop kestrel-tier3`, and put
     OLLAMA_NUM_PARALLEL back as it was.

Paste the printed table into the issue. Each prediction line says READ (from models.yml) or
INFERRED (from the Ollama formula), as the audit does.
"""

from __future__ import annotations

import argparse
import subprocess
import sys

import httpx

GIB = 1024**3
DEFAULT_URL = "http://127.0.0.1:11434"


# OWNER-ONLY DRAFT WORDING: the owner signs these off at the merge card (D-VRAM-3 round 10).
# What this owner-run check prints (it is not part of the app), and its --help description.
DESCRIPTION = "Measure what Ollama really holds in graphics memory, beside what Kestrel predicts."
UNKNOWN_NAME = "?"
URL_HELP = "Ollama address (default this computer)"
NO_ANSWER = "Ollama did not answer /api/ps at {url}: {error}"
NOTHING_LOADED = "Ollama has no model loaded. Load one first (see the steps at the top)."
LOADED_LINE = ("{name}: size {size:.2f} GiB, size_vram {vram:.2f} GiB, context_length {ctx}, "
               "expires_at {expires}")
NOT_DERIVED = "  not a Kestrel derived model: no prediction"
PARALLEL_SEEN = "  parallel seen {parallel} (context_length / baked num_ctx {ctx}, INFERRED)"
WEIGHTS = "  predicted weights {weights} GiB (READ models.yml model_sizes_gb)"
KV = "  predicted KV {kv} GiB at parallel {parallel} (INFERRED kv_bytes_per_token)"
TOTAL = "  predicted total {total:.2f} GiB vs measured size {size:.2f} GiB"
NO_NVIDIA = "nvidia-smi: not available"
NVIDIA = "nvidia-smi: {used:.2f} GiB used of {total:.2f} GiB"


def read_ps(url: str, timeout: float) -> list[dict]:
    """The models Ollama lists as loaded, from GET <url>/api/ps, through Kestrel's door for the
    local engine (kestrel.llm.egress): an address on the internet is refused with nothing sent,
    and a local one is asked directly, never through a proxy (D-VRAM-3 round 6)."""
    from kestrel.llm import egress

    r = egress.send_sync("GET", f"{url.rstrip('/')}/api/ps", purpose="local", timeout=timeout)
    r.raise_for_status()
    data = r.json()
    models = data.get("models", []) if isinstance(data, dict) else []
    return [m for m in models if isinstance(m, dict)]


def read_nvidia(timeout: float) -> tuple[float, float] | None:
    """(used GiB, total GiB) of the largest NVIDIA card, or None when nvidia-smi is not there."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    best: tuple[float, float] | None = None
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            continue
        used, total = int(parts[0]) / 1024, int(parts[1]) / 1024
        if best is None or total > best[1]:
            best = (used, total)
    return best


def predict(model: str, parallel: int) -> tuple[float | None, float | None, int | None]:
    """(weights GiB, KV GiB, baked num_ctx) Kestrel predicts for a derived model on the active
    (or default) profile, or Nones for a model that is not one of Kestrel's derived models."""
    from kestrel.llm import profiles

    tier = profiles._derived_tier(model)
    if tier is None:
        return None, None, None
    cat = profiles.load_catalog()
    active = profiles.load_active_profile()
    try:
        prof = cat.profile(active.profile if active else cat.default_profile)
    except KeyError:
        prof = cat.profile(cat.default_profile)
    base = prof.models.for_tier(tier)
    ctx = prof.num_ctx.for_tier(tier)
    return (cat.model_sizes_gb.get(base or ""), profiles.kv_cache_gb(cat, base, ctx, parallel), ctx)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=DESCRIPTION)
    ap.add_argument("--url", default=DEFAULT_URL, help=URL_HELP)
    ap.add_argument("--timeout", type=float, default=5.0)
    args = ap.parse_args(argv)
    try:
        loaded = read_ps(args.url, args.timeout)
    except (OSError, httpx.HTTPError, ValueError) as exc:
        print(NO_ANSWER.format(url=args.url, error=type(exc).__name__))
        return 1
    if not loaded:
        print(NOTHING_LOADED)
    for m in loaded:
        name = str(m.get("model") or m.get("name") or UNKNOWN_NAME)
        size = int(m.get("size") or 0) / GIB
        vram = int(m.get("size_vram") or 0) / GIB
        ctx_total = m.get("context_length")
        print(LOADED_LINE.format(name=name, size=size, vram=vram, ctx=ctx_total,
                                 expires=m.get("expires_at")))
        weights, _kv, ctx = predict(name, 1)
        if ctx is None:
            print(NOT_DERIVED)
            continue
        parallel = (int(ctx_total) // ctx) if isinstance(ctx_total, int) and ctx else 1
        _w, kv, _c = predict(name, max(parallel, 1))
        print(PARALLEL_SEEN.format(parallel=parallel, ctx=ctx))
        print(WEIGHTS.format(weights=weights))
        print(KV.format(kv=kv, parallel=parallel))
        if weights is not None and kv is not None:
            print(TOTAL.format(total=weights + kv, size=size))
    gpu = read_nvidia(args.timeout)
    if gpu is None:
        print(NO_NVIDIA)
    else:
        print(NVIDIA.format(used=gpu[0], total=gpu[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
