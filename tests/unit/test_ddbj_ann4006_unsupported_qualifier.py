"""DATATYPE で禁止された source qualifier（submission_types の unsupported_qualifiers）は ANN4006（2026-12-17）。

以前は存在しないクラス DIVISION_QUALIFIER_VALIDATOR を参照し、仮の rule id "ANNXXXX" を出す作りだった。
今の definitions.json ではどの DATATYPE も unsupported_qualifiers が空でこの分岐を通らないため、
E2E fixture は作れない。compiled_rule に値を入れて分岐を直接確かめる。
"""
import copy

from apps.ddbj.context import ValidationContext
from apps.ddbj.parser import parse_ddbj_submission
from apps.ddbj.rules.division_datatype import DIV_TYPE_STATIC_VALIDATOR

ANN = (
    "COMMON\tDATATYPE\t\ttype\tWGS\n"
    "seq1\tsource\t1..8\torganism\tEscherichia coli\n"
    "\t\t\tmol_type\tgenomic DNA\n"
    "\t\t\tstrain\tK-12\n"
    "\t\t\tisolate\tx1\n"
)
FASTA = ">seq1\nACGTACGT\n//\n"


def _records(ctx):
    records, _, _ = parse_ddbj_submission(FASTA, "a.ann", ANN.splitlines(), ctx.ddbj_dict)
    return records


def _compiled(unsupported):
    return {"required_qualifiers": set(), "recommended_qualifiers": set(),
            "unsupported_qualifiers": set(unsupported)}


def test_unsupported_qualifier_reports_ann4006():
    ctx = ValidationContext(skip_db=True, skip_ncbi=True, skip_auth=True)
    rule = DIV_TYPE_STATIC_VALIDATOR()
    # 並びはアルファベット順（set の順に依らない）
    res = rule._check_source_qualifiers(_compiled({"strain", "isolate", "sex"}), _records(ctx), {"WGS"})
    assert [r["rule"] for r in res] == ["ANN4006", "ANN4006"]
    assert [r["level"].lower() for r in res] == ["error", "error"]
    assert [r["message"] for r in res] == [
        "The 'isolate' qualifier is not permitted for DATATYPE 'WGS'.",
        "The 'strain' qualifier is not permitted for DATATYPE 'WGS'.",
    ]
    assert all("ANNXXXX" not in str(r) for r in res)


def test_no_unsupported_qualifier_present():
    ctx = ValidationContext(skip_db=True, skip_ncbi=True, skip_auth=True)
    rule = DIV_TYPE_STATIC_VALIDATOR()
    res = rule._check_source_qualifiers(_compiled({"sex"}), _records(ctx), {"WGS"})
    assert res == []


def test_submission_type_definition_with_unsupported_does_not_crash():
    """submission_types に unsupported_qualifiers を足しても NameError で落ちない（旧実装は落ちた）。"""
    ctx = ValidationContext(skip_db=True, skip_ncbi=True, skip_auth=True)
    type_rules = copy.deepcopy(ctx.ddbj_dict.get("submission_types", {}))
    type_rules.setdefault("WGS", {})["unsupported_qualifiers"] = ["isolate"]
    rule = DIV_TYPE_STATIC_VALIDATOR()
    compiled = rule._compile_rule({"WGS"}, type_rules)
    res = rule._check_source_qualifiers(compiled, _records(ctx), {"WGS"})
    assert any(r["rule"] == "ANN4006" and "'isolate'" in r["message"] for r in res)
