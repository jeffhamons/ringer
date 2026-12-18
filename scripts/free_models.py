#!/usr/bin/env python3
"""List free and cheap OpenRouter models, ready to paste into a Ringer manifest.

A thin view over ``./ringer.py catalog``: it uses ringer.py's own catalog
fetch and parsing, so "free" means exactly what ``catalog --free`` means
(prompt and completion price both 0, or an ID ending in ``:free``). What it
adds is a tool-calling column, ``--max-price`` for the cheapest paid models,
and rows printed as ``"model": "openrouter/<id>"`` for the ``opencode`` engine.

It reads OpenRouter's public model list (GET https://openrouter.ai/api/v1/models),
which needs no API key and spends no tokens, and writes nothing to disk.

``--max-price USD`` lists paid models whose input AND output prices are both at
or under USD per 1M tokens, cheapest first. Paid models with variable (-1) or
missing prices are skipped.

PRIVACY: free OpenRouter models often log or train on prompts. Use them only for
public or synthetic tasks, never for specs that hold customer, deal or other
private data.

Usage:
    python3 scripts/free_models.py [--max-price USD] [--tools-only] [--json]
    python3 scripts/free_models.py --input saved-models.json   # offline
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ringer  # noqa: E402

PRIVACY_WARNING = (
    "Privacy: free OpenRouter models often log or train on prompts. Use them only for "
    "public or synthetic tasks, never for specs holding customer, deal or private data."
)
_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class ModelInfo:
    id: str
    context_length: int | None
    input_per_m: Decimal | None  # None = variable or unknown price
    output_per_m: Decimal | None
    tools: bool
    free: bool

    @property
    def ringer_model(self) -> str:
        return f"openrouter/{self.id}"

    def as_json(self) -> dict[str, Any]:
        return {
            "model": self.ringer_model,
            "id": self.id,
            "free": self.free,
            "context_length": self.context_length,
            "input_usd_per_1m": None if self.input_per_m is None else float(self.input_per_m),
            "output_usd_per_1m": None if self.output_per_m is None else float(self.output_per_m),
            "tools": self.tools,
        }


def parse_models(payload: Any) -> list[ModelInfo]:
    """Parse an /api/v1/models response with ringer.py's catalog parser."""
    if not isinstance(payload, dict):
        raise ValueError("expected a JSON object with a 'data' list of models")
    catalog = ringer.normalize_catalog_payload(payload, fetched_at="")
    tools_by_id = {
        str(entry.get("id", "")).strip(): "tools" in (entry.get("supported_parameters") or [])
        for entry in payload["data"]
        if isinstance(entry, dict) and isinstance(entry.get("supported_parameters") or [], list)
    }
    models: list[ModelInfo] = []
    for m in catalog:
        if m["variable_pricing"] and not m["free"]:
            continue
        prompt = None if m["variable_pricing"] else ringer.catalog_decimal_or_none(m["pricing"].get("prompt"))
        completion = None if m["variable_pricing"] else ringer.catalog_decimal_or_none(m["pricing"].get("completion"))
        models.append(
            ModelInfo(
                id=m["id"],
                context_length=m["context_length"] or None,
                input_per_m=None if prompt is None else prompt * _MILLION,
                output_per_m=None if completion is None else completion * _MILLION,
                tools=tools_by_id.get(m["id"], False),
                free=m["free"],
            )
        )
    return models


def select(
    models: list[ModelInfo], *, max_price: Decimal | None, tools_only: bool = False
) -> tuple[list[ModelInfo], list[ModelInfo]]:
    """Return (free models by ID, paid models at or under max_price, cheapest first)."""
    pool = [m for m in models if m.tools or not tools_only]
    free = sorted((m for m in pool if m.free), key=lambda m: m.id)
    paid: list[ModelInfo] = []
    if max_price is not None:
        paid = sorted(
            (
                m
                for m in pool
                if not m.free
                and m.input_per_m is not None
                and m.output_per_m is not None
                and m.input_per_m <= max_price
                and m.output_per_m <= max_price
            ),
            key=lambda m: (m.input_per_m + m.output_per_m, m.id),
        )
    return free, paid


def _price(value: Decimal | None) -> str:
    return "     var" if value is None else f"{float(value):>8.3f}"


def _row(m: ModelInfo) -> str:
    ctx = f"{m.context_length:,}" if m.context_length else "?"
    tools = "tools" if m.tools else "no-tools"
    model = f'"model": "{m.ringer_model}"'
    return f"  {model:<70} ctx {ctx:>10}  in ${_price(m.input_per_m)}/M  out ${_price(m.output_per_m)}/M  {tools}"


def render_text(free: list[ModelInfo], paid: list[ModelInfo], max_price: Decimal | None) -> str:
    lines = [f"Free models ({len(free)}):"]
    lines += [_row(m) for m in free] or ["  (none)"]
    if max_price is not None:
        lines.append("")
        lines.append(f"Cheapest paid models at or under ${max_price}/M input and output ({len(paid)}):")
        lines += [_row(m) for m in paid] or ["  (none)"]
    lines.append("")
    lines.append(PRIVACY_WARNING)
    return "\n".join(lines)


def _usd(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError("must be a non-negative number")
    return value


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="List free and cheap OpenRouter models for Ringer manifests.")
    ap.add_argument("--max-price", type=_usd, default=None, metavar="USD",
                    help="also list paid models whose input and output prices are both <= USD per 1M tokens")
    ap.add_argument("--tools-only", action="store_true", help="only models that advertise tool calling")
    ap.add_argument("--json", action="store_true", help="machine-readable output (a JSON list)")
    ap.add_argument("--input", metavar="FILE", help="read a saved /api/v1/models response instead of fetching")
    args = ap.parse_args(argv)

    try:
        payload = ringer.fetch_catalog_payload(args.input or ringer.DEFAULT_CATALOG_SOURCE)
        models = parse_models(payload)
    except (OSError, ValueError, ArithmeticError) as exc:  # ArithmeticError: Decimal("NaN") compares
        print(f"free_models: could not read the model list: {exc}", file=sys.stderr)
        return 1

    free, paid = select(models, max_price=args.max_price, tools_only=args.tools_only)
    if args.json:
        print(json.dumps([m.as_json() for m in free + paid], indent=2))
        print(PRIVACY_WARNING, file=sys.stderr)
    else:
        print(render_text(free, paid, args.max_price))
    return 0


if __name__ == "__main__":
    sys.exit(main())
