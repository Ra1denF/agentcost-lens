"""Deterministic local token counting.

The default backend is a small, dependency-free calibrated heuristic. It never
calls a network or a model and every count derived from it is labelled as an
estimate. An optional tiktoken backend can be enabled explicitly by the
operator. The uncalibrated v1 heuristic remains available for reproduction.
"""

from __future__ import annotations

import json
import math
import os
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class TokenCounter(Protocol):
    name: str

    def count_text(self, text: str) -> int: ...

    def count_json(self, value: Any) -> int: ...


def compact_json(value: Any) -> str:
    """Canonical compact JSON used for deterministic size accounting."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3040 <= code <= 0x30FF  # kana
        or 0xAC00 <= code <= 0xD7AF  # hangul
        or 0x20000 <= code <= 0x2FA1F
    )


class HeuristicTokenizer:
    """Offline, calibrated BPE approximation (``heuristic-v2``).

    ``heuristic-v1`` counted every punctuation mark as a full token and every
    short word as a full token. A calibration against an independently
    available 32K byte-level BPE tokenizer showed that v1 over-estimated
    English prose by ~42% and compact tool schemas by ~75%. v2 groups
    punctuation and word pieces closer to BPE behaviour:

    - word runs count as ``(len + 2) // 5`` (at least 1);
    - digit runs count as ``ceil(len / 3)``;
    - runs of punctuation/symbols count as ``ceil(len / 3)``;
    - CJK characters and newlines/tabs count as one each; other whitespace is
      absorbed.

    This is still a deterministic *estimate*, not a real model tokenizer and
    not a vendor-specific guarantee. Provider usage is always preferred; an
    explicit tiktoken/custom tokenizer should be used when exact counts matter.
    """

    name = "heuristic-v2"

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        if not isinstance(text, str):
            text = str(text)
        units = 0.0
        i = 0
        length = len(text)
        while i < length:
            ch = text[i]
            if ch.isspace():
                if ch in "\n\r\t":
                    units += 1
                    i += 1
                else:
                    while i < length and text[i].isspace() and text[i] not in "\n\r\t":
                        i += 1
                continue
            if _is_cjk(ch):
                units += 1
                i += 1
                continue
            if ch.isalnum():
                end = i + 1
                while end < length and text[end].isalnum() and not _is_cjk(text[end]):
                    end += 1
                # Split letter and digit runs: BPE vocabularies commonly merge
                # digits in small groups, while letters behave like word pieces.
                pos = i
                while pos < end:
                    is_digit = text[pos].isdigit()
                    stop = pos + 1
                    while stop < end and text[stop].isdigit() == is_digit:
                        stop += 1
                    run_len = stop - pos
                    if is_digit:
                        units += max(1, math.ceil(run_len / 3))
                    else:
                        units += max(1, (run_len + 2) // 5)
                    pos = stop
                i = end
                continue
            # Consecutive punctuation/symbols usually merge into a few BPE
            # tokens (quotes + braces, operators, Markdown markers), not one per
            # character. Group them and charge roughly one per three characters.
            end = i + 1
            while (
                end < length
                and not text[end].isspace()
                and not text[end].isalnum()
                and not _is_cjk(text[end])
            ):
                end += 1
            units += math.ceil((end - i) / 3)
            i = end
        return max(1, int(round(units))) if text else 0

    def count_json(self, value: Any) -> int:
        if isinstance(value, str):
            return self.count_text(value)
        return self.count_text(compact_json(value))


class LegacyHeuristicTokenizerV1:
    """Original uncalibrated heuristic, retained for reproducing old records.

    Select explicitly with ``AGENTCOST_LENS_TOKENIZER=heuristic-v1``. It is
    known to over-estimate English and JSON tool schemas substantially.
    """

    name = "heuristic-v1"

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        if not isinstance(text, str):
            text = str(text)
        units = 0.0
        i = 0
        length = len(text)
        while i < length:
            ch = text[i]
            if ch.isspace():
                if ch in "\n\r\t":
                    units += 1
                    i += 1
                else:
                    while i < length and text[i].isspace() and text[i] not in "\n\r\t":
                        i += 1
                continue
            if _is_cjk(ch):
                units += 1
                i += 1
                continue
            if ch.isalnum():
                start = i
                while i < length and text[i].isalnum() and not _is_cjk(text[i]):
                    i += 1
                units += max(1, math.ceil((i - start) / 4))
                continue
            units += 1
            i += 1
        return max(1, int(round(units))) if text else 0

    def count_json(self, value: Any) -> int:
        if isinstance(value, str):
            return self.count_text(value)
        return self.count_text(compact_json(value))


class TiktokenTokenizer:
    """Optional tiktoken backend.

    tiktoken may download its BPE vocabulary on first use when it is not in the
    local cache. It is therefore never selected automatically: the operator
    must explicitly set ``AGENTCOST_LENS_TOKENIZER=tiktoken``. If the encoding
    cannot be loaded locally/at all, the heuristic backend is used instead.
    """

    name = "tiktoken"

    def __init__(self, encoding: str = "cl100k_base", *, allow_download: bool = False) -> None:
        import tiktoken  # type: ignore[import-not-found]

        if not allow_download and not os.environ.get("TIKTOKEN_CACHE_DIR"):
            raise RuntimeError(
                "tiktoken requires a local cache (TIKTOKEN_CACHE_DIR) unless download is allowed"
            )
        self._encoding_name = encoding
        try:
            self._encoding = tiktoken.get_encoding(encoding)
        except Exception as exc:  # pragma: no cover - depends on optional install/cache
            raise RuntimeError(f"cannot load tiktoken encoding {encoding}: {exc}") from exc
        self.name = f"tiktoken:{encoding}"

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        return len(self._encoding.encode(text, disallowed_special=()))

    def count_json(self, value: Any) -> int:
        if isinstance(value, str):
            return self.count_text(value)
        return self.count_text(compact_json(value))


def get_tokenizer(backend: str | None = None, *, encoding: str = "cl100k_base") -> TokenCounter:
    """Resolve the tokenizer backend without silently downloading anything."""

    selected = (backend or os.environ.get("AGENTCOST_LENS_TOKENIZER") or "heuristic").strip().lower()
    if selected in ("heuristic-v1", "legacy", "heuristic-legacy"):
        return LegacyHeuristicTokenizerV1()
    if selected in ("heuristic", "heuristic-v2", "v2", "estimate", "auto"):
        return HeuristicTokenizer()
    if selected in ("tiktoken", "tiktoken:cl100k_base", "cl100k_base", "o200k_base"):
        if ":" in selected:
            encoding = selected.split(":", 1)[1]
        elif selected in ("cl100k_base", "o200k_base"):
            encoding = selected
        allow_download = os.environ.get("AGENTCOST_LENS_TIKTOKEN_DOWNLOAD", "").lower() in {
            "1",
            "true",
            "yes",
        }
        try:
            return TiktokenTokenizer(encoding, allow_download=allow_download)
        except Exception:
            return HeuristicTokenizer()
    return HeuristicTokenizer()
