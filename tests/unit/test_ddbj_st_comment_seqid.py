"""ddbj: issue #25（ST_COMMENT）と #24（submitter_seqid）の対応（2026-12-25）。

- ANN0875: ST_COMMENT の項目の順序（tagset_id ごと）。autofix は行の並べ替え（reorder_lines）。
- ANN0877: Sequencing Technology のカンマ区切り → '; ' に autofix。
- ANN0878: Finishing Goal / Current Finishing Status は warning。
- Genome Coverage の 'Unknown' は ANN0185 にしない。
- ANN1840: WGS / TSA / TLS / CON 以外で submitter_seqid があれば error（file ごとに 1 件、autofix なし）。
"""
import json
import re
from pathlib import Path
from types import SimpleNamespace

from apps.ddbj.autofix.writer import write_autofix_to_file
from apps.ddbj.rules.annotation import ANN0875, ANN0877, ANN0878, ANN1820, ANN1840

ROOT = Path(__file__).resolve().parents[2]
DEFS = json.loads((ROOT / "apps/ddbj/resources/definitions.json").read_text(encoding="utf-8"))

_ST = [
    "COMMON\tST_COMMENT\t\ttagset_id\tGenome-Assembly-Data",
    "\t\t\tAssembly Name\tExample_v1",
    "\t\t\tAssembly Method\thifiasm v. 0.25.0",
    "\t\t\tGenome Coverage\t50.0x",
    "\t\t\tSequencing Technology\tOxford Nanopore PromethION",
    "seq1\tsource\t1..100\torganism\tEscherichia coli",
]


def _ctx(**kw):
    base = dict(ddbj_dict=DEFS, is_wgs=False, is_tsa=False, is_tls=False,
                active_datatypes=[], active_divisions=[])
    base.update(kw)
    return SimpleNamespace(**base)


def test_ann0875_detects_order_and_reorders(tmp_path):
    res = ANN0875().validate_file({}, _ctx(), ann_lines=_ST)
    assert len(res) == 1 and res[0]["rule"] == "ANN0875" and res[0]["level"] == "error"
    assert res[0]["new_value"] == "Assembly Method > Assembly Name > Genome Coverage > Sequencing Technology"
    out = tmp_path / "f.ann"
    write_autofix_to_file(_ST, res[0]["updates"], out)
    lines = out.read_text().splitlines()
    assert lines[0] == _ST[0]                       # tagset_id の行は動かさない
    assert [l.split("\t")[3] for l in lines[1:5]] == [
        "Assembly Method", "Assembly Name", "Genome Coverage", "Sequencing Technology"]
    assert lines[2] == "\t\t\tAssembly Name\tExample_v1"   # 値は行ごと移る


def test_ann0875_ok_orders():
    ok = [_ST[0], _ST[2], _ST[3], _ST[4]]          # Assembly Name が無いのは OK
    assert ANN0875().validate_file({}, _ctx(), ann_lines=ok) == []
    extra = [_ST[0], "\t\t\tDiploid\tNo", _ST[2], _ST[1], _ST[3], _ST[4]]   # 4 項目以外は問わない
    assert ANN0875().validate_file({}, _ctx(), ann_lines=extra) == []


def test_ann0875_no_autofix_with_duplicates():
    dup = [_ST[0], _ST[1], _ST[2], _ST[1], _ST[3]]
    res = ANN0875().validate_file({}, _ctx(), ann_lines=dup)
    assert len(res) == 1 and not res[0].get("autofix")


def _record(st_quals):
    feat = SimpleNamespace(type="ST_COMMENT", qualifiers=st_quals, line_number=1, original_location="")
    return SimpleNamespace(id="COMMON", features=[feat], features_by_type={"ST_COMMENT": [feat]})


def test_ann0877_comma_to_semicolon():
    res = ANN0877().validate(_record({"Sequencing Technology": ["Illumina NovaSeq, PacBio Revio"]}), _ctx())
    assert len(res) == 1 and res[0]["level"] == "warning"
    assert res[0]["new_value"] == "Illumina NovaSeq; PacBio Revio"
    assert ANN0877().validate(_record({"Sequencing Technology": ["Illumina NovaSeq; PacBio Revio"]}), _ctx()) == []


def test_ann0878_finishing_items():
    res = ANN0878().validate(_record({"Finishing Goal": ["Finished"], "Current Finishing Status": ["Finished"]}), _ctx())
    assert [r["qualifier"] for r in res] == ["Finishing Goal", "Current Finishing Status"]
    assert all(r["level"] == "warning" for r in res)


def test_genome_coverage_unknown_is_valid():
    pat = re.compile(DEFS["qualifiers"]["Genome Coverage"]["format_pattern"])
    assert pat.match("Unknown") and pat.match("50x") and pat.match("12.5x")
    assert not pat.match("unknown") and not pat.match("50")


def _seqid_records():
    feat = SimpleNamespace(type="source", qualifiers={"submitter_seqid": ["@@[entry]@@"]},
                           line_number=5, original_location="1..100")
    recs = {}
    for e in ("Chr01", "Chr02"):
        recs[e] = SimpleNamespace(id=e, features=[feat], features_by_type={"source": [feat]})
    return recs


def test_ann1840_outside_wgs_tsa_tls_con():
    res = ANN1840().validate_file(_seqid_records(), _ctx())
    assert len(res) == 1 and res[0]["level"] == "error" and not res[0].get("autofix")
    assert "2 entries" in res[0]["message"]
    assert ANN1840.internal_ignore is False


def test_ann1840_not_for_target_types():
    for kw in (dict(is_wgs=True), dict(is_tsa=True), dict(is_tls=True),
               dict(active_datatypes=["TLS"]), dict(active_divisions=["CON"])):
        assert ANN1840().validate_file(_seqid_records(), _ctx(**kw)) == []


def test_ann1820_still_skips_non_target():
    # ANN1820（重複）は対象外のデータでは見ない（ANN1840 が出すので二重に出さない）
    assert ANN1820().validate_file(_seqid_records(), _ctx()) == []
