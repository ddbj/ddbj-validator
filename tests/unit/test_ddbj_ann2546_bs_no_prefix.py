"""ANN2546: locus_tag があるのに参照する BioSample に locus_tag_prefix が無い（2026-12-25）。

bs_data は fetch が DB から引いた形を手で入れる（DB に無い・権限の無い BioSample は bs_data に入らない）。
"""
from apps.ddbj.context import ValidationContext
from apps.ddbj.parser import parse_ddbj_submission
from apps.ddbj.rules.annotation import ANN2546


def _ann(common_dblink="SAMD00000001", entry_dblink="", tags=("EPS_00001", "EPS_00002")):
    lines = ["COMMON\tDATATYPE\t\ttype\tWGS"]
    if common_dblink:
        lines.append(f"\tDBLINK\t\tbiosample\t{common_dblink}")
    if entry_dblink:
        lines.append(f"seq1\tDBLINK\t\tbiosample\t{entry_dblink}")
        lines.append("\tsource\t1..300\torganism\tEscherichia coli")
    else:
        lines.append("seq1\tsource\t1..300\torganism\tEscherichia coli")
    lines.append("\t\t\tmol_type\tgenomic DNA")
    pos = 1
    for t in tags:
        lines += [f"\tCDS\t{pos}..{pos + 89}\tlocus_tag\t{t}", "\t\t\tproduct\thypothetical protein"]
        pos += 100
    lines += ["seq2\tsource\t1..300\torganism\tEscherichia coli",
              "\t\t\tmol_type\tgenomic DNA",
              "\tCDS\t1..90\tlocus_tag\tEPS_00003",
              "\t\t\tproduct\thypothetical protein"]
    return lines


FASTA = ">seq1\n" + "A" * 300 + "\n//\n>seq2\n" + "A" * 300 + "\n//\n"


def _run(bs_data, ann_lines):
    ctx = ValidationContext()
    ctx.bs_data = bs_data
    records, _, _ = parse_ddbj_submission(FASTA, "a.ann", ann_lines, ctx.ddbj_dict)
    return ANN2546().validate_file(records, ctx)


def test_no_prefix_is_one_error_per_file():
    res = _run({"SAMD00000001": {"locus_tag_prefix": ""}}, _ann())
    assert len(res) == 1
    r = res[0]
    assert (r["rule"], r["level"], r["entry"]) == ("ANN2546", "error", "seq1")
    assert "(BioSample: 'SAMD00000001', prefix: 'EPS', Found: 'EPS_00001' and 2 others)" in r["message"]
    assert ANN2546().is_ignorable("ANN2546", "error")  # ignore 可


def test_prefix_registered_is_silent():
    assert _run({"SAMD00000001": {"locus_tag_prefix": "ECK12"}}, _ann()) == []


def test_biosample_not_in_db_is_silent():
    # DBLINK に無い、DB に無い・権限の無い BioSample は確かめられないので出さない
    assert _run({}, _ann()) == []
    assert _run({}, _ann(common_dblink="")) == []


def test_entry_dblink_takes_precedence():
    bs = {"SAMD00000001": {"locus_tag_prefix": ""}, "SAMD00000002": {"locus_tag_prefix": "EPS"}}
    # seq1 は prefix のある SAMD00000002 を参照、seq2 は COMMON の SAMD00000001（prefix 無し）
    res = _run(bs, _ann(entry_dblink="SAMD00000002"))
    assert len(res) == 1
    assert res[0]["entry"] == "seq2"
    assert "Found: 'EPS_00003')" in res[0]["message"]


def test_dfast_locus_left_to_ann2545():
    ann = _ann(tags=("LOCUS_00010",))
    # seq1 は LOCUS_ だけなので数えない。seq2 の EPS_ だけが出る
    res = _run({"SAMD00000001": {}}, ann)
    assert len(res) == 1 and res[0]["entry"] == "seq2"
