"""common.features.get_main_source / get_expected_transl_table の単体テスト（複数 source の main 決定）。"""
from types import SimpleNamespace

from Bio.SeqFeature import FeatureLocation

from common.features import get_expected_transl_table, get_main_source


def _src(start, end, quals=None, orig=None):
    f = SimpleNamespace(type="source", location=FeatureLocation(start - 1, end, strand=1),
                        qualifiers=dict(quals or {}))
    f.original_location = orig or f"{start}..{end}"
    return f


def _rec(seq_len, sources):
    return SimpleNamespace(id="e1", seq="a" * seq_len, features=sources,
                           features_by_type={"source": sources})


def test_explicit_focus_wins_over_full_length():
    s1 = _src(1, 100)
    s2 = _src(1, 50, {"focus": [""]})
    f, how = get_main_source(_rec(100, [s1, s2]))
    assert f is s2 and how == "explicit"


def test_transgenic_is_explicit():
    s1 = _src(1, 100)
    s2 = _src(1, 50, {"transgenic": [""]})
    assert get_main_source(_rec(100, [s1, s2])) == (s2, "explicit")


def test_full_length_first_in_ann_order():
    s1 = _src(1, 60)
    s2 = _src(1, 100)
    s3 = _src(1, 100)
    assert get_main_source(_rec(100, [s1, s2, s3])) == (s2, "full_length")


def test_partial_full_length_is_not_full_length():
    s1 = _src(1, 60)
    s2 = _src(1, 100, orig="<1..>100")
    assert get_main_source(_rec(100, [s1, s2])) == (s1, "first")


def test_no_full_length_uses_first():
    s1 = _src(1, 60)
    s2 = _src(1, 99)
    assert get_main_source(_rec(100, [s1, s2])) == (s1, "first")


def test_empty_sequence_skips_full_length():
    # CON（配列なし）は全長を決められないので最初の source
    s1 = _src(1, 60)
    s2 = _src(1, 100)
    assert get_main_source(_rec(0, [s1, s2])) == (s1, "first")


def test_no_source():
    assert get_main_source(_rec(100, [])) == (None, None)


TAX = {
    "A": {"status": "valid", "gen_code": 1, "mi_code": 2, "pl_code": 11},
    "B": {"status": "valid", "gen_code": 6, "mi_code": 4, "pl_code": 0},
}


def test_transl_table_uses_main_source():
    s1 = _src(1, 100, {"organism": ["A"]})
    s2 = _src(1, 50, {"organism": ["B"], "focus": [""]})
    assert get_expected_transl_table(_rec(100, [s1, s2]), TAX) == 6


def test_transl_table_organelles():
    def exp(org, organelle):
        return get_expected_transl_table(_rec(100, [_src(1, 100, {"organism": [org], "organelle": [organelle]})]), TAX)
    assert exp("A", "mitochondrion") == 2
    assert exp("A", "hydrogenosome") == 2
    assert exp("A", "plastid:chloroplast") == 11
    assert exp("A", "nitroplast") == 11
    assert exp("A", "chromatophore") == 11
    assert exp("A", "nucleomorph") == 1
    # plastid code が Taxonomy に無ければ 11
    assert exp("B", "plastid:chloroplast") == 11
    assert exp("B", "") == 6
