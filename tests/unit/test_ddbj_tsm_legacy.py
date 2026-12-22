"""ddbj: TSM（次期 trad）で古いエントリを検証するための変更（2026-12-22）。

- PRIMARY feature（FF と同じ。location = TPA の範囲、primary = 元のエントリの範囲）を定義した。
  ANN2661 / ANN3021 にならないこと、primary の書式違いは ANN0185 になること。
- order() の location は ANN2020 のままだが ignore できる。ほかの ANN2020 は ignore 不可のまま。
- /replace="" （値が空）は欠失を表すので ANN2645 にしない。
"""
import json
import re
from pathlib import Path
from types import SimpleNamespace

from apps.ddbj.parser import parse_ddbj_submission
from apps.ddbj.rules.annotation import ANN2661, ANN3021

ROOT = Path(__file__).resolve().parents[2]
DEFS = json.loads((ROOT / "apps/ddbj/resources/definitions.json").read_text(encoding="utf-8"))
_FASTA = ">seq1\n" + "ATGC" * 30 + "\n//\n"


def _parse(lines):
    records, errors, _ = parse_ddbj_submission(_FASTA, "t.ann", lines)
    return records, errors


def _records_list(records):
    return list(records.values()) if isinstance(records, dict) else list(records)


def test_primary_feature_is_defined():
    records, _ = _parse([
        "seq1\tsource\t1..120\torganism\tHomo sapiens",
        "\t\t\tmol_type\tgenomic DNA",
        "\tPRIMARY\t1..60\tprimary\tcomplement(AL009227.1:28123..28182)",
        "\tPRIMARY\t61..120\tprimary\tCAAK02071183.1:1037..1096",
    ])
    ctx = SimpleNamespace(ddbj_dict=DEFS)
    for rec in _records_list(records):
        assert ANN2661().validate(rec, ctx) == []
        assert ANN3021().validate(rec, ctx) == []


def test_primary_qualifier_format():
    pat = re.compile(DEFS["qualifiers"]["primary"]["format_pattern"])
    assert DEFS["qualifiers"]["primary"]["format_rule"]["rule_id"] == "ANN0185"
    assert pat.match("AL009227.1:28123..28854")
    assert pat.match("complement(AABS01000378.1:21242..21309)")
    assert not pat.match("AL009227:28123..28854")          # version が無い
    assert not pat.match("complement(AL009227.1:1..10")    # 括弧が閉じていない
    feat = DEFS["features"]["PRIMARY"]
    assert "primary" in feat["mandatory_qualifiers"]
    assert "primary" in feat["singleton_qualifiers"]


def _ann2020(loc):
    _, errors = _parse([
        "seq1\tsource\t1..120\torganism\tHomo sapiens",
        "\t\t\tmol_type\tgenomic DNA",
        f"\tSTS\t{loc}\tstandard_name\tx",
    ])
    return [e for e in errors if e["rule"] == "ANN2020"]


def test_order_location_is_ignorable():
    errs = _ann2020("order(1..30,D14744.1:1..130)")
    assert errs and all(e["internal_ignore"] is True for e in errs)
    assert "'order' operator" in errs[0]["message"]


def test_other_location_error_is_not_ignorable():
    errs = _ann2020("join(join(1..10,20..30))")
    assert errs and all(e["internal_ignore"] is False for e in errs)


def test_empty_replace_is_not_missing_value():
    # /replace="" は欠失を表す正しい書き方。ANN2645（値が空）にしない
    records, errors = _parse([
        "seq1\tsource\t1..120\torganism\tHomo sapiens",
        "\t\t\tmol_type\tgenomic DNA",
        "\tvariation\t10\treplace\t",
        "\tmisc_difference\t20..21\treplace",
    ])
    assert [e for e in errors if e["rule"] == "ANN2645"] == []
    feats = [f for r in _records_list(records) for f in r.features if f.type in ("variation", "misc_difference")]
    assert feats and all(f.qualifiers.get("replace") == [""] for f in feats)


def test_other_empty_value_is_still_missing():
    _, errors = _parse([
        "seq1\tsource\t1..120\torganism\tHomo sapiens",
        "\t\t\tmol_type\tgenomic DNA",
        "\tvariation\t10\tnote\t",
    ])
    assert [e["rule"] for e in errors if e["rule"] == "ANN2645"] == ["ANN2645"]
