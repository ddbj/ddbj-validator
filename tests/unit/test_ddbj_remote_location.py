"""remote location（他の entry の accession.version を指す location）の扱い。

- ANN2140: remote location があれば WARNING（引用先は validator では見ないので、手で確かめてもらう印）
- get_introns_from_join: remote の part との継ぎ目は intron にしない
  （以前はありもしない intron を作り、AXS6810 / AXS6820 / ANN6840 が誤って出ていた）
"""
from types import SimpleNamespace

from Bio.Seq import Seq
from Bio.SeqFeature import SeqFeature
from Bio.SeqRecord import SeqRecord

from apps.ddbj.parser import _parse_location_string
from apps.ddbj.rules.annotation import ANN2140
from apps.ddbj.utils.location import get_introns_from_join, has_remote_part, remote_accessions


def _feature(loc, ftype="CDS", seq_len=120):
    return SeqFeature(_parse_location_string(loc, seq_length=seq_len), type=ftype)


def _record(features):
    rec = SeqRecord(Seq("a" * 120), id="seq1")
    rec.features = features
    return rec


def test_remote_accessions_in_written_order_without_duplicates():
    loc = _parse_location_string("join(AB000002.1:1..10,AB000001.1:1..10,AB000002.1:20..30,40..50)", seq_length=120)
    assert remote_accessions(loc) == ["AB000002.1", "AB000001.1"]
    assert has_remote_part(loc)


def test_no_remote_part():
    loc = _parse_location_string("join(1..30,61..120)", seq_length=120)
    assert remote_accessions(loc) == []
    assert not has_remote_part(loc)
    assert not has_remote_part(None)


def test_introns_skip_remote_junction():
    assert get_introns_from_join(_feature("join(AB000001.1:1..30,61..120)"), 120) == []
    assert get_introns_from_join(_feature("join(AB000001.1:1..30,37..120)"), 120) == []
    # remote の無い継ぎ目は今までどおり intron
    assert get_introns_from_join(_feature("join(1..30,61..120)"), 120) == [{"start": 30, "end": 60, "length": 30}]
    # remote と local が混ざっても、local 同士の継ぎ目だけを intron にする
    introns = get_introns_from_join(_feature("join(AB000001.1:1..30,41..60,81..120)"), 120)
    assert introns == [{"start": 60, "end": 80, "length": 20}]


def test_ann2140_warns_remote_location():
    rec = _record([_feature("join(AB000001.1:1..30,61..120)")])
    res = ANN2140().validate(rec, SimpleNamespace())
    assert len(res) == 1
    assert res[0]["rule"] == "ANN2140"
    assert res[0]["level"] == "warning"
    assert "(AB000001.1)" in res[0]["message"]
    assert res[0]["internal_ignore"] is True


def test_ann2140_ignores_local_location_and_operon():
    rec = _record([_feature("join(1..30,61..120)"),
                   _feature("join(AB000001.1:30..40,50..80)", ftype="operon")])
    assert ANN2140().validate(rec, SimpleNamespace()) == []
