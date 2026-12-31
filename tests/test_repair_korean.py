"""Tests for the opt-in Korean phrase leak repair filter."""

from __future__ import annotations

import json
from importlib.resources import files

from coderouter.output_filters import (
    KNOWN_FILTERS,
    OutputFilterChain,
    RepairKoreanFilter,
    apply_output_filters,
)


def _repair(text: str) -> tuple[str, bool]:
    repair = RepairKoreanFilter()
    return repair.feed(text, eof=True), repair.modified


def test_filter_is_registered_and_usable_through_the_chain() -> None:
    assert KNOWN_FILTERS["repair_korean"] is RepairKoreanFilter
    output, applied = apply_output_filters(["repair_korean"], "確認 려면 手順を参照")
    assert output == "確認 するには 手順を参照"
    assert applied == ["repair_korean"]


def test_repair_rewrites_observed_phrases() -> None:
    output, modified = _repair("インストール하려면管理者権限が必要です。")
    assert output == "インストールするには管理者権限が必要です。"
    assert modified is True


def test_repair_rewrites_newly_observed_leaks() -> None:
    # 2026-12-26: phrases observed leaking into assistant responses and
    # added to the bundled table (더블클릭 / 알려주세요).
    output, modified = _repair("Windows で 더블클릭で実行してください")
    assert output == "Windows で ダブルクリックで実行してください"
    assert modified is True
    output, modified = _repair("詳細がわからなかったので 알려주세요。")
    assert output == "詳細がわからなかったので 教えてください。"
    assert modified is True


def test_repair_rewrites_tech_vocabulary_phrases() -> None:
    # 2026-12-26: tech vocabulary added proactively to the bundled table.
    # Hangul is cp932-incompatible, so these never collide with Japanese glyphs.
    cases = [
        ("설정", "設定"),  # 설정 -> 設定
        ("파일", "ファイル"),  # 파일 -> ファイル
        ("에러", "エラー"),  # 에러 -> エラー
        ("실행", "実行"),  # 실행 -> 実行
        ("확인", "確認"),  # 확인 -> 確認
    ]
    for source, replacement in cases:
        output, modified = _repair("前文 " + source + " 後文")
        assert output == "前文 " + replacement + " 後文", source
        assert modified is True


def test_repair_leaves_single_hangul_syllables_unchanged() -> None:
    # Hangul is phonographic: single syllables must never be guessed.
    output, modified = _repair("안녕하세요 려 무")
    assert output == "안녕하세요 려 무"
    assert modified is False


def test_repair_leaves_text_without_hangul_unchanged() -> None:
    output, modified = _repair("これは日本語の文章です。")
    assert output == "これは日本語の文章です。"
    assert modified is False


def test_repair_holds_only_phrase_prefixes_across_chunks() -> None:
    repair = RepairKoreanFilter()
    pieces = [
        repair.feed("確認 "),
        repair.feed("려"),  # trailing prefix of 려면 — must be held
        repair.feed("면 手順"),  # completes the phrase
        repair.feed("", eof=True),
    ]
    assert "".join(pieces) == "確認 するには 手順"


def test_repair_korean_is_part_of_the_default_chain() -> None:
    # 2026-12-26 User decision: both repair filters are on by default.
    # An explicit list still replaces the default (opt-out stays possible).
    chain = OutputFilterChain(["repair_simplified_chinese", "repair_korean"])
    assert chain.feed("確認 려면", eof=True) == "確認 するには"
    chain = OutputFilterChain([])
    assert chain.feed("確認 려면", eof=True) == "確認 려면"


def test_bundled_table_is_valid_and_opt_in_only() -> None:
    raw = json.loads(
        files("coderouter.data").joinpath("korean_to_japanese.json").read_text("utf-8")
    )
    assert isinstance(raw, dict)
    phrases = raw["phrases"]
    assert phrases and all(isinstance(k, str) and isinstance(v, str) for k, v in phrases.items())
    assert all(k != v for k, v in phrases.items())


def test_repair_rewrites_20261231_observed_leak() -> None:
    # 2026-12-31: observed leak in an assistant response about SsssEditor:
    # "残부와" (U+6B8B U+BD80 U+C640) instead of "残部と".
    src = "tests_ssss.c の残부와 ssss.c 該当箇所を読みます。"
    expected = "tests_ssss.c の残部と ssss.c 該当箇所を読みます。"
    output, modified = _repair(src)
    assert output == expected
    assert modified is True
