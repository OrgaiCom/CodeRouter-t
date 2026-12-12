"""Tests for the default-on simplified-Chinese output repair filter."""

from __future__ import annotations

import json
from importlib.resources import files

from coderouter.output_filters import (
    KNOWN_FILTERS,
    RepairSimplifiedChineseFilter,
    apply_output_filters,
)


def _repair(text: str) -> tuple[str, bool]:
    repair = RepairSimplifiedChineseFilter()
    return repair.feed(text, eof=True), repair.modified


def test_filter_is_registered_and_usable_through_the_chain() -> None:
    assert KNOWN_FILTERS["repair_simplified_chinese"] is RepairSimplifiedChineseFilter
    output, applied = apply_output_filters(["repair_simplified_chinese"], "开发复杂设定")
    assert output == "開発複雑設定"
    assert applied == ["repair_simplified_chinese"]


def test_repair_uses_phrase_mappings_for_ambiguous_characters() -> None:
    output, modified = _repair("开发、头发、复杂、基准、历史、并列")
    assert output == "開発、髪、複雑、基準、歴史、並列"
    assert modified is True


def test_repair_uses_only_safe_one_to_one_character_mappings() -> None:
    output, modified = _repair("变实关图经证对书问题议开说选择电话语读设计构统计调验试错误气网坏广")
    assert output == "変実関図経証対書問題議開説選択電話語読設計構統計調験試錯誤気網壊広"
    assert modified is True


def test_repair_leaves_ambiguous_single_characters_unchanged() -> None:
    output, modified = _repair("发复历准并干后")
    assert output == "发复历准并干后"
    assert modified is False


def test_repair_converts_code_fences_and_inline_code() -> None:
    source = "```python\n# 开发复杂设定\n```\n`头发`"
    output, _modified = _repair(source)
    assert output == "```python\n# 開発複雑設定\n```\n`髪`"


def test_repair_holds_only_phrase_prefixes_across_chunks() -> None:
    repair = RepairSimplifiedChineseFilter()
    pieces = [
        repair.feed("開発と复"),
        repair.feed("杂な设"),
        repair.feed("定"),
        repair.feed("", eof=True),
    ]
    assert "".join(pieces) == "開発と複雑な設定"
    assert repair.modified is True


def test_repair_flushes_incomplete_ambiguous_prefix_at_eof() -> None:
    repair = RepairSimplifiedChineseFilter()
    assert repair.feed("复") == ""
    assert repair.feed("", eof=True) == "复"
    assert repair.modified is False


def test_repair_flushes_safe_character_phrase_prefix_at_eof() -> None:
    """``开`` heads the phrase ``开发`` but also maps 1:1 to ``開`` on its own."""
    repair = RepairSimplifiedChineseFilter()
    assert repair.feed("开") == ""
    assert repair.feed("", eof=True) == "開"
    assert repair.modified is True


def test_character_sources_do_not_collide_with_cp932_except_documented_four() -> None:
    """Safe-char sources must not be Japanese cp932 glyphs — with four exceptions.

    ``气`` / ``网`` / ``坏`` / ``广`` are frequent Simplified glyphs whose
    Japanese standard forms (``気`` / ``網`` / ``壊`` / ``広``) differ, so they
    stay in the dictionary even though JIS X 0208 also encodes the simplified
    codepoints. Every other source must remain unencodable in cp932.
    """
    data = json.loads(
        files("coderouter.data").joinpath("simplified_to_japanese.json").read_text("utf-8")
    )
    documented = {"气", "网", "坏", "广"}
    assert documented <= set(data["chars"])
    for source in documented:
        source.encode("cp932")  # the documented exception must stay narrow & real
    for source in data["chars"]:
        if source in documented:
            continue
        try:
            source.encode("cp932")
        except UnicodeEncodeError:
            continue
        raise AssertionError(f"safe character mapping source is encodable in cp932: {source!r}")
