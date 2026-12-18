#!/usr/bin/env python3
"""Reproducible accuracy probe for AgentCost Lens token estimation.

Compares heuristic-v1 (legacy), heuristic-v2 (default) and optionally exact
provider usage accounting against an independent local byte-level BPE
tokenizer.json. No tokenizer vocabulary is shipped with AgentCost Lens; pass
one explicitly or let the script look in local development-tool directories.

Usage (from the repository root):

    $env:PYTHONPATH = "src"    # PowerShell; use PYTHONPATH=src on bash
    python scripts/verify_accuracy.py --reference-tokenizer PATH/TO/tokenizer.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agentcost_lens.attribution import analyze_request, estimate_output_tokens  # noqa: E402
from agentcost_lens.db import Database  # noqa: E402
from agentcost_lens.importers import import_jsonl  # noqa: E402
from agentcost_lens.models import LLMRequest, LLMResponse  # noqa: E402
from agentcost_lens.pricing import PriceTable  # noqa: E402
from agentcost_lens.tokens import (  # noqa: E402
    HeuristicTokenizer,
    LegacyHeuristicTokenizerV1,
    compact_json,
)

DEFAULT_REFERENCE_CANDIDATES = (
    Path(os.environ.get("AGENTCOST_LENS_REFERENCE_TOKENIZER", "")),
    Path(os.environ["USERPROFILE"])
    / ".vscode/extensions/marscode.marscode-extension-1.7.8/resource/aiserver/resources/tokenizer/codeds/tokenizer.json"
    if "USERPROFILE" in os.environ
    else Path(),
)


def _bytes_to_unicode() -> dict[int, str]:
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = bs[:]
    n = 0
    for value in range(256):
        if value not in bs:
            bs.append(value)
            cs.append(256 + n)
            n += 1
    return dict(zip(bs, [chr(c) for c in cs]))


class ReferenceBPETokenizer:
    """Dependency-free byte-level BPE for HuggingFace tokenizer.json files.

    Implements the Sequence(Split newline, Split letters, Split punctuation,
    Split CJK, Digits(individual), ByteLevel) layout used by the verified
    local DeepSeek-Coder-family 32K tokenizer. It is intentionally scoped to
    verification, not used at runtime by AgentCost Lens.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        raw = self.path.read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw.decode("utf-8"))
        model = data.get("model", {})
        if model.get("type") != "BPE":
            raise ValueError("reference tokenizer must be a BPE tokenizer.json")
        self.vocab_size = len(model.get("vocab", {}))
        self.merges_count = len(model.get("merges", []))
        self.ranks = {tuple(merge.split(" ")): index for index, merge in enumerate(model["merges"])}
        self.byte_encoder = _bytes_to_unicode()
        self.added = sorted((item["content"] for item in data.get("added_tokens", [])), key=len, reverse=True)
        self.newline = re.compile(r"[\r\n]")
        self.letters = re.compile(r"\s?[^\W\d_]+")
        self.cjk_ranges = re.compile("[\u4e00-\u9fa5\u0800-\u4e00\uac00-\ud7ff]+")
        self._cache: dict[str, tuple[str, ...]] = {}

    @staticmethod
    def _is_punct(ch: str) -> bool:
        return unicodedata.category(ch).startswith("P")

    def _punct_spans(self, text: str) -> Iterable[tuple[int, int]]:
        i, n = 0, len(text)
        while i < n:
            ch = text[i]
            if ch.isspace() and i + 1 < n and self._is_punct(text[i + 1]):
                j = i + 1
                while j < n and self._is_punct(text[j]):
                    j += 1
                yield i, j
                i = j
            elif self._is_punct(ch):
                j = i
                while j < n and self._is_punct(text[j]):
                    j += 1
                yield i, j
                i = j
            else:
                i += 1

    @staticmethod
    def _split_isolated(text: str, spans: Iterable[Any]) -> list[str]:
        out: list[str] = []
        pos = 0
        for item in spans:
            if hasattr(item, "start"):
                start, end = item.start(), item.end()
            else:
                start, end = item
            if start > pos:
                out.append(text[pos:start])
            if end > start:
                out.append(text[start:end])
            pos = end
        if pos < len(text):
            out.append(text[pos:])
        return [piece for piece in out if piece]

    def _bpe(self, token: str) -> tuple[str, ...]:
        cached = self._cache.get(token)
        if cached is not None:
            return cached
        word = tuple(token)
        while len(word) > 1:
            pairs = set(zip(word, word[1:]))
            pair = min(pairs, key=lambda p: self.ranks.get(p, 10**9))
            if pair not in self.ranks:
                break
            first, second = pair
            merged: list[str] = []
            i = 0
            while i < len(word):
                if i < len(word) - 1 and word[i] == first and word[i + 1] == second:
                    merged.append(first + second)
                    i += 2
                else:
                    merged.append(word[i])
                    i += 1
            word = tuple(merged)
        self._cache[token] = word
        return word

    def count_text(self, text: str) -> int:
        if not text:
            return 0
        specials = [item for item in self.added if item in text]
        if specials:
            pattern = "(" + "|".join(re.escape(item) for item in specials) + ")"
            total = 0
            for chunk in re.split(pattern, text):
                if chunk in specials:
                    total += 1
                elif chunk:
                    total += self.count_text(chunk)
            return total
        pieces = self._split_isolated(text, self.newline.finditer(text))
        pieces = [p for piece in pieces for p in self._split_isolated(piece, self.letters.finditer(piece))]
        pieces = [p for piece in pieces for p in self._split_isolated(piece, self._punct_spans(piece))]
        pieces = [p for piece in pieces for p in self._split_isolated(piece, self.cjk_ranges.finditer(piece))]
        after_digits: list[str] = []
        for piece in pieces:
            buf = ""
            for ch in piece:
                if ch.isdigit():
                    if buf:
                        after_digits.append(buf)
                        buf = ""
                    after_digits.append(ch)
                else:
                    buf += ch
            if buf:
                after_digits.append(buf)
        total = 0
        for piece in after_digits:
            encoded = "".join(self.byte_encoder[b] for b in piece.encode("utf-8"))
            total += len(self._bpe(encoded))
        return total

    def count_json(self, value: Any) -> int:
        if isinstance(value, str):
            return self.count_text(value)
        return self.count_text(compact_json(value))


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def collect_demo_samples(examples_path: Path, corpus_path: Path) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    rows = [json.loads(line) for line in examples_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    english: list[str] = []
    chinese: list[str] = []
    schemas: list[str] = []
    tool_results: list[str] = []
    for row in rows:
        request = row.get("request") or row
        response = row.get("response") or row
        if isinstance(request, dict):
            for tool in request.get("tools", []) or []:
                schemas.append(compact_json(tool))
            for message in request.get("messages", []) or []:
                if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                    continue
                content = message["content"]
                if message.get("role") == "tool":
                    tool_results.append(content)
                elif any("\u4e00" <= c <= "\u9fff" for c in content):
                    chinese.append(content)
                else:
                    chunks = [part for part in content.split("\n") if len(part.strip()) >= 30]
                    english.extend(chunks or [content])
        if isinstance(response, dict):
            content = None
            try:
                content = response["choices"][0].get("message", {}).get("content")
            except (KeyError, IndexError, TypeError):
                pass
            if isinstance(response.get("message"), dict):
                content = response["message"].get("content")
            if isinstance(content, str) and content:
                (chinese if any("\u4e00" <= c <= "\u9fff" for c in content) else english).append(content)
        if isinstance(response, str):
            chinese.append(response) if any("\u4e00" <= c <= "\u9fff" for c in response) else english.append(response)
    text_samples = {
        "demo_english_prose": _unique(english),
        "readme_chinese_prose": _unique(corpus["readme_chinese_prose"]),
        "demo_tool_schemas": _unique(schemas),
        "demo_tool_results": _unique(tool_results),
        "supplemental_english": _unique(corpus["supplemental_english"]),
        "supplemental_chinese": _unique(corpus["supplemental_chinese"]),
        "supplemental_tool_schemas": _unique(compact_json(tool) for tool in corpus["supplemental_tool_schemas"]),
        "all_chinese": _unique(chinese),
    }
    # Keep the raw JSON tool objects for aggregate re-computation.
    raw_tools = {
        "demo_tool_schemas": _unique(schemas),
        "supplemental_tool_schemas": _unique(compact_json(tool) for tool in corpus["supplemental_tool_schemas"]),
    }
    return text_samples, raw_tools


def _metrics(tokenizer: Any, samples: list[str], reference: Any) -> dict[str, Any]:
    refs = [reference.count_text(sample) for sample in samples]
    estimates = [tokenizer.count_text(sample) for sample in samples]
    ref_total, est_total = sum(refs), sum(estimates)
    errors = [(est - ref) / ref for ref, est in zip(refs, estimates) if ref]
    return {
        "samples": len(samples),
        "reference_tokens": ref_total,
        "estimated_tokens": est_total,
        "weighted_bias_pct": round((est_total / ref_total - 1) * 100, 1) if ref_total else None,
        "wape_pct": round(sum(abs(est - ref) for ref, est in zip(refs, estimates)) / ref_total * 100, 1) if ref_total else None,
        "mape_pct": round(statistics.mean(abs(error) for error in errors) * 100, 1) if errors else None,
        "median_ape_pct": round(statistics.median(abs(error) for error in errors) * 100, 1) if errors else None,
        "min_ape_pct": round(min(abs(error) for error in errors) * 100, 1) if errors else None,
        "max_ape_pct": round(max(abs(error) for error in errors) * 100, 1) if errors else None,
    }


def _called_tools(row: dict[str, Any]) -> set[str]:
    response = row.get("response") or {}
    called: set[str] = set()
    if not isinstance(response, dict):
        return called
    try:
        for tool_call in response["choices"][0]["message"].get("tool_calls") or []:
            called.add(str((tool_call.get("function") or {}).get("name") or ""))
    except (KeyError, IndexError, TypeError):
        pass
    message = response.get("message")
    if isinstance(message, dict):
        for tool_call in message.get("tool_calls") or []:
            called.add(str((tool_call.get("function") or {}).get("name") or ""))
    return called


def _demo_aggregate(rows: list[dict[str, Any]], db: Database, prices: PriceTable, tokenizer: Any) -> dict[str, Any]:
    schema_tokens = unused_tokens = 0
    unused_cost = 0.0
    for row in rows:
        request = row.get("request") if isinstance(row.get("request"), dict) else row
        if row.get("status") == "error":
            continue
        called = _called_tools(row)
        model = request.get("model")
        for tool in request.get("tools", []) or []:
            name = (tool.get("function") or {}).get("name") or tool.get("name")
            tokens = tokenizer.count_json(tool)
            schema_tokens += tokens
            if name not in called:
                unused_tokens += tokens
                rate = prices.input_rate(str(model))
                if rate is not None:
                    unused_cost += float(rate) * tokens / 1_000_000
    records = db.get_records()
    total_input = sum(record.total_input_tokens for record in records)
    return {
        "schema_tokens": schema_tokens,
        "schema_share_pct": round(schema_tokens / total_input * 100, 2) if total_input else None,
        "unused_schema_tokens": unused_tokens,
        "context_waste_rate_pct": round(unused_tokens / total_input * 100, 2) if total_input else None,
        "unused_schema_cost_usd": round(unused_cost, 6),
        "total_input_tokens": total_input,
    }


def _fallback_metrics(rows: list[dict[str, Any]], tokenizers: dict[str, Any], reference: Any) -> dict[str, Any]:
    fallback = next(row for row in rows if row.get("session_id") == "sess-report-0412")
    result: dict[str, Any] = {}
    for name, tokenizer in tokenizers.items():
        request = LLMRequest(
            session_id="verify", model=fallback.get("model", "unknown"),
            messages=fallback.get("messages", []), tools=fallback.get("tools", []),
        )
        analysis = analyze_request(request, tokenizer, fingerprint_key=b"verify")
        output, _ = estimate_output_tokens(LLMResponse(output_text=fallback.get("response", "")), tokenizer)
        result[name] = {"estimated_prompt_tokens": analysis.estimated_prompt_tokens, "estimated_output_tokens": output}
    prompt_ref = sum(reference.count_text(compact_json(message)) for message in fallback.get("messages", []))
    prompt_ref += sum(reference.count_text(compact_json(tool)) for tool in fallback.get("tools", []))
    result["reference_tokenizer"] = {
        "estimated_prompt_tokens": prompt_ref,
        "estimated_output_tokens": reference.count_text(fallback.get("response", "")),
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentCost Lens tokenizer accuracy probe")
    parser.add_argument("--reference-tokenizer", help="path to an independent HuggingFace BPE tokenizer.json")
    parser.add_argument("--examples", default=str(ROOT / "examples" / "session.jsonl"))
    parser.add_argument("--corpus", default=str(ROOT / "scripts" / "accuracy_corpus.json"))
    parser.add_argument("--prices", default=str(ROOT / "examples" / "prices.toml"))
    parser.add_argument("--json", dest="json_out", help="write full probe result as JSON")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    reference_path: Path | None = None
    if args.reference_tokenizer:
        reference_path = Path(args.reference_tokenizer).expanduser()
    else:
        for candidate in DEFAULT_REFERENCE_CANDIDATES:
            if str(candidate) and candidate.is_file():
                reference_path = candidate
                break
    if reference_path is None or not reference_path.is_file():
        print("找不到参考 BPE tokenizer.json；请用 --reference-tokenizer 指定一个本地 BPE tokenizer.json。", file=sys.stderr)
        return 2
    reference = ReferenceBPETokenizer(reference_path)
    rows = [json.loads(line) for line in Path(args.examples).read_text(encoding="utf-8").splitlines() if line.strip()]
    samples, _ = collect_demo_samples(Path(args.examples), Path(args.corpus))
    samples = {category: values for category, values in samples.items() if values}
    tokenizers = {
        "heuristic-v1": LegacyHeuristicTokenizerV1(),
        "heuristic-v2": HeuristicTokenizer(),
    }
    tokenizer_metrics: dict[str, dict[str, Any]] = {name: {} for name in tokenizers}
    for category, category_samples in samples.items():
        for name, tokenizer in tokenizers.items():
            tokenizer_metrics[name][category] = _metrics(tokenizer, category_samples, reference)
    prices = PriceTable.from_toml(args.prices)
    db = Database(Path(tempfile.mkdtemp(prefix="agentcost-accuracy-")) / "probe.sqlite3")
    import_jsonl(Path(args.examples), db, price_table=prices)
    demo_aggregate: dict[str, Any] = {
        name: _demo_aggregate(rows, db, prices, tokenizer) for name, tokenizer in tokenizers.items()
    }
    demo_aggregate["reference_tokenizer"] = _demo_aggregate(rows, db, prices, reference)
    fallback = _fallback_metrics(rows, tokenizers, reference)
    reference_agg = demo_aggregate["reference_tokenizer"]
    v2_agg = demo_aggregate["heuristic-v2"]
    relative_errors = {
        "schema_tokens_pct": round((v2_agg["schema_tokens"] / reference_agg["schema_tokens"] - 1) * 100, 1),
        "schema_share_pct": round((v2_agg["schema_share_pct"] / reference_agg["schema_share_pct"] - 1) * 100, 1),
        "unused_schema_tokens_pct": round((v2_agg["unused_schema_tokens"] / reference_agg["unused_schema_tokens"] - 1) * 100, 1),
        "context_waste_rate_pct": round((v2_agg["context_waste_rate_pct"] / reference_agg["context_waste_rate_pct"] - 1) * 100, 1),
        "unused_schema_cost_pct": round((v2_agg["unused_schema_cost_usd"] / reference_agg["unused_schema_cost_usd"] - 1) * 100, 1),
    }
    report = {
        "schema": "agentcost-lens.accuracy-probe.v1",
        "reference": {
            "path": str(reference_path),
            "sha256": reference.sha256,
            "model_type": "BPE",
            "vocab_size": reference.vocab_size,
            "merges": reference.merges_count,
            "scope_note": (
                "Local 32K byte-level BPE tokenizer from an installed development-tool extension "
                "(DeepSeek-Coder-family tokenizer.json). It is NOT OpenAI cl100k_base/o200k_base "
                "and not a vendor billing oracle."
            ),
        },
        "tokenizer_metrics": tokenizer_metrics,
        "demo_aggregate": demo_aggregate,
        "fallback_request": fallback,
        "heuristic_v2_vs_reference_relative_errors_pct": relative_errors,
        "cannot_confirm": [
            "No real vendor invoice or provider response capture was available for this probe.",
            "Accuracy against OpenAI cl100k_base / o200k_base or other model families was not measured.",
            "Example usage numbers and prices are synthetic and illustrative.",
        ],
    }
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not args.quiet:
        print(f"Reference: {reference_path.name} vocab={reference.vocab_size} merges={reference.merges_count} sha256={reference.sha256[:16]}…")
        for category, metrics_v2 in tokenizer_metrics["heuristic-v2"].items():
            metrics_v1 = tokenizer_metrics["heuristic-v1"][category]
            print(
                f"{category:28s} n={metrics_v2['samples']:3d} "
                f"v1 bias={metrics_v1['weighted_bias_pct']:+6.1f}% WAPE={metrics_v1['wape_pct']:5.1f}%  ->  "
                f"v2 bias={metrics_v2['weighted_bias_pct']:+6.1f}% WAPE={metrics_v2['wape_pct']:5.1f}%"
            )
        print("Demo aggregate:")
        for name in ("heuristic-v1", "heuristic-v2", "reference_tokenizer"):
            print(f"  {name:20s} {demo_aggregate[name]}")
        print("Fallback request:", fallback)
        print("v2 vs reference relative error:", relative_errors)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
