"""Configurable, deterministic USD-style model pricing.

Prices are supplied by the operator. The package ships no implied live prices
and refuses to guess a cost for a model it does not know.
"""

from __future__ import annotations

import fnmatch
import tomllib
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Mapping

from .models import LensValidationError

_MILLION = Decimal(1_000_000)
_QUANTUM = Decimal("0.000000000001")


def _rate(value: Any, name: str, *, required: bool = False) -> Decimal | None:
    if value is None:
        if required:
            raise LensValidationError(f"price for {name} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise LensValidationError(f"price for {name} must be a non-negative number")
    try:
        rate = Decimal(str(value))
    except Exception as exc:
        raise LensValidationError(f"price for {name} must be a non-negative number") from exc
    if not rate.is_finite() or rate < 0:
        raise LensValidationError(f"price for {name} must be a non-negative number")
    return rate


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """Rates in currency units per million tokens."""

    pattern: str
    input: Decimal
    output: Decimal
    cache_read: Decimal | None = None
    cache_write: Decimal | None = None

    def effective_cache_read(self) -> Decimal:
        return self.input if self.cache_read is None else self.cache_read

    def effective_cache_write(self) -> Decimal:
        return self.input if self.cache_write is None else self.cache_write

    def breakdown(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> dict[str, Decimal]:
        """Cost each canonical bucket.

        ``reasoning_tokens`` is a subset of ``output_tokens`` and is not charged
        twice. ``input_tokens`` is uncached input; cache reads/writes are
        separate canonical buckets.
        """

        return {
            "input": (Decimal(input_tokens) * self.input) / _MILLION,
            "output": (Decimal(output_tokens) * self.output) / _MILLION,
            "cache_read": (Decimal(cache_read_tokens) * self.effective_cache_read())
            / _MILLION,
            "cache_write": (Decimal(cache_write_tokens) * self.effective_cache_write())
            / _MILLION,
        }

    def cost(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> Decimal:
        parts = self.breakdown(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )
        return sum(parts.values(), Decimal(0))


@dataclass(frozen=True, slots=True)
class PriceQuote:
    cost: Decimal
    currency: str
    source: str
    matched_pattern: str

    @property
    def cost_float(self) -> float:
        return float(self.cost.quantize(_QUANTUM, rounding=ROUND_HALF_UP))


class PriceTable:
    """Exact model names or shell-style patterns (longest pattern wins)."""

    def __init__(
        self,
        models: Mapping[str, ModelPrice] | None = None,
        *,
        currency: str = "USD",
        source: str = "table",
    ) -> None:
        self._models = dict(models or {})
        self.currency = currency
        self.source = source

    @property
    def patterns(self) -> list[str]:
        return sorted(self._models)

    def match(self, model: str) -> ModelPrice | None:
        if model in self._models:
            return self._models[model]
        candidates: list[tuple[int, str]] = []
        for pattern in self._models:
            if any(ch in pattern for ch in "*?[") and fnmatch.fnmatchcase(model, pattern):
                literal = pattern.replace("*", "").replace("?", "").replace("[", "").replace("]", "")
                candidates.append((len(literal), pattern))
        if not candidates:
            return None
        _, selected = max(candidates)
        return self._models[selected]

    def quote(
        self,
        model: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> PriceQuote | None:
        price = self.match(model)
        if price is None:
            return None
        cost = price.cost(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )
        return PriceQuote(
            cost=cost.quantize(_QUANTUM, rounding=ROUND_HALF_UP),
            currency=self.currency,
            source=f"{self.source}:{price.pattern}",
            matched_pattern=price.pattern,
        )

    def input_rate(self, model: str) -> Decimal | None:
        price = self.match(model)
        return None if price is None else price.input

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, source: str = "table") -> "PriceTable":
        models_raw = raw.get("models", raw)
        if not isinstance(models_raw, Mapping):
            raise LensValidationError("prices file must contain a [models] table")
        currency = str(raw.get("currency", "USD")) if isinstance(raw.get("currency", "USD"), str) else "USD"
        # Support both [[model]]-less [models."name"] and a flat top-level map.
        if "models" in raw and isinstance(raw["models"], Mapping):
            models_raw = raw["models"]
        models: dict[str, ModelPrice] = {}
        for pattern, values in models_raw.items():
            if pattern in {"currency", "source", "updated_at", "note"}:
                continue
            if not isinstance(values, Mapping):
                raise LensValidationError(f"price entry {pattern!r} must be a table")
            price = ModelPrice(
                pattern=str(pattern),
                input=_rate(values.get("input"), "input", required=True),  # type: ignore[arg-type]
                output=_rate(values.get("output"), "output", required=True),  # type: ignore[arg-type]
                cache_read=_rate(values.get("cache_read"), "cache_read"),
                cache_write=_rate(values.get("cache_write"), "cache_write"),
            )
            models[str(pattern)] = price
        return cls(models, currency=currency, source=source)

    @classmethod
    def from_toml(cls, path: str | Path) -> "PriceTable":
        price_path = Path(path).expanduser()
        try:
            raw = tomllib.loads(price_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise LensValidationError(f"price file not found: {price_path}") from exc
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise LensValidationError(f"cannot read price file {price_path}: {exc}") from exc
        return cls.from_mapping(raw, source=f"table:{price_path.name}")


EMPTY_PRICE_TABLE = PriceTable()

