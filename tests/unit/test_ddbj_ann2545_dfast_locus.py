"""ANN2545: DFAST の既定 locus_tag prefix 'LOCUS' の出し分け（2026-12-22）。

BioSample の locus_tag_prefix が 1 つだけあれば WARNING（ANN1130 の autofix で置き換わる）、
無い・BioSample が無い・複数 prefix なら ERROR、DB を使わないモードは WARNING。
entry ごとに 1 件にまとめる。bs_data は fetch が DB から引いた形を手で入れる。
"""
from apps.ddbj.context import ValidationContext
from apps.ddbj.parser import parse_ddbj_submission
from apps.ddbj.rules.annotation import ANN2545


def _ann(common_dblink="", entry_dblink=""):
    lines = ["COMMON\tDATATYPE\t\ttype\tWGS"]
    if common_dblink:
        lines.append(f"\tDBLINK\t\tbiosample\t{common_dblink}")
    if entry_dblink:
        lines.append(f"seq1\tDBLINK\t\tbiosample\t{entry_dblink}")
        lines.append("\tsource\t1..300\torganism\tEscherichia coli")
    else:
        lines.append("seq1\tsource\t1..300\torganism\tEscherichia coli")
    lines += [
        "\t\t\tmol_type\tgenomic DNA",
        "\tCDS\t1..90\tlocus_tag\tLOCUS_00010",
        "\t\t\tproduct\thypothetical protein",
        "\tCDS\t100..189\tlocus_tag\tLOCUS_00020",
        "\t\t\tproduct\thypothetical protein",
        "\tCDS\t200..289\tlocus_tag\tLOCUS_00030",
        "\t\t\tproduct\thypothetical protein",
        "seq2\tsource\t1..300\torganism\tEscherichia coli",
        "\t\t\tmol_type\tgenomic DNA",
        "\tCDS\t1..90\tlocus_tag\tABC_00010",
        "\t\t\tproduct\thypothetical protein",
    ]
    return lines


FASTA = ">seq1\n" + "A" * 300 + "\n//\n>seq2\n" + "A" * 300 + "\n//\n"


def _run(ctx, ann_lines):
    records, _, _ = parse_ddbj_submission(FASTA, "a.ann", ann_lines, ctx.ddbj_dict)
    return ANN2545().validate_file(records, ctx)


def test_bs_prefix_one_is_warning_grouped_per_entry():
    ctx = ValidationContext()
    ctx.bs_data = {"SAMD00000001": {"locus_tag_prefix": "ECK12"}}
    res = _run(ctx, _ann(common_dblink="SAMD00000001"))
    # LOCUS_ を使う entry は seq1 だけ。3 行あっても 1 件にまとめる
    assert len(res) == 1
    r = res[0]
    assert (r["rule"], r["entry"], r["level"]) == ("ANN2545", "seq1", "warning")
    assert "BioSample locus_tag_prefix 'ECK12'" in r["message"]
    assert "(Found: 'LOCUS_00010' and 2 others)" in r["message"]


def test_entry_dblink_takes_precedence_over_common():
    ctx = ValidationContext()
    ctx.bs_data = {"SAMD00000001": {"locus_tag_prefix": "ECK12"}, "SAMD00000002": {}}
    res = _run(ctx, _ann(common_dblink="SAMD00000001", entry_dblink="SAMD00000002"))
    assert [r["level"] for r in res] == ["error"]


def test_no_prefix_is_error():
    ctx = ValidationContext()
    ctx.bs_data = {"SAMD00000001": {"locus_tag_prefix": " "}}
    res = _run(ctx, _ann(common_dblink="SAMD00000001"))
    assert [r["level"] for r in res] == ["error"]
    assert "Register a locus_tag_prefix in BioSample" in res[0]["message"]


def test_no_biosample_or_not_in_db_is_error():
    ctx = ValidationContext()
    assert [r["level"] for r in _run(ctx, _ann())] == ["error"]
    # DB に無い・権限の無い BioSample（fetch が bs_data から外す）も ERROR
    assert [r["level"] for r in _run(ctx, _ann(common_dblink="SAMD00000009"))] == ["error"]


def test_multiple_prefixes_is_error():
    ctx = ValidationContext()
    ctx.bs_data = {"SAMD00000001": {"locus_tag_prefix": "AAA"}, "SAMD00000002": {"locus_tag_prefix": "BBB"}}
    lines = _ann(common_dblink="SAMD00000001")
    lines.insert(2, "\t\t\tbiosample\tSAMD00000002")
    assert [r["level"] for r in _run(ctx, lines)] == ["error"]


def test_skip_db_is_warning_with_legacy_message():
    ctx = ValidationContext(skip_db=True, skip_ncbi=True, skip_auth=True)
    res = _run(ctx, _ann())
    assert [r["level"] for r in res] == ["warning"]
    assert res[0]["message"].startswith(ANN2545.description)
