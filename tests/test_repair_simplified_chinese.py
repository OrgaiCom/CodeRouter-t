"""Tests for the default-on simplified-Chinese output repair filter."""

from __future__ import annotations

import json
from importlib.resources import files

from coderouter.output_filters import (
    KNOWN_FILTERS,
    RepairSimplifiedChineseFilter,
    apply_output_filters,
    simplified_chinese_sources_in,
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


def test_repair_rewrites_newly_added_simplified_entries() -> None:
    # 2026-12-26: proactively added Simplified-Chinese entries.
    # phrases: normalization of common Simplified-Chinese words.
    phrase_cases = [
        ("我的", "私の"),  # 我的 -> 私の
        ("什么", "何"),  # 什么 -> 何
        ("这里", "ここ"),  # 这里 -> ここ
        ("那么", "そう"),  # 那么 -> そう
        ("怎么", "どう"),  # 怎么 -> どう
        ("時间", "時間"),  # 時间 -> 時間
    ]
    for source, replacement in phrase_cases:
        output, modified = _repair("前文 " + source + " 後文")
        assert output == "前文 " + replacement + " 後文", source
        assert modified is True
    # chars: safe one-to-one (and multi-char) mappings.
    char_cases = [
        ("们", "た"),  # 们 -> た
        ("这", "この"),  # 这 -> この
        ("让", "ゆる"),  # 让 -> ゆる
        ("还", "まだ"),  # 还 -> まだ
        ("为", "ため"),  # 为 -> ため
        ("乐", "楽"),  # 乐 -> 楽
        ("习", "習"),  # 习 -> 習
        ("买", "買"),  # 买 -> 買
        ("亚", "亜"),  # 亚 -> 亜
        ("产", "産"),  # 产 -> 産
    ]
    for source, replacement in char_cases:
        output, modified = _repair("前文 " + source + " 後文")
        assert output == "前文 " + replacement + " 後文", source
        assert modified is True


def test_repair_rewrites_20270101_observed_leak() -> None:
    # 2027-01-01: observed leak in an assistant response about git submodules:
    # Simplified adverb "仍未" (U+4ECD U+672A, "still not") leaked
    # into Japanese inside "仍未表示" (U+4ECD U+672A U+8868 U+793A);
    # the new phrase mapping 仍未 -> 未 repairs it.
    src = "Source Controlパネルに仍未表示の場合は `Developer: Reload Window` を実行してください（クローン後に自動検出されない既知の挙動です）。"
    expected = "Source Controlパネルに未表示の場合は `Developer: Reload Window` を実行してください（クローン後に自動検出されない既知の挙動です）。"
    output, modified = _repair(src)
    assert output == expected
    assert modified is True


def test_repair_rewrites_20270101_observed_leak_2() -> None:
    # 2027-01-01: observed leak in an assistant response:
    # "答案是" (U+7B54 U+6848 U+662F) repaired to "答えは" (U+7B54 U+3048 U+306F).
    src = "答案是：**スクリプト化すべきです**。"
    expected = "答えは：**スクリプト化すべきです**。"
    output, modified = _repair(src)
    assert output == expected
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


def _filter_with_phrases(phrases: dict[str, str]) -> RepairSimplifiedChineseFilter:
    """Filter with a swapped-in phrase table (longest-match boundary tests)."""
    repair = RepairSimplifiedChineseFilter()
    repair._phrases = dict(phrases)
    repair._phrase_prefixes = frozenset(
        source[:length] for source in phrases for length in range(1, len(source))
    )
    repair._max_phrase_len = max(map(len, phrases))
    return repair


def test_longer_phrase_wins_over_shorter_match_across_chunks() -> None:
    """A held chunk ending in a shorter phrase that prefixes a longer one
    must not be emitted until the next chunk decides."""
    repair = _filter_with_phrases({"开发": "開発", "开发机": "開発機"})
    assert repair.feed("开发") == ""
    assert repair.feed("机", eof=True) == "開発機"


def test_shorter_phrase_emitted_when_longer_candidate_fails() -> None:
    repair = _filter_with_phrases({"开发": "開発", "开发机": "開発機"})
    assert repair.feed("开发") == ""
    assert repair.feed("x", eof=True) == "開発x"


def test_shorter_phrase_held_by_longer_prefix_flushed_at_eof() -> None:
    repair = _filter_with_phrases({"开发": "開発", "开发机": "開発機"})
    assert repair.feed("开发") == ""
    assert repair.feed("", eof=True) == "開発"


def test_simplified_sources_in_reports_would_rewrite_sources() -> None:
    assert simplified_chinese_sources_in("开发气网x") == ["开发", "气", "网"]
    assert simplified_chinese_sources_in("開発気網") == []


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


def test_character_sources_do_not_collide_with_euc_jp_except_documented() -> None:
    """``euc_jp`` also encodes the JIS X 0212 supplementary kanji set, where
    seven frequent Simplified glyphs (``构``/``确``/``离``/``运``/``启``/
    ``响``/``迁``, Japanese forms ``構``/``確``/``離``/``運``/``啓``/``響``/
    ``遷``) are assigned codepoints. Together with the four JIS X 0208
    exceptions above they are the complete documented exception set:
    every other source must remain unencodable in ``euc_jp`` as well. The
    guaranteed Japanese repertoire is JIS X 0208 (cp932); this test pins
    the wider ``euc_jp`` surface so new entries cannot silently enter it.
    """
    data = json.loads(
        files("coderouter.data").joinpath("simplified_to_japanese.json").read_text("utf-8")
    )
    documented = {"气", "网", "坏", "广", "构", "确", "离", "运", "启", "响", "迁"}
    assert documented <= set(data["chars"])
    for source in documented:
        source.encode("euc_jp")  # the documented exceptions must stay narrow & real
    for source in data["chars"]:
        if source in documented:
            continue
        try:
            source.encode("euc_jp")
        except UnicodeEncodeError:
            continue
        raise AssertionError(f"safe character mapping source is encodable in euc_jp: {source!r}")


def test_phrase_dictionary_shape_and_japanese_replacements() -> None:
    """Phrase keys are >= 2 chars and replacements are Japanese-form strings
    (cp932-encodable). Seven keys (``基准``/``我的``/``并列``/``并行``/``合并``/``仍未``/``答案是``) are
    themselves cp932-encodable because their glyphs are shared with
    Japanese — those entries are intentional normalization, pinned here so
    the encodable set cannot grow unnoticed."""
    data = json.loads(
        files("coderouter.data").joinpath("simplified_to_japanese.json").read_text("utf-8")
    )
    assert all(len(source) >= 2 for source in data["phrases"])
    for replacement in data["phrases"].values():
        replacement.encode("cp932")
    encodable = set()
    for source in data["phrases"]:
        try:
            source.encode("cp932")
        except UnicodeEncodeError:
            continue
        encodable.add(source)
    assert encodable == {"基准", "我的", "并列", "并行", "合并", "仍未", "答案是"}
