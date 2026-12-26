"""v1.0-A: Declarative output filter chain.

Context
-------
Quantized local models (and some cloud families) leak harness-internal
markers into the assistant text stream that spec-strict clients either
display verbatim or outright reject:

    ``<think>...</think>``       — Qwen3 / DeepSeek-R1-Distill thinking track.
    ``<|turn|>`` / ``<|end|>``   — Gemma-ish turn separators.
    ``<|python_tag|>``           — Llama 3.x tool-use marker.
    ``<|im_end|>``               — ChatML / Qwen end-of-turn.
    ``<|eot_id|>``               — Llama 3.x end-of-turn.
    ``<|channel>thought``        — OpenAI-harmony channel marker.

``capabilities.reasoning_passthrough`` (v0.5-C) only governs the
non-standard ``message.reasoning`` field; markers embedded in the
assistant *content* slip past it. v1.0-A adds a declarative per-
provider chain that scrubs them at the adapter boundary.

Design decisions
----------------
- Opt-in per provider via ``output_filters: [strip_thinking, ...]``.
  The sole exception is ``repair_simplified_chinese``: omitting
  ``output_filters`` defaults to that filter alone, while an explicit
  ``[]`` — or an explicit list without it — disables it. Every other
  filter stays opt-in. The existing v0.5-C passive strip remains
  orthogonal, and providers that WANT the thinking track (e.g.
  CodeRouter fronting a reasoning-aware downstream) stay untouched.
- Stateful streaming: a filter instance holds state across ``feed()``
  calls so a ``<think>...</think>`` block spanning multiple SSE deltas
  is coalesced. Safe-to-emit suffix management is explicit — callers
  never see partial tags.
- Non-streaming convenience: ``apply_output_filters(names, text)``
  creates a chain, feeds with ``eof=True``, returns the scrubbed text.
- Unknown filter names raise ``ValueError`` at chain construction, so
  ``schemas.ProviderConfig`` wires this through a ``model_validator``
  and bad configs fail at load time rather than on first request.
- Pairs with ``coderouter doctor`` (v0.7-B): the reasoning-leak probe
  is extended in this same sub-release to detect content-embedded
  ``<think>`` and suggest ``output_filters: [strip_thinking]``.

Reference: plan.md §10.2 "出力クリーニング" / docs/retrospectives/v0.7.md
"transformation には probe が伴う".
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from importlib.resources import files
from typing import Protocol

__all__ = [
    "DEFAULT_STOP_MARKERS",
    "KNOWN_FILTERS",
    "OutputFilter",
    "OutputFilterChain",
    "RepairByteFallbackFilter",
    "RepairKoreanFilter",
    "RepairSimplifiedChineseFilter",
    "StripStopMarkersFilter",
    "StripThinkingFilter",
    "StripToolCallXmlFilter",
    "apply_output_filters",
    "simplified_chinese_sources_in",
    "validate_output_filters",
]


# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------


DEFAULT_STOP_MARKERS: tuple[str, ...] = (
    # v1.0-A originals
    "<|turn|>",
    "<|end|>",
    "<|python_tag|>",
    "<|im_end|>",
    "<|eot_id|>",
    "<|channel>thought",
    # v2.2: tool-call XML tags leaked by Qwen / Hermes / Llama tool-call
    # formats. These appear when the model writes tool calls as XML
    # instead of structured JSON, or when the tokenizer's special-token
    # handling leaks through.
    "<|tool▁call|>",
    "<|tool▁sep|>",
)
"""Default stop/harness markers stripped by ``strip_stop_markers``.

Covers Llama 3.x (``<|python_tag|>``, ``<|eot_id|>``), ChatML / Qwen
(``<|im_end|>``, ``<|end|>``), Gemma-ish (``<|turn|>``), OpenAI-
harmony (``<|channel>thought``), and Qwen / Hermes tool-call markers
(``<|tool▁call|>``, ``<|tool▁sep|>``). Extending this tuple is an ABI
change — users who need a bespoke set can add a dedicated filter entry
in a later minor.
"""


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


class OutputFilter(Protocol):
    """Stateful streaming text filter.

    Implementations MUST:
        - Tolerate arbitrary chunking: partial tags at the end of a
          ``feed`` input must be buffered and re-examined on the next
          call. The caller will invoke ``feed(..., eof=True)`` exactly
          once at the end to flush any remaining buffer.
        - Set ``modified`` to True the first time any character in the
          input stream would be suppressed or rewritten (regardless of
          whether that specific ``feed`` call produced visible output).
        - Be cheap to construct — one instance per request/stream.
    """

    name: str
    modified: bool

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Consume ``text`` and return the portion safe to emit now."""
        ...


# ---------------------------------------------------------------------------
# Helper: find how much of the trailing buffer could be a prefix of `needle`
# ---------------------------------------------------------------------------


def _max_suffix_overlap(buffer: str, needle: str) -> int:
    """Return the longest N where ``buffer[-N:]`` equals ``needle[:N]``.

    Used to decide how much of the trailing buffer to hold back so a
    partial tag spanning chunk boundaries is not prematurely emitted.
    Zero means the buffer ends on a character that cannot be the start
    of ``needle``, so every byte is safe to release.
    """
    max_k = min(len(buffer), len(needle) - 1)
    for k in range(max_k, 0, -1):
        if buffer.endswith(needle[:k]):
            return k
    return 0


def _max_suffix_overlap_multi(buffer: str, needles: tuple[str, ...]) -> int:
    """``_max_suffix_overlap`` lifted over a tuple of needles — take the max."""
    best = 0
    for needle in needles:
        k = _max_suffix_overlap(buffer, needle)
        if k > best:
            best = k
    return best


# ---------------------------------------------------------------------------
# strip_thinking
# ---------------------------------------------------------------------------


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


class StripThinkingFilter:
    """Remove ``<think>...</think>`` blocks from assistant content.

    State spans ``feed`` calls so a block split across SSE chunks (or
    across a single prose paragraph containing both tags) is handled
    correctly. The filter does NOT attempt to preserve balanced nesting
    — the first ``</think>`` after a ``<think>`` closes the block.
    Unmatched open tag at EOF is suppressed (the entire remainder of
    the stream is treated as thinking).

    ``modified`` flips True on the first ``<think>`` observed in the
    stream, not on every suppressed character — the adapter uses it to
    gate a log-once info line.
    """

    name = "strip_thinking"

    def __init__(self) -> None:
        """Initialize the per-request buffer + in-think state to empty."""
        self.modified: bool = False
        self._in_think: bool = False
        self._buffer: str = ""

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Append ``text`` to the buffer and return the safe-to-emit prefix.

        Tags are matched greedily; a partial prefix at the buffer end
        is held back across calls so a ``<think>`` split across two
        SSE deltas is still recognized. At ``eof`` any unmatched open
        tag is silently dropped (remainder treated as thinking).
        """
        self._buffer += text
        out_parts: list[str] = []

        while True:
            if not self._in_think:
                idx = self._buffer.find(_THINK_OPEN)
                if idx != -1:
                    out_parts.append(self._buffer[:idx])
                    self._buffer = self._buffer[idx + len(_THINK_OPEN) :]
                    self._in_think = True
                    self.modified = True
                    continue
                # No open tag — emit all but a potential partial prefix.
                overlap = _max_suffix_overlap(self._buffer, _THINK_OPEN)
                if overlap:
                    out_parts.append(self._buffer[:-overlap])
                    self._buffer = self._buffer[-overlap:]
                else:
                    out_parts.append(self._buffer)
                    self._buffer = ""
                break
            # in_think: suppress until we find the close tag.
            idx = self._buffer.find(_THINK_CLOSE)
            if idx != -1:
                self._buffer = self._buffer[idx + len(_THINK_CLOSE) :]
                self._in_think = False
                continue
            # No close tag — retain potential partial suffix, drop the rest.
            overlap = _max_suffix_overlap(self._buffer, _THINK_CLOSE)
            self._buffer = self._buffer[-overlap:] if overlap else ""
            break

        if eof:
            if not self._in_think:
                # Flush any remaining buffer (known-safe at eof).
                out_parts.append(self._buffer)
            # If still in_think at eof, silently drop the partial block.
            self._buffer = ""
        return "".join(out_parts)


# ---------------------------------------------------------------------------
# strip_stop_markers
# ---------------------------------------------------------------------------


class StripStopMarkersFilter:
    """Remove harness/turn markers (``<|python_tag|>``, ``<|eot_id|>``, ...).

    Unlike ``strip_thinking`` this is a set of point deletions rather
    than a block suppression. The streaming concern is the same: any
    chunk boundary might land inside a marker, so a trailing partial
    prefix is held back until the next ``feed``.

    The marker list is :data:`DEFAULT_STOP_MARKERS` — fixed for v1.0-A.
    """

    name = "strip_stop_markers"

    def __init__(self, markers: tuple[str, ...] = DEFAULT_STOP_MARKERS) -> None:
        """Initialize with an optional custom marker set.

        The default :data:`DEFAULT_STOP_MARKERS` covers the observed
        Llama 3.x / ChatML / Qwen / Gemma / harmony leaks. Tests and
        future extensions may pass a bespoke tuple; v1.0-A does not
        expose this knob via providers.yaml.
        """
        self.modified: bool = False
        self._buffer: str = ""
        self._markers: tuple[str, ...] = markers

    def _earliest_match(self, buffer: str) -> tuple[int, str] | None:
        """Return (position, marker) of the earliest marker in ``buffer``."""
        best: tuple[int, str] | None = None
        for m in self._markers:
            idx = buffer.find(m)
            if idx == -1:
                continue
            if best is None or idx < best[0]:
                best = (idx, m)
        return best

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Emit ``text`` minus any marker matches; buffer partial prefixes.

        A complete marker anywhere in the buffer is excised in place.
        A trailing partial prefix that could complete on the next
        :meth:`feed` is held back; at ``eof`` it is flushed verbatim
        (we only hide bytes that are definitively part of a marker).
        """
        self._buffer += text
        out_parts: list[str] = []

        while True:
            hit = self._earliest_match(self._buffer)
            if hit is None:
                break
            idx, marker = hit
            if idx:
                out_parts.append(self._buffer[:idx])
            self._buffer = self._buffer[idx + len(marker) :]
            self.modified = True

        # No complete match — hold back a potential partial suffix.
        overlap = _max_suffix_overlap_multi(self._buffer, self._markers)
        if overlap and not eof:
            out_parts.append(self._buffer[:-overlap])
            self._buffer = self._buffer[-overlap:]
        else:
            out_parts.append(self._buffer)
            self._buffer = ""

        return "".join(out_parts)


# ---------------------------------------------------------------------------
# strip_tool_call_xml (v2.2)
# ---------------------------------------------------------------------------


_TOOL_CALL_OPEN = "<tool_call>"
_TOOL_CALL_CLOSE = "</tool_call>"


class StripToolCallXmlFilter:
    """Remove ``<tool_call>...</tool_call>`` XML blocks from assistant content.

    Qwen / Hermes / Llama tool-call formats sometimes emit tool calls
    as ``<tool_call>{"name": "Bash", ...}</tool_call>`` XML in the
    content stream. When ``tool_repair`` has already extracted the
    structured JSON from these blocks, the XML wrapper tags are
    leftover debris that confuse downstream clients.

    Architecture note: this filter should run AFTER ``tool_repair``
    has had a chance to extract the JSON. The filter chain is applied
    at the adapter boundary (post-repair), so ordering is naturally
    correct.

    Implementation mirrors ``StripThinkingFilter`` — the same
    stateful open/close tag scanning, same chunk-boundary safety.
    """

    name = "strip_tool_call_xml"

    def __init__(self) -> None:
        """Initialize the per-request buffer + in-block state to empty."""
        self.modified: bool = False
        self._in_block: bool = False
        self._buffer: str = ""

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Consume ``text`` and return the portion safe to emit now.

        Mirrors the ``StripThinkingFilter`` algorithm: greedy tag
        matching with partial-prefix holdback across chunk boundaries.
        """
        self._buffer += text
        out_parts: list[str] = []

        while True:
            if not self._in_block:
                idx = self._buffer.find(_TOOL_CALL_OPEN)
                if idx != -1:
                    out_parts.append(self._buffer[:idx])
                    self._buffer = self._buffer[idx + len(_TOOL_CALL_OPEN) :]
                    self._in_block = True
                    self.modified = True
                    continue
                # No open tag — emit all but a potential partial prefix.
                overlap = _max_suffix_overlap(self._buffer, _TOOL_CALL_OPEN)
                if overlap:
                    out_parts.append(self._buffer[:-overlap])
                    self._buffer = self._buffer[-overlap:]
                else:
                    out_parts.append(self._buffer)
                    self._buffer = ""
                break
            # in_block: suppress until we find the close tag.
            idx = self._buffer.find(_TOOL_CALL_CLOSE)
            if idx != -1:
                self._buffer = self._buffer[idx + len(_TOOL_CALL_CLOSE) :]
                self._in_block = False
                continue
            # No close tag — retain potential partial suffix, drop the rest.
            overlap = _max_suffix_overlap(self._buffer, _TOOL_CALL_CLOSE)
            self._buffer = self._buffer[-overlap:] if overlap else ""
            break

        if eof:
            if not self._in_block:
                out_parts.append(self._buffer)
            # If still in block at eof, silently drop the partial block.
            self._buffer = ""
        return "".join(out_parts)


# ---------------------------------------------------------------------------
# repair_byte_fallback (v2.x)
# ---------------------------------------------------------------------------


# A complete byte-fallback token: ``<0x`` + exactly two hex digits + ``>``.
_BYTE_RE = re.compile(r"<0x([0-9A-Fa-f]{2})>")

# The whole remaining buffer is a *proper prefix* of some ``<0xHH>`` token,
# i.e. it could still complete (and continue a run) on the next feed:
# ``<`` / ``<0`` / ``<0x`` / ``<0xH`` / ``<0xHH`` (closing ``>`` not yet seen).
_PREFIX_RE = re.compile(r"<(0(x[0-9A-Fa-f]{0,2})?)?")

_BYTE_TOKEN_START = "<0x"


def _decode_byte_run(buf: bytes) -> str:
    """Decode a run of fallback bytes to text, losslessly.

    Decodes the maximal valid UTF-8 prefix; any byte that cannot start or
    continue a valid sequence is re-emitted as its ``<0xHH>`` token and
    decoding resumes after it. So ``b"\\xe3\\x80\\x80"`` -> ``"　"`` while a
    stray ``b"\\xff"`` round-trips to ``"<0xFF>"`` — we never make the stream
    worse than llama.cpp already did.
    """
    parts: list[str] = []
    i = 0
    n = len(buf)
    while i < n:
        try:
            parts.append(buf[i:].decode("utf-8"))
            break
        except UnicodeDecodeError as exc:
            good_end = i + exc.start
            if good_end > i:
                parts.append(buf[i:good_end].decode("utf-8"))
            parts.append(f"<0x{buf[good_end]:02X}>")
            i = good_end + 1
    return "".join(parts)


class RepairByteFallbackFilter:
    """Reassemble llama.cpp ``<0xNN>`` byte-fallback leaks into UTF-8 text.

    Ollama 0.30 unified its GGUF runtime onto llama.cpp
    (``ollama/ollama#16031``). For gemma4 the detokenizer changed, and
    multi-byte characters it cannot assemble now leak as llama.cpp's
    byte-fallback notation::

        full-width space ``　``  -> ``<0xE3><0x80><0x80>``
        rare kanji      ``躙``  -> ``<0xE8><0xBA><0x99>``

    These corrupt Japanese prose AND tool-call JSON arguments (a stray
    ``<0xNN>`` inside an argument string breaks JSON parsing). This filter
    reassembles runs of consecutive ``<0xNN>`` tokens back into UTF-8.

    Stateful across ``feed`` calls so a token split across SSE deltas
    (``<0x`` | ``E3>``) and a multi-byte run split across deltas
    (``<0xE3>`` | ``<0x80><0x80>``) both reassemble correctly. A pending byte
    run is only flushed once we are certain it has ended (confirmed normal
    text follows, or ``eof``) — never at a bare chunk boundary, where the run
    might continue in the next delta. Bytes that cannot form valid UTF-8 are
    re-emitted verbatim (lossless).

    ``modified`` flips True the first time any ``<0xNN>`` token is consumed —
    the adapter uses it to gate the log-once "output-filter-applied" line.

    Ordering note: place this BEFORE ``tool_repair`` / the tool-call XML
    strip so byte-fallback inside tool-call argument strings is restored
    before JSON extraction.
    """

    name = "repair_byte_fallback"

    def __init__(self) -> None:
        """Initialize per-request buffer, pending byte run and state."""
        self.modified: bool = False
        self._buffer: str = ""
        self._pending = bytearray()

    def _flush_pending(self, out: list[str]) -> None:
        """Decode and emit the accumulated byte run, then clear it."""
        if self._pending:
            out.append(_decode_byte_run(bytes(self._pending)))
            self._pending.clear()

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Consume ``text``; return the portion safe to emit now."""
        self._buffer += text
        out: list[str] = []

        while self._buffer:
            m = _BYTE_RE.match(self._buffer)
            if m is not None:
                # Complete byte token at position 0 — extend the run.
                self._pending.append(int(m.group(1), 16))
                self._buffer = self._buffer[m.end() :]
                self.modified = True
                continue

            idx = self._buffer.find(_BYTE_TOKEN_START)
            if idx == -1:
                # No complete/started token in the buffer. Hold a trailing
                # partial of ``<0x`` (it may complete — and CONTINUE the run —
                # on the next feed); treat anything before it as confirmed
                # normal text that ends the run.
                hold = 0 if eof else _max_suffix_overlap(self._buffer, _BYTE_TOKEN_START)
                safe = self._buffer[:-hold] if hold else self._buffer
                if safe:
                    self._flush_pending(out)
                    out.append(safe)
                    self._buffer = self._buffer[len(safe) :]
                # else: whole buffer is a token-start prefix; keep pending
                # (the run might continue) and wait for more input.
                break

            if idx > 0:
                # Normal text precedes the next token start — run ended.
                self._flush_pending(out)
                out.append(self._buffer[:idx])
                self._buffer = self._buffer[idx:]
                continue

            # idx == 0: buffer starts with ``<0x`` but is not a complete token.
            if not eof and _PREFIX_RE.fullmatch(self._buffer):
                # Could still complete next feed — hold token AND pending run.
                break

            # Malformed ``<0x..`` (non-hex, or stuck at eof). The ``<`` is
            # ordinary text; the run (if any) has ended.
            self._flush_pending(out)
            out.append("<")
            self._buffer = self._buffer[1:]

        if eof:
            self._flush_pending(out)
            if self._buffer:
                out.append(self._buffer)
            self._buffer = ""

        return "".join(out)


# ---------------------------------------------------------------------------
# repair_simplified_chinese
# ---------------------------------------------------------------------------


def _validated_dictionary_section(
    data: object,
    section: str,
    *,
    source_length: int | None = None,
    filename: str = "simplified_to_japanese.json",
) -> dict[str, str]:
    """Return a validated string-to-string section from bundled JSON data."""
    if not isinstance(data, dict):
        raise ValueError(f"{filename} must contain an object")
    value = data.get(section)
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{filename} {section!r} must be a non-empty object")

    result: dict[str, str] = {}
    for source, replacement in value.items():
        if not isinstance(source, str) or not isinstance(replacement, str):
            raise ValueError(f"{filename} {section!r} must map strings")
        if not source or not replacement or source == replacement:
            raise ValueError(f"invalid {filename} mapping: {source!r}")
        if source_length is not None and len(source) != source_length:
            raise ValueError(
                f"{filename} {section!r} keys must be {source_length} character(s)"
            )
        result[source] = replacement
    return result


@lru_cache(maxsize=1)
def _simplified_to_japanese_dictionary() -> tuple[
    dict[str, str], dict[str, str], frozenset[str], int
]:
    """Load and validate the bundled conversion dictionary once per process."""
    raw = json.loads(
        files("coderouter.data").joinpath("simplified_to_japanese.json").read_text("utf-8")
    )
    phrases = _validated_dictionary_section(raw, "phrases")
    chars = _validated_dictionary_section(raw, "chars", source_length=1)
    if any(len(source) < 2 for source in phrases):
        raise ValueError(
            "simplified_to_japanese.json phrase keys must contain at least two characters"
        )

    prefixes = frozenset(source[:length] for source in phrases for length in range(1, len(source)))
    return phrases, chars, prefixes, max(map(len, phrases))


class RepairSimplifiedChineseFilter:
    """Repair curated Simplified-Chinese glyphs in assistant text.

    The filter only applies explicit glyph mappings. Ambiguous characters such
    as ``发`` and ``复`` are handled exclusively by a longest-match phrase
    dictionary, preventing a single character from being guessed as Japanese.
    It buffers only a trailing proper phrase prefix, so normal text and safe
    one-to-one mappings are emitted without streaming latency. The prefix
    hold is checked before phrase matching: a shorter phrase that is itself
    a proper prefix of a longer phrase must not be emitted at a chunk
    boundary, or the longer match could never win. (The bundled dictionary
    currently has only two-character phrases, where this cannot trigger,
    but the loader accepts longer phrases.)
    """

    name = "repair_simplified_chinese"

    def __init__(self) -> None:
        self.modified: bool = False
        self._buffer: str = ""
        (
            self._phrases,
            self._chars,
            self._phrase_prefixes,
            self._max_phrase_len,
        ) = _simplified_to_japanese_dictionary()

    def _phrase_at(self, buffer: str, pos: int) -> tuple[str, str] | None:
        """Return the longest phrase matching ``buffer[pos:]``, if any."""
        for length in range(min(self._max_phrase_len, len(buffer) - pos), 1, -1):
            source = buffer[pos : pos + length]
            replacement = self._phrases.get(source)
            if replacement is not None:
                return source, replacement
        return None

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Repair text while retaining only incomplete phrase candidates."""
        buffer = self._buffer + text
        out: list[str] = []
        pos = 0
        end = len(buffer)

        while pos < end:
            # Hold before matching: if the remainder is a proper prefix of
            # some phrase, a longer phrase may still complete in the next
            # chunk and must win over any shorter match already present.
            # A proper prefix is shorter than its phrase, so this can only
            # happen when fewer than ``_max_phrase_len`` chars remain.
            if (
                not eof
                and end - pos < self._max_phrase_len
                and buffer[pos:] in self._phrase_prefixes
            ):
                break

            match = self._phrase_at(buffer, pos)
            if match is not None:
                source, replacement = match
                out.append(replacement)
                pos += len(source)
                self.modified = True
                continue

            source = buffer[pos]
            replacement = self._chars.get(source, source)
            out.append(replacement)
            if replacement != source:
                self.modified = True
            pos += 1

        self._buffer = "" if eof else buffer[pos:]
        return "".join(out)


@lru_cache(maxsize=1)
def _korean_to_japanese_dictionary() -> tuple[dict[str, str], frozenset[str], int]:
    """Load and validate the bundled Korean phrase table once per process.

    Hangul is a phonographic script, so a one-to-one glyph mapping like
    ``simplified_to_japanese.json``'s ``chars`` section would guess a word
    from a syllable. Only whole observed phrases are mapped here.
    """
    raw = json.loads(
        files("coderouter.data").joinpath("korean_to_japanese.json").read_text("utf-8")
    )
    phrases = _validated_dictionary_section(raw, "phrases", filename="korean_to_japanese.json")
    prefixes = frozenset(source[:length] for source in phrases for length in range(1, len(source)))
    return phrases, prefixes, max(map(len, phrases))


class RepairKoreanFilter:
    """Repair observed Hangul phrase leaks in Japanese-facing assistant text.

    Counterpart to :class:`RepairSimplifiedChineseFilter` for Korean
    contamination (e.g. ``려면`` leaking into a Japanese sentence). Because
    Hangul is phonographic, only whole observed phrases are rewritten via
    longest-match; single syllables are never touched. Opt-in only (never in
    the default chain): legitimate Korean output would be rewritten.

    Buffers only a trailing phrase prefix so multi-character phrases are
    not cut at streaming chunk boundaries.
    """

    name = "repair_korean"

    def __init__(self) -> None:
        self.modified: bool = False
        self._buffer: str = ""
        self._phrases, self._phrase_prefixes, self._max_phrase_len = _korean_to_japanese_dictionary()

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Repair text while retaining only incomplete phrase candidates."""
        buffer = self._buffer + text
        out: list[str] = []
        pos = 0
        end = len(buffer)

        while pos < end:
            # Hold incomplete trailing candidates so a longer phrase
            # completing in the next chunk still wins.
            if (
                not eof
                and end - pos < self._max_phrase_len
                and buffer[pos:] in self._phrase_prefixes
            ):
                break

            match: tuple[str, str] | None = None
            for length in range(min(self._max_phrase_len, len(buffer) - pos), 1, -1):
                source = buffer[pos : pos + length]
                replacement = self._phrases.get(source)
                if replacement is not None:
                    match = (source, replacement)
                    break
            if match is not None:
                source, replacement = match
                out.append(replacement)
                pos += len(source)
                self.modified = True
                continue

            out.append(buffer[pos])
            pos += 1

        self._buffer = "" if eof else buffer[pos:]
        return "".join(out)


def simplified_chinese_sources_in(text: str) -> list[str]:
    """Return dictionary source strings present in ``text``, by first appearance.

    Diagnostic counterpart to :class:`RepairSimplifiedChineseFilter` for
    ``coderouter doctor``: scans left to right with the same longest-match
    phrase rule as the filter and returns every source it would rewrite,
    in order of appearance. Japanese text using only standard glyphs
    returns an empty list.
    """
    phrases, chars, _prefixes, max_phrase_len = _simplified_to_japanese_dictionary()
    found: list[str] = []
    pos = 0
    while pos < len(text):
        matched = False
        for length in range(min(max_phrase_len, len(text) - pos), 1, -1):
            source = text[pos : pos + length]
            if source in phrases:
                found.append(source)
                pos += length
                matched = True
                break
        if matched:
            continue
        source = text[pos]
        if source in chars:
            found.append(source)
        pos += 1
    return found


# ---------------------------------------------------------------------------
# Registry + chain
# ---------------------------------------------------------------------------


KNOWN_FILTERS: dict[str, type[OutputFilter]] = {
    StripThinkingFilter.name: StripThinkingFilter,
    StripStopMarkersFilter.name: StripStopMarkersFilter,
    StripToolCallXmlFilter.name: StripToolCallXmlFilter,
    RepairByteFallbackFilter.name: RepairByteFallbackFilter,
    RepairSimplifiedChineseFilter.name: RepairSimplifiedChineseFilter,
    RepairKoreanFilter.name: RepairKoreanFilter,
}
"""Registry of string-name → filter class.

Declared as a dict rather than a frozen mapping so tests and future
extensions can poke in additional filters without a schema change, but
adapter callers should treat it as read-only.
"""


def validate_output_filters(names: list[str]) -> None:
    """Raise ``ValueError`` if any name in ``names`` is not registered.

    Called from ``ProviderConfig`` at config-load time so a typo like
    ``output_filters: [strp_thinking]`` fails at startup rather than
    silently no-op'ing forever. The error message lists all known
    filter names so the fix is one line.
    """
    unknown = [n for n in names if n not in KNOWN_FILTERS]
    if unknown:
        raise ValueError(
            f"Unknown output_filters entries: {unknown}. Known filters: {sorted(KNOWN_FILTERS)}"
        )


class OutputFilterChain:
    """Ordered composition of ``OutputFilter`` instances.

    Each ``feed`` call pipes text through every filter in declaration
    order. ``any_applied`` is the disjunction of per-filter ``modified``
    flags — the adapter uses it to emit a single ``output-filter-
    applied`` info log the first time a request would have been
    affected (dedupe mirrors the v0.5-C reasoning-strip log-once).

    An empty chain is a legal no-op: ``feed`` returns ``text`` verbatim
    and ``any_applied`` never becomes True. Adapters can unconditionally
    thread a chain through their hot path without branching on
    ``output_filters == []``.
    """

    def __init__(self, filter_names: list[str]) -> None:
        """Construct a fresh chain of filters by name.

        Raises :class:`ValueError` via :func:`validate_output_filters`
        if any name is unknown — callers should be
        :class:`ProviderConfig` (validation happens at config-load
        time) so bad configs fail loudly at startup.
        """
        validate_output_filters(filter_names)
        self._filters: list[OutputFilter] = [KNOWN_FILTERS[n]() for n in filter_names]
        self._names: list[str] = list(filter_names)

    @property
    def names(self) -> list[str]:
        """Ordered list of filter names (for log payloads / debugging)."""
        return list(self._names)

    @property
    def is_empty(self) -> bool:
        """True when no filters were configured — lets callers skip the hot path."""
        return not self._filters

    @property
    def any_applied(self) -> bool:
        """True if ANY filter has modified text since construction."""
        return any(f.modified for f in self._filters)

    def applied_filters(self) -> list[str]:
        """Names of filters that actually modified text (subset of ``names``).

        Stable order — matches construction order. Useful in the log
        payload so operators can see exactly which filter triggered.
        """
        return [f.name for f in self._filters if f.modified]

    def feed(self, text: str, *, eof: bool = False) -> str:
        """Pipe ``text`` through every filter. ``eof`` flushes at end."""
        for f in self._filters:
            text = f.feed(text, eof=eof)
        return text


# ---------------------------------------------------------------------------
# Non-streaming convenience
# ---------------------------------------------------------------------------


def apply_output_filters(filter_names: list[str], text: str) -> tuple[str, list[str]]:
    """Run a one-shot chain over a complete text.

    Returns ``(scrubbed_text, applied_filter_names)``. The second
    element is the subset of ``filter_names`` that actually modified
    ``text`` — the adapter passes it into the log-once helper on
    non-streaming paths (streaming paths keep a live chain instead).

    This is equivalent to::

        chain = OutputFilterChain(filter_names)
        out = chain.feed(text, eof=True)
        applied = chain.applied_filters()
    """
    if not filter_names:
        return text, []
    chain = OutputFilterChain(filter_names)
    out = chain.feed(text, eof=True)
    return out, chain.applied_filters()
