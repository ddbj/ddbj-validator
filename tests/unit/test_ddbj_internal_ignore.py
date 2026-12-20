"""ddbj: ignore できる error の印（JSON の `external`）が表（rule catalogue）と一致すること。

TSM は `external: false` の error で公開を止める。印はルールのクラスに持たせる（2026-12-18）。
- 自分の rule_id が ignore 不可: クラスに `internal_ignore = False`
- 1 クラスで複数の ID を出し、一部が ignore 不可: クラスの `non_ignorable_ids`
- クラスを通らない出し口: parser / preprocessor の定数、file_manager と auth の dict

下の EXPECTED は表（v DDBJ）の Internal ignore 列が false のもの + 表で空白の ERROR / FATAL のうち
ignore 不可と決めた ANN0010 / ANN0020 / ANN0422 / ANN2645（2026-12-18）。
ANN0225 は表で false だったが ignore 可に変えた（SUBMITTER の無い CON エントリが実在。2026-12-18）。
ルールを足したり表を変えたりしたら、表とここの両方を直す。
"""
import inspect
from pathlib import Path

import apps.ddbj.rules.annotation as annotation
import apps.ddbj.rules.cross as cross
import apps.ddbj.rules.definitions as definitions
import apps.ddbj.rules.division_datatype as division_datatype
import apps.ddbj.rules.entry_consistency as entry_consistency
import apps.ddbj.rules.sequence as sequence
from apps.ddbj.parser import NON_IGNORABLE_PARSE_RULES
from apps.ddbj.preprocessor import NON_IGNORABLE_PREPROCESS_RULES
from common.rules.base import BaseRule

EXPECTED = frozenset("""
ANN0010 ANN0020 ANN0040 ANN0050 AXS0060 AXS0070 SEQ0080 SEQ0085 SEQ0090 SEQ0100 SEQ0110
ANN0120 ANN0140 ANN0160 ANN0190 ANN0420 ANN0422 ANN0425 ANN0445 ANN0460 ANN0462
ANN0463 ANN0464 ANN0465 ANN0480 ANN0481 ANN0485 ANN0600 ANN0610 ANN0645 ANN0670 ANN0830
ANN0870 ANN0880 ANN0940 ANN1010 ANN1570 ANN1620 ANN2010 ANN2020 ANN2030 ANN2050 AXS2080
AXS2090 ANN2645 ANN2650 ANN2660 ANN2661 ANN3021 ANN3190 ANN3191 ANN4010 SEQ5050 AXS5090 ANN6090
""".split())

# クラスも定数も通らず、dict に直接 "internal_ignore": False を書いている出し口
DICT_SITES = {
    "ANN0010": "apps/ddbj/file_manager.py",
    "ANN0020": "apps/ddbj/file_manager.py",
    "ANN0422": "apps/ddbj/validate_worker.py",
    "ANN0463": "apps/ddbj/validate_worker.py",
    "ANN0481": "apps/ddbj/validate_worker.py",
}

ROOT = Path(__file__).resolve().parents[2]


def _rule_classes():
    for mod in (annotation, cross, definitions, division_datatype, entry_consistency, sequence):
        for _, cls in inspect.getmembers(mod, inspect.isclass):
            if issubclass(cls, BaseRule) and cls is not BaseRule and cls.__module__ == mod.__name__:
                yield cls


def _non_ignorable_from_code():
    ids = set()
    for cls in _rule_classes():
        if getattr(cls, "deprecated", False):
            continue
        if not cls.internal_ignore:
            ids.add(cls.rule_id)
        ids |= set(cls.non_ignorable_ids)
    ids |= NON_IGNORABLE_PARSE_RULES | NON_IGNORABLE_PREPROCESS_RULES
    return ids


def test_non_ignorable_ids_match_catalogue():
    code = _non_ignorable_from_code() | set(DICT_SITES)
    assert sorted(code - EXPECTED) == [], "表では ignore 可なのにコードは不可"
    assert sorted(EXPECTED - code) == [], "表では ignore 不可なのにコードに印が無い"


def test_dict_sites_mark_not_ignorable():
    for rid, path in DICT_SITES.items():
        src = (ROOT / path).read_text(encoding="utf-8")
        all_lines = src.splitlines()
        # 同じ行か次の行に "internal_ignore": False があること
        idx = [i for i, l in enumerate(all_lines) if f'"rule": "{rid}"' in l]
        assert idx, rid
        for i in idx:
            near = all_lines[i] + all_lines[i + 1]
            assert '"internal_ignore": False' in near, (rid, path)


def test_format_result_uses_class_mark():
    class Own(BaseRule):
        rule_id = "TST0001"
        internal_ignore = False

    class Multi(BaseRule):
        rule_id = "TST_MASTER"
        non_ignorable_ids = frozenset({"TST0002"})

    assert Own().format_result("e", "m")["internal_ignore"] is False
    # internal_ignore = False のクラスは、別の ID を出しても ignore 不可（patent の PAT_SEQUENCE）
    assert Own().format_result("e", "m", rule="TST0009")["internal_ignore"] is False
    assert Multi().format_result("e", "m", rule="TST0002")["internal_ignore"] is False
    assert Multi().format_result("e", "m", rule="TST0003")["internal_ignore"] is True
    assert Multi().format_result("e", "m")["internal_ignore"] is True
    # 呼び出し側から渡しても使わない（クラスの印だけで決める）
    assert Multi().format_result("e", "m", rule="TST0002", internal_ignore=True)["internal_ignore"] is False
