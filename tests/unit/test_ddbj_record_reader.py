"""DDBJ Record（v3 JSON）の Trad を .ann と FASTA に書き出す（apps/ddbj/record_reader.py）。

書き出した .ann が ddbj のパーサにそのまま読めること、行が Record のどこから来たかを
結果に付けられることを固定する。

実行: リポジトリルートで `.venv/bin/python -m pytest -m record tests/unit`
"""
import json

import pytest

from apps.ddbj import record_reader

# DDBJ Record 入力のテスト。既定では走らない（`pytest -m record`。README「DDBJ Record のテスト」）。
pytestmark = pytest.mark.record


def _record():
    return {
        "schema_version": "v3",
        "submission": {
            "hold_date": "2027-01-31",
            "comments": ["first line\nsecond line"],
            "submitters": [
                {"role": "contact", "name": "Hanako Mishima", "email": "hanako@example.org",
                 "organizations": [{"name": "Mishima Institute", "address": {"country": "Japan", "city": "Mishima",
                                                                             "street": "Yata 1111", "postal_code": "411-8540"}}]},
                {"role": "submitter", "abbreviation": "Mishima,H."}
            ]
        },
        "sequences": {
            "keywords": ["WGS", "STANDARD_DRAFT"],
            "common_source": {"organism": {"name": "Escherichia coli", "taxonomy_id": "562"}, "mol_type": "genomic DNA",
                              "qualifiers": {"strain": [{"value": "K-12"}], "geo_loc_name": [{"value": "Japan"}]}},
            "publications": [{"title": "A genome", "status": "in-press", "date": "2026-05-01", "journal": "J. Genomes",
                              "authors": [{"abbreviation": "Mishima,H."}], "pages_from": "10", "pages_to": "20"}],
            "structured_comments": [{"tagset_id": "Genome-Assembly-Data", "field_order": ["Genome Coverage"],
                                     "fields": {"Assembly Method": "Flye v. 2.9", "Genome Coverage": "100x"}}],
            "entries": [
                {"alias": "contig1", "division": "BCT", "topology": "circular", "sequence": "atgaaataa",
                 "source_features": [{"location": "1..9", "definition": ["@@[organism]@@ DNA"],
                                      "source": {"qualifiers": {"strain": [{"value": "MG1655"}]}}}]},
                {"alias": "contig2", "division": "BCT", "sequence": "ttttaaaacc",
                 "source_features": [{"location": "1..10", "source": {"organism": {"name": "Escherichia coli"},
                                                                      "mol_type": "genomic DNA"}}]}
            ]
        },
        "features": [
            {"sequence_id": "contig2", "type": "gene", "location": "1..3", "qualifiers": {}},
            {"sequence_id": "contig1", "type": "CDS", "location": "1..9",
             "qualifiers": {"product": [{"value": "hypothetical protein"}], "pseudo": [{}],
                            "note": [{"value": "one"}, {"value": "two\nlines"}]}}
        ],
        "relations": [
            {"type": "xref", "target": {"db": "bioproject", "id": "PRJDB1"}},
            {"type": "xref", "target": {"db": "insdc.sra", "id": "DRR000001"}},
            {"type": "xref", "source": {"type": "entry", "alias": "contig2"}, "target": {"db": "biosample", "id": "SAMD00000001"}}
        ]
    }


def _write(tmp_path, record=None):
    ann, fasta, paths = record_reader.write(record or _record(), tmp_path, "rec")
    return ann.read_text().splitlines(), fasta.read_text(), paths


def test_record_level_goes_to_common_and_entry_level_under_the_entry(tmp_path):
    lines, fasta, _ = _write(tmp_path)

    assert lines[:8] == [
        "COMMON\tSUBMITTER\t\tab_name\tMishima,H.",
        "\t\t\tcontact\tHanako Mishima",
        "\t\t\temail\thanako@example.org",
        "\t\t\tinstitute\tMishima Institute",
        "\t\t\tcountry\tJapan",
        "\t\t\tcity\tMishima",
        "\t\t\tstreet\tYata 1111",
        "\t\t\tzip\t411-8540",
    ]
    for expected in (
        "\tREFERENCE\t\ttitle\tA genome", "\t\t\tstatus\tIn Press", "\t\t\tyear\t2026", "\t\t\tstart_page\t10",
        "\tCOMMENT\t\tline\tfirst line", "\t\t\tline\tsecond line",
        "\tDATE\t\thold_date\t20270131", "\tDATATYPE\t\ttype\tWGS", "\tDIVISION\t\tdivision\tBCT",
        "\tDBLINK\t\tproject\tPRJDB1", "\t\t\tsequence read archive\tDRR000001",
        "contig1\tTOPOLOGY\t\tcircular",
        "contig2\tDBLINK\t\tbiosample\tSAMD00000001",
        "\tgene\t1..3",
        "\t\t\tpseudo",
        "\t\t\tnote\ttwo lines",
    ):
        assert expected in lines, expected

    # 構造化コメントは tagset_id が先、項目は field_order、残りは名前順
    at = lines.index("\tST_COMMENT\t\ttagset_id\tGenome-Assembly-Data")
    assert lines[at + 1:at + 3] == ["\t\t\tGenome Coverage\t100x", "\t\t\tAssembly Method\tFlye v. 2.9"]

    assert fasta == ">contig1\natgaaataa\n//\n>contig2\nttttaaaacc\n//\n"


def test_the_main_source_takes_what_the_common_source_says_and_its_own_over_it(tmp_path):
    lines, _, _ = _write(tmp_path)
    at = lines.index("\tsource\t1..9\torganism\tEscherichia coli")

    assert lines[at + 1:at + 5] == [
        "\t\t\tmol_type\tgenomic DNA",
        "\t\t\tgeo_loc_name\tJapan",
        "\t\t\tstrain\tMG1655",
        "\t\t\tff_definition\t@@[organism]@@ DNA",
    ]


def test_every_entry_circular_is_said_once_in_common(tmp_path):
    record = _record()
    record["sequences"]["entries"][1]["topology"] = "circular"
    lines, _, _ = _write(tmp_path, record)

    assert [line for line in lines if "TOPOLOGY" in line] == ["\tTOPOLOGY\t\tcircular"]


def test_a_third_party_set_is_typed_by_its_keywords_and_a_set_by_its_category(tmp_path):
    assert record_reader._datatype(["TPA", "WGS"], None) == "TPA-WGS"
    assert record_reader._datatype(["TPA:assembly", "TSA"], None) == "TPA-TSA"
    assert record_reader._datatype(["TSA"], None) is None, "TSA は DIVISION"
    assert record_reader._datatype([], "WGS") == "WGS"
    assert record_reader._datatype([], "GNM") is None


def test_a_result_is_given_where_in_the_record_its_line_came_from(tmp_path):
    lines, _, paths = _write(tmp_path)
    cds = next(i for i, line in enumerate(lines) if "\tCDS\t" in line) + 1
    source = lines.index("\tsource\t1..9\torganism\tEscherichia coli") + 1
    results = record_reader.annotate([
        {"rule": "X1", "line_number": cds, "qualifier": "note"},
        {"rule": "X2", "line_number": cds, "qualifier": ""},
        {"rule": "X3", "line_number": cds, "qualifier": "gene"},
        {"rule": "X4", "line_number": source, "qualifier": "geo_loc_name"},
        {"rule": "X5", "line_number": 1, "qualifier": "email"},
        {"rule": "X6", "line_number": None},
    ], paths)

    assert [r.get("record_path") for r in results] == [
        "/features/1/qualifiers/note/0",
        "/features/1",
        "/features/1",
        "/sequences/common_source/qualifiers/geo_loc_name/0",
        "/submission/submitters/0/email",
        None,
    ]
    assert record_reader.read_map(tmp_path / "rec.ann") == paths
    assert record_reader.read_map(tmp_path / "other.ann") is None


def test_what_is_written_is_read_by_the_parser_as_the_record_says(tmp_path):
    from apps.ddbj.parser import parse_ddbj_submission
    from apps.ddbj.preprocessor import preprocess_files

    ann, fasta, _ = record_reader.write(_record(), tmp_path, "rec")
    ann_lines, fasta_content, warnings = preprocess_files(str(ann), str(fasta))
    ddbj_dict = json.loads((record_reader.Path(record_reader.__file__).parent / "resources" / "definitions.json").read_text())
    records, errors, _ = parse_ddbj_submission(fasta_content=fasta_content, ann_path=str(ann), ann_lines=ann_lines,
                                               ddbj_dict=ddbj_dict)

    assert not warnings and not errors
    assert set(records) == {"COMMON", "contig1", "contig2"}
    cds = next(f for f in records["contig1"].features if f.type == "CDS")
    assert cds.qualifiers["note"] == ["one", "two lines"]
    assert "pseudo" in cds.qualifiers
    assert str(records["contig2"].seq) == "ttttaaaacc"


def test_what_is_no_trad_record_is_refused(tmp_path):
    path = tmp_path / "bs.json"
    path.write_text(json.dumps({"schema_version": "v3", "samples": []}))
    with pytest.raises(record_reader.RecordError):
        record_reader.load(path)
    path.write_text("{")
    with pytest.raises(record_reader.RecordError):
        record_reader.load(path)
