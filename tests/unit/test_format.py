"""common/format.py の純関数（日付・lat_lon フォーマット補正）の挙動を固定するユニットテスト。

提案 C（翻訳/位置ロジックの一本化）に着手する前の安全網（提案 F.1）として、
副作用のない純関数の現挙動をゴールデン値で固定する。
実行: リポジトリルートで `.venv/bin/python -m pytest`
"""
import pytest

from common.format import fix_insdc_date, fix_insdc_lat_lon, _parse_and_format_date


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2021", "2021"),                       # 年のみ
        ("2021-03", "2021-03"),                 # 年月
        ("2021-03-05", "2021-03-05"),           # 年月日
        ("2021/03/05", "2021-03-05"),           # '/' は区切り正規化（範囲扱いしない）
        ("05-Mar-2021", "2021-03-05"),          # 月名表記
        ("2020/2021", "2020/2021"),             # 範囲（昇順）
        ("2021/2020", "2020/2021"),             # 範囲（逆順 → 並べ替え）
        ("not a date", "not a date"),           # 解釈不能 → 原文返し
        ("", ""),                               # 空文字
    ],
)
def test_fix_insdc_date(value, expected):
    assert fix_insdc_date(value) == expected


def test_parse_and_format_date_returns_none_on_failure():
    s, dt = _parse_and_format_date("not a date")
    assert s is None
    assert dt is None


def test_parse_and_format_date_year_granularity():
    s, _ = _parse_and_format_date("2021")
    assert s == "2021"


@pytest.mark.parametrize(
    "value, expected",
    [
        ("35 39 29 N 139 41 30 E", "35.6581 N 139.6917 E"),   # DMS → 10進
        ("35.6581 N 139.6917 E", "35.6581 N 139.6917 E"),     # INSDC 10進そのまま
        ("N 35.6581 E 139.6917", "35.6581 N 139.6917 E"),     # 半球前置 → 並べ替え
        (None, None),                                          # None
        ("", None),                                            # 空
        ("garbage", None),                                     # 認識不能
    ],
)
def test_fix_insdc_lat_lon(value, expected):
    assert fix_insdc_lat_lon(value) == expected


# ANN1230: collection_date の月・日・時・分・秒は値の範囲まで正規表現で判定する（2026-12-25）
from common.format import INSDC_DATE_PATTERN, INSDC_DATE_REGEX


@pytest.mark.parametrize("value", [
    "2026", "2026-01", "2026-01-31", "2026-02-29", "2026-04-30", "2026-12-31",
    "2026-01-31T23:59", "2026-01-31T23:59:59Z", "2026-01-31T10:00+09:00",
    "21-Oct-1952", "Oct-1952", "2020-01/2020-03", "Mar-1955/Feb-1956",
])
def test_insdc_date_pattern_valid(value):
    assert INSDC_DATE_PATTERN.match(value)


@pytest.mark.parametrize("value", [
    "2026-01-33", "2026-01-100", "2026-13", "2026-00", "2026-01-00", "2026-04-31",
    "2026-02-30", "2026-01-31T24:00", "2026-01-31T10:60", "32-Oct-1952",
    "21-Abc-1952", "21-oct-1952", "2026-1-5", "2020-01/2020-13",
])
def test_insdc_date_pattern_invalid(value):
    assert not INSDC_DATE_PATTERN.match(value)


@pytest.mark.parametrize("value, expected", [
    ("21-oct-1952", "21-Oct-1952"),           # 月名の大文字小文字だけ直し、書式は保つ
    ("OCT-1952", "Oct-1952"),
    ("mar-1955/feb-1956", "Mar-1955/Feb-1956"),
])
def test_fix_insdc_date_month_name_case(value, expected):
    assert fix_insdc_date(value) == expected


def test_insdc_date_pattern_matches_definitions_json():
    """definitions.json の collection_date.format_pattern は common/format.py の式と同じであること"""
    import json
    from pathlib import Path
    defs = json.loads((Path(__file__).resolve().parents[2] / "apps/ddbj/resources/definitions.json").read_text())
    cd = defs["qualifiers"]["collection_date"]
    assert cd["format_pattern"] == INSDC_DATE_REGEX
    assert cd["format_rule"]["level"] == "error"
