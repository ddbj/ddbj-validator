"""速くするために短い経路を足した箇所が、元の書き方と同じ結果になることを確かめる。"""
import random
from types import SimpleNamespace

import pytest
from Bio.Data.CodonTable import TranslationError
from Bio.Seq import Seq
from Bio.SeqFeature import CompoundLocation, ExactPosition, FeatureLocation, SeqFeature
from Bio.SeqRecord import SeqRecord

from apps.ddbj.location_parser import LocationParseError, _parse_location_string
from apps.ddbj.parser import fasta_entry_name
from apps.ddbj.rules.annotation import ANN1250, ANN2100, ANTICODON_VALIDATOR
from apps.ddbj.rules.cross import CDS_TRANSLATION_VALIDATOR
from apps.ddbj.rules.entry_consistency import fasta_entry_names
from apps.ddbj.rules.sequence import SEQ5020
from apps.ddbj.utils.translation import translate_codons


def _record(seq, *features):
    rec = SeqRecord(Seq(seq), id="e1")
    rec.features = list(features)
    return rec


def _feature(ftype, location, **qualifiers):
    feat = SeqFeature(location, type=ftype)
    feat.qualifiers = {k: [v] for k, v in qualifiers.items()}
    return feat


# --- 翻訳 -------------------------------------------------------------------
@pytest.mark.parametrize("table_id", [1, 2, 4, 11, 25])
def test_translate_codons_is_the_same_as_biopython(table_id):
    rng = random.Random(table_id)
    for letters in ("acgt", "ACGTNRYKMSWBDHV", "acgun"):
        for _ in range(50):
            seq = "".join(rng.choices(letters, k=3 * rng.randrange(40)))
            assert translate_codons(seq, table_id) == str(Seq(seq).translate(table=table_id))


def test_translate_codons_keeps_the_errors_of_biopython():
    for _ in range(2):  # 失敗したコドンを覚えて 2 回目に通すことが無い
        with pytest.raises(TranslationError, match="Codon 'AT!' is invalid"):
            translate_codons("ATGAT!", 1)
        with pytest.raises(KeyError):
            translate_codons("ATG", 999)


# --- CDS の検査 -------------------------------------------------------------
@pytest.mark.parametrize("seq, rules", [
    ("atgaaataa", []),
    ("atgtaaaaataa", ["AXS6060"]),
    ("atgnnntaa", ["AXS6030"]),
    ("atgaaa", ["AXS6050"]),
    ("aaaaaataa", ["AXS6040"]),
    ("atgtaannnaaa", ["AXS6050", "AXS6060", "AXS6030"]),
])
def test_cds_translation_rules(seq, rules):
    rec = _record(seq, _feature("CDS", FeatureLocation(0, len(seq), 1), transl_table="1"))
    results = CDS_TRANSLATION_VALIDATOR().validate(rec, SimpleNamespace(tax_data={}))
    assert [r["rule"] for r in results] == rules


# --- location ---------------------------------------------------------------
@pytest.mark.parametrize("strand", [1, -1])
def test_simple_range(strand):
    loc = _parse_location_string("3..10", seq_length=20, default_strand=strand)
    assert (type(loc.start), type(loc.end)) == (ExactPosition, ExactPosition)
    assert (int(loc.start), int(loc.end), loc.strand, loc.ref) == (2, 10, strand, None)


@pytest.mark.parametrize("text", ["0..5", "01..5", "5..010", "9..3", "1...5", "1..5..9", "1..5\n", "1.." + "9" * 5000])
def test_ranges_that_are_not_simple_go_the_old_way(text):
    if text == "1..5\n":
        assert int(_parse_location_string(text).end) == 5
        return
    with pytest.raises(LocationParseError):
        _parse_location_string(text)


# --- ANN2100 ----------------------------------------------------------------
def _pairwise(parts):
    return any(
        p.strand == q.strand and p.ref == q.ref and (int(p.end) == int(q.start) or int(q.end) == int(p.start))
        for i, p in enumerate(parts) for q in parts[i + 1:]
    )


def test_ann2100_is_the_same_as_comparing_every_pair():
    rng, hits = random.Random(1), 0
    for _ in range(500):
        parts = []
        for _ in range(rng.randrange(2, 5)):
            start = rng.randrange(12)
            parts.append(FeatureLocation(start, start + rng.randrange(4), rng.choice([1, 1, -1]),
                                         ref=rng.choice([None, None, "AB000001.1"])))
        found = ANN2100().validate(_record("a" * 20, _feature("CDS", CompoundLocation(parts))), None)
        assert bool(found) == _pairwise(parts), parts
        hits += bool(found)
    assert 0 < hits < 500


# --- FASTA の entry 名、両端の N --------------------------------------------
def test_fasta_entry_names_are_the_same_as_splitting_into_lines():
    rng = random.Random(2)
    pieces = [">", "a", " ", "\n", "\n>", "//", "\r\n", "\r", "\v", "\f", "\x1c", "\x85", "\u2028", ">b c"]
    for _ in range(5000):
        text = "".join(rng.choices(pieces, k=rng.randrange(12)))
        want = [fasta_entry_name(line) for line in text.splitlines() if line.startswith(">")]
        assert fasta_entry_names(text) == want, repr(text)


@pytest.mark.parametrize("seq, state", [
    ("nacgt", "begins"), ("acgtN", "ends"), ("Nan", "begins and ends"), ("n", "begins and ends"), ("anna", None), ("", None),
])
def test_seq5020(seq, state):
    results = SEQ5020().validate_file({"e1": _record(seq)}, None)
    assert [r["message"].split(" with 'N'")[0] for r in results] == ([f"Sequence {state}"] if state else [])


# --- 国名の表、anticodon ----------------------------------------------------
def test_ann1250_uses_the_tables_of_the_given_context():
    rule = ANN1250()
    rec = _record("a", _feature("source", FeatureLocation(0, 1, 1), geo_loc_name="japan:Shizuoka"))
    japan = SimpleNamespace(cv_terms={"countries": ["Japan"]})
    france = SimpleNamespace(cv_terms={"countries": ["France"]})
    assert rule.validate(rec, japan)[0]["new_value"] == "Japan:Shizuoka"
    assert "new_value" not in rule.validate(rec, france)[0]
    assert rule.validate(rec, japan)[0]["new_value"] == "Japan:Shizuoka"


def test_anticodon_needs_a_trna():
    context = SimpleNamespace(cv_terms={"amino_acids": {"Met": {"code": "M"}}}, tax_data={})
    bad = dict(anticodon="(pos:1..3,aa:Foo)")
    loc = FeatureLocation(0, 9, 1)
    assert ANTICODON_VALIDATOR().validate(_record("a" * 9, _feature("CDS", loc, **bad)), context) == []
    assert ANTICODON_VALIDATOR().validate(_record("a" * 9, _feature("tRNA", loc, **bad)), context)
