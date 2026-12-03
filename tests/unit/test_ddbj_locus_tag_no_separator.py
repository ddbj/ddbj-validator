"""`_` の無い locus_tag を BioSample の prefix 同期（ANN1130）が壊さないこと（2026-12-03、NSUB004280）。

以前は `_` が無いと tag 全体を prefix とみなし、BioSample の prefix と「不一致」として ID を捨てて
prefix だけに書き換えていた（`TAOKI000000100` → `TAOKI`。全 locus_tag が同じ値になった）。
ここでは ID が必ず残ること、`_` を補う autofix、重複を作る書き換えをしないこと、
-b の追加候補が tag 全体を prefix にしないこと、ANN2510 / ANN2540 の判定を固定する。
"""
from types import SimpleNamespace as NS

import apps.ddbj.autofix  # noqa: F401  sync.py の循環 import を避けるため先に読む
from apps.ddbj.biosample.sync import _propose_locus_tag_prefix_sync
from apps.ddbj.rules.annotation import ANN2510, ANN2540
from apps.ddbj.utils.locus_tag import add_locus_tag_separator, locus_tag_prefix, split_locus_tag


def _record(tags, rid="Contig1"):
    fs = [NS(type="CDS", qualifiers={"locus_tag": [t]}, line_number=i + 1, location=None) for i, t in enumerate(tags)]
    index = {}
    for f in fs:
        index.setdefault(f.qualifiers["locus_tag"][0], []).append(f)
    return NS(id=rid, features=fs, features_by_locus_tag=index,
              features_by_type={"CDS": fs})


def _renames(tags, bs_prefix="TAOKI", emit_additions=False):
    """{old: new} と warning の数、提案の一覧を返す。"""
    bs = {"SAMD1": {"locus_tag_prefix": bs_prefix}} if bs_prefix else {"SAMD1": {}}
    props, warns, _ = _propose_locus_tag_prefix_sync(_record(tags), "Contig1", ["SAMD1"], bs, "x.ann",
                                                     emit_additions=emit_additions)
    renames = {u["old_value"]: u["new_value"] for p in props for u in p["updates"]}
    return renames, len(warns), props


# --- 共通関数 ---

def test_split_locus_tag():
    assert split_locus_tag("TAOKI_000000100") == ("TAOKI", "000000100")
    assert split_locus_tag("KPSE29_LOCUS_1") == ("KPSE29", "LOCUS_1")
    assert split_locus_tag("TAOKI000000100") == (None, "TAOKI000000100")
    assert locus_tag_prefix("TAOKI000000100") is None


def test_add_locus_tag_separator():
    assert add_locus_tag_separator("TAOKI000000100", "TAOKI") == "TAOKI_000000100"
    assert add_locus_tag_separator("ABC000000100", "TAOKI") is None   # prefix で始まらない
    assert add_locus_tag_separator("TAOKI", "TAOKI") is None          # ID が無い
    assert add_locus_tag_separator("TAOKI-01", "TAOKI") is None       # ID が英数字でない
    assert add_locus_tag_separator("TAOKI_01", "TAOKI") is None       # もう `_` がある


# --- ANN1130 の prefix 同期 ---

def test_no_separator_keeps_id_and_adds_underscore():
    """NSUB004280 の形: ID を残して `_` を補う。prefix だけの値には決してしない。"""
    renames, warns, props = _renames(["TAOKI000000100", "TAOKI000000200"])
    assert renames == {"TAOKI000000100": "TAOKI_000000100", "TAOKI000000200": "TAOKI_000000200"}
    assert warns == 0                       # prefix の不一致ではない（形式の error は ANN2540）
    assert len(props) == 1                  # 1 つの提案にまとまる


def test_no_separator_not_starting_with_bs_prefix_is_left_alone():
    """prefix の切れ目が分からない tag は書き換えない。"""
    renames, warns, _ = _renames(["ABC000000100"])
    assert renames == {} and warns == 0


def test_wrong_prefix_with_separator_is_fixed_as_before():
    renames, warns, _ = _renames(["XYZ_1", "TAOKI_2"])
    assert renames == {"XYZ_1": "TAOKI_1"} and warns == 1


def test_rename_that_makes_a_duplicate_is_not_proposed():
    """書き換え先が既存の tag や、ほかの書き換え先と同じになるものは提案しない。"""
    renames, _, _ = _renames(["TAOKI0001", "TAOKI_0001", "XYZ_5", "ABC_5", "QQQ_9"])
    assert renames == {"QQQ_9": "TAOKI_9"}


def test_biosample_addition_does_not_take_whole_tag_as_prefix():
    """-b で BioSample に prefix が無いとき、`_` の無い tag 全体を prefix として足さない。"""
    _, _, props = _renames(["TAOKI000000100"], bs_prefix=None, emit_additions=True)
    assert props == []
    _, _, props = _renames(["TAOKI000000100", "TAOKI_2"], bs_prefix=None, emit_additions=True)
    assert [p["old_value"] for p in props] == ["TAOKI"]


# --- ANN2510 / ANN2540 ---

def test_ann2510_does_not_list_every_tag_without_separator():
    recs = {"COMMON": NS(id="COMMON"), "Contig1": _record(["TAOKI000000100", "TAOKI000000200", "TAOKI_3"])}
    assert ANN2510().validate_file(recs, NS()) == []


def test_ann2540_reports_missing_separator_for_short_and_long_tags():
    rule = ANN2540()
    for tag in ("KPSE2900010", "TAOKI001946400"):
        msgs = [r["message"] for r in rule.validate(_record([tag]), NS())]
        assert len(msgs) == 1 and "'_' is missing" in msgs[0], msgs
    assert rule.validate(_record(["TAOKI_001946400"]), NS()) == []
