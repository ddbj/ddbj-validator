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
    ann, fasta, record_map = record_reader.write(record or _record(), tmp_path, "rec")
    return ann.read_text().splitlines(), fasta.read_text(), record_map


def _sections(lines):
    """entry 名 -> その entry の行（1 列目を除く）。"""
    sections, name = {}, None
    for line in lines:
        cols = line.split("\t")
        name = cols[0] or name
        sections.setdefault(name, []).append("\t".join(cols[1:]))
    return sections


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
    sections = _sections(lines)
    assert list(sections) == ["COMMON", "contig1", "contig2"]
    for name, expected in (
        ("COMMON", ["REFERENCE\t\ttitle\tA genome", "\t\tstatus\tIn Press", "\t\tyear\t2026", "\t\tstart_page\t10",
                    "COMMENT\t\tline\tfirst line", "\t\tline\tsecond line",
                    "DATE\t\thold_date\t20270131", "DATATYPE\t\ttype\tWGS", "DIVISION\t\tdivision\tBCT",
                    "DBLINK\t\tproject\tPRJDB1", "\t\tsequence read archive\tDRR000001"]),
        ("contig1", ["TOPOLOGY\t\tcircular", "CDS\t1..9\tproduct\thypothetical protein", "\t\tpseudo", "\t\tnote\ttwo lines"]),
        ("contig2", ["DBLINK\t\tbiosample\tSAMD00000001", "gene\t1..3"]),
    ):
        for line in expected:
            assert line in sections[name], (name, line)
    assert not any("DBLINK" in line or "gene" in line for line in sections["contig1"])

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


def test_a_third_party_set_is_typed_by_its_keywords_and_a_set_by_its_category():
    assert record_reader._datatype(["MGA"], None) == "MGA"
    assert record_reader._datatype(["TPA"], "TSA") == "TPA-TSA"
    assert record_reader._datatype(["TPA", "WGS"], None) == "TPA-WGS"
    assert record_reader._datatype(["TPA:assembly", "TSA"], None) == "TPA-TSA"
    assert record_reader._datatype(["TSA"], None) is None, "TSA は DIVISION"
    assert record_reader._datatype([], "WGS") == "WGS"
    assert record_reader._datatype([], "GNM") is None


def test_a_set_by_its_category_alone_says_so_and_a_transcriptome_is_a_division(tmp_path):
    record = _record()
    record["sequences"]["keywords"] = []
    record["provenance"] = {"submission_category": "TSA"}
    for entry in record["sequences"]["entries"]:
        del entry["division"]
    lines, _, record_map = _write(tmp_path, record)

    at = lines.index("\tDIVISION\t\tdivision\tTSA")
    assert record_map["features"][record_map["rows"][at][0]] == "/provenance/submission_category"
    assert not any("DATATYPE" in line for line in lines)


def test_a_result_is_given_where_in_the_record_its_line_came_from(tmp_path):
    lines, _, record_map = _write(tmp_path)
    cds = next(i for i, line in enumerate(lines) if "\tCDS\t" in line) + 1
    source = lines.index("\tsource\t1..9\torganism\tEscherichia coli") + 1
    results = record_reader.annotate([
        {"rule": "X1", "line_number": cds, "qualifier": "note"},
        {"rule": "X2", "line_number": cds, "qualifier": ""},
        {"rule": "X3", "line_number": cds, "qualifier": "gene"},
        {"rule": "X4", "line_number": source, "qualifier": "geo_loc_name"},
        {"rule": "X5", "line_number": 1, "qualifier": "email"},
        {"rule": "X6", "line_number": None},
        # 配列の結果の行番号は FASTA のもの: .ann の行としては読まず、entry を指す
        {"rule": "SEQ0090", "line_number": 1, "feature_type": "sequence", "entry": "contig2"},
        # 前処理の結果は行をメッセージに書く
        {"rule": "ANN0040", "message": f"Non-ASCII characters detected. (Line {cds + 1})", "entry": "contig1"},
        {"rule": "X7", "entry": "contig1"},
    ], record_map)

    assert [r.get("record_path") for r in results] == [
        "/features/1/qualifiers/note/0",
        "/features/1",
        "/features/1",
        "/sequences/common_source/qualifiers/geo_loc_name/0",
        "/submission/submitters/0/email",
        None,
        "/sequences/entries/1",
        "/features/1/qualifiers/pseudo/0",
        "/sequences/entries/0",
    ]
    assert record_reader.read_map(tmp_path / "rec.ann") == record_map
    assert record_reader.read_map(tmp_path / "other.ann") is None


def test_a_qualifier_is_looked_for_in_its_own_feature_only(tmp_path):
    record = _record()
    record["sequences"]["keywords"] = ["WGS"]  # DATATYPE と KEYWORD は同じところから来る
    lines, _, record_map = _write(tmp_path, record)
    datatype = lines.index("\tDATATYPE\t\ttype\tWGS") + 1

    results = record_reader.annotate([{"rule": "X", "line_number": datatype, "qualifier": "keyword"}], record_map)

    assert results[0]["record_path"] == "/sequences/keywords"


def test_no_value_breaks_a_line(tmp_path):
    record = _record()
    record["submission"]["comments"] = ["page one\x0cpage two\n\n  \nlast\u2028line\n"]
    record["sequences"]["entries"][0]["source_features"][0]["source"]["qualifiers"]["note"] = [{"value": "a\tb\r\nc"}]
    record["features"][1]["type"] = "C\nDS"
    record["features"][1]["location"] = None
    record["features"][0]["qualifiers"] = {"no\nte": [{"value": 1}], "pseudo": "not a list"}
    record["sequences"]["publications"] = [{}]
    lines, _, record_map = _write(tmp_path, record)

    assert len(lines) == len(record_map["rows"])
    assert all(len(line.split("\t")) in (3, 4, 5) for line in lines)
    assert "\tCOMMENT\t\tline\tpage one page two" in lines and "\t\t\tline\tlast line" in lines
    assert "\t\t\tnote\ta b c" in lines
    assert "\tREFERENCE\t" in lines, "書くもののない feature も 3 列"
    assert [(f["rule"], f["record_path"]) for f in record_map["findings"]] == [("RCD0050", "/features/0/qualifiers/pseudo")]


def test_what_is_not_a_record_s_shape_is_refused_with_where(tmp_path):
    for change, where in (
        (lambda e: e.insert(0, "junk"), "/sequences/entries/0"),
        (lambda e: e[0].pop("alias"), "/sequences/entries/0/alias"),
        (lambda e: e[1].update(alias=None), "/sequences/entries/1/alias"),
        (lambda e: e[1].update(alias=["x"]), "/sequences/entries/1/alias"),
        (lambda e: e[1].update(alias="contig1"), "/sequences/entries/1/alias"),
        (lambda e: e[1].update(alias=' contig1"'), "/sequences/entries/1/alias"),
        (lambda e: e[1].update(alias=" "), "/sequences/entries/1/alias"),
    ):
        record = _record()
        change(record["sequences"]["entries"])
        with pytest.raises(record_reader.RecordError, match=where):
            record_reader.write(record, tmp_path, "rec")


def test_wrong_types_elsewhere_do_not_stop_the_writing(tmp_path):
    record = _record()
    entry = record["sequences"]["entries"][0]
    entry.update(division=["BCT"], accession=["A"], keywords=[1, None], comments=[3, "ok"], publications=["x", {"status": ["a"]}])
    record["submission"]["submitters"][1]["abbreviation"] = {"a": 1}
    record["submission"]["submitters"][0]["organizations"].append({"type": "consortium", "name": ["c"]})
    record["sequences"]["structured_comments"][0]["field_order"] = [["x"], "Genome Coverage"]
    record["features"] += ["junk", {"sequence_id": ["contig1"]}, {"sequence_id": "contig1", "type": 3, "location": {"a": 1}}]
    record["relations"] += ["junk", {"source": {"type": "entry", "alias": ["contig1"]}, "target": {"db": ["sra"], "id": 1}}]
    record["sequences"]["entries"][1]["sequence"] = "acgt\ud800"

    lines, _, record_map = _write(tmp_path, record)

    assert len(lines) == len(record_map["rows"])
    assert sorted(f["record_path"] for f in record_map["findings"]) == [
        "/features/2", "/features/3", "/features/4", "/sequences/entries/0/keywords"]


def test_what_cannot_be_written_is_reported_and_not_dropped_unsaid(tmp_path):
    record = _record()
    entries = record["sequences"]["entries"]
    entries.append({"alias": "scaffold1", "contig": {"components": []}})
    entries.append({"alias": "contig3"})
    entries[0]["keywords"] = ["GSC:MIxS"]
    entries[0]["structured_comments"] = [{"tagset_id": "Assembly-Data", "fields": {}}]
    record["features"].append({"sequence_id": "contig9", "type": "gene", "location": "1..3"})
    record["features"].append({"sequence_id": "contig3", "type": "gene", "location": "1..3"})
    lines, fasta, record_map = _write(tmp_path, record)

    assert sorted((f["rule"], f["level"], f["entry"], f["record_path"]) for f in record_map["findings"]) == [
        ("RCD0010", "error", "UNKNOWN", "/features/2"),
        ("RCD0020", "error", "contig3", "/sequences/entries/3/sequence"),
        ("RCD0030", "warning", "scaffold1", "/sequences/entries/2"),
        ("RCD0040", "warning", "contig1", "/sequences/entries/0/keywords"),
        ("RCD0040", "warning", "contig1", "/sequences/entries/0/structured_comments"),
    ]
    assert list(_sections(lines)) == ["COMMON", "contig1", "contig2"]
    assert fasta.count(">") == 2
    assert sum("KEYWORD" in line for line in lines) == 1 and sum("ST_COMMENT" in line for line in lines) == 1
    assert record_reader.annotate([], record_map) == record_map["findings"]


def test_what_would_be_read_as_something_else_is_not_written(tmp_path):
    record = _record()
    record["features"].append({"sequence_id": "contig1", "location": "1..9", "qualifiers": {"note": [{"value": "x"}]}})
    record["features"][1]["qualifiers"]["note"] = ["plain"]
    record["sequences"]["entries"][0]["division"] = "PLN"
    record["sequences"]["entries"][0]["source_features"].append("junk")
    record["sequences"]["entries"].append({"alias": " bare ", "sequence": "ac\ngt"})
    record["relations"].append({"source": {"type": "entry", "alias": "nope"}, "target": {"db": "biosample", "id": "SAMD1"}})
    record["relations"].append({"source": {"type": "sample", "alias": "nope"}, "target": {"db": "bioproject", "id": "PRJDB1"}})
    lines, fasta, record_map = _write(tmp_path, record)

    assert sorted((f["rule"], f["entry"], f["record_path"]) for f in record_map["findings"]) == [
        ("RCD0010", "contig1", "/features/2"),
        ("RCD0020", "bare", "/sequences/entries/2"),
        ("RCD0050", "ALL", "/relations/3/source"),
        ("RCD0050", "ALL", "/sequences/entries"),
        ("RCD0050", "contig1", "/features/1/qualifiers/note/0"),
        ("RCD0050", "contig1", "/sequences/entries/0/source_features/1"),
    ]
    assert not any(line.startswith("\t\t1..9") or "DIVISION" in line or "plain" in line for line in lines)
    assert fasta.count(">") == 2 and list(record_map["entries"]) == ["contig1", "contig2"]


def test_a_transcriptome_is_a_division_though_an_entry_says_none(tmp_path):
    record = _record()
    record["sequences"]["keywords"] = ["TSA"]
    record["sequences"]["entries"][0]["division"] = "TSA"
    del record["sequences"]["entries"][1]["division"]
    lines, _, record_map = _write(tmp_path, record)

    assert "\tDIVISION\t\tdivision\tTSA" in lines and not record_map["findings"]


def test_a_wrapped_sequence_is_one_and_an_alias_is_known_as_the_results_name_it(tmp_path):
    record = _record()
    record["sequences"]["entries"][1].update(alias=" contig2 ", sequence="tttt\naaaacc\n")
    record["features"][0]["sequence_id"] = " contig2 "
    _, fasta, record_map = _write(tmp_path, record)

    assert fasta.endswith("> contig2 \nttttaaaacc\n//\n")
    assert record_reader.annotate([{"rule": "SEQ0090", "entry": "contig2"}], record_map)[0]["record_path"] == "/sequences/entries/1"


def test_what_the_preprocessor_tidied_is_not_tidied_in_the_record(tmp_path):
    _, _, record_map = _write(tmp_path)
    results = record_reader.annotate([{"rule": "ANN0180", "level": "info", "is_cleanup": True, "message": "removed.", "entry": "ALL"}],
                                     record_map)

    assert results[0]["level"] == "warning" and "is_cleanup" not in results[0]
    assert "not changed" in results[0]["message"]


def test_a_relation_names_its_entry_once_by_alias_or_accession(tmp_path):
    record = _record()
    record["sequences"]["entries"][1]["accession"] = "contig2"  # TSUNAMI から来た record は alias が accession
    record["sequences"]["entries"][0]["accession"] = "LC000001"
    record["relations"].append({"source": {"type": "entry", "accession": "LC000001"}, "target": {"db": "sra", "id": "DRR000002"}})
    sections = _sections(_write(tmp_path, record)[0])

    assert [line for line in sections["contig2"] if "biosample" in line] == ["DBLINK\t\tbiosample\tSAMD00000001"]
    assert "DBLINK\t\tsequence read archive\tDRR000002" in sections["contig1"]


def test_an_entry_s_own_and_a_second_source(tmp_path):
    record = _record()
    entry = record["sequences"]["entries"][1]
    entry["submitters"] = [{"role": "submitter", "abbreviation": "Yata,T."}]
    entry["publications"] = [{"title": "Its own"}]
    entry["keywords"] = ["HTG"]
    record["sequences"]["keywords"] = []
    entry["source_features"].append({"location": "5..10", "source": {"qualifiers": {"focus": [{}]}}})
    record["projects"] = [{"locus_tag_prefix": [{"prefix": "ABC"}]}]
    record["features"][0]["locus_tag_id"] = "00010"
    lines = _sections(_write(tmp_path, record)[0])["contig2"]

    for line in ("SUBMITTER\t\tab_name\tYata,T.", "REFERENCE\t\ttitle\tIts own", "KEYWORD\t\tkeyword\tHTG",
                 "gene\t1..3\tlocus_tag\tABC_00010"):
        assert line in lines, line
    # /focus のある source が主: common_source はそちらに重なり、もう一方には重ならない
    at = lines.index("source\t5..10\torganism\tEscherichia coli")
    assert lines[at + 1:at + 5] == ["\t\tmol_type\tgenomic DNA", "\t\tstrain\tK-12", "\t\tgeo_loc_name\tJapan", "\t\tfocus"]
    assert lines[lines.index("source\t1..10\torganism\tEscherichia coli") + 2].startswith("source")


def test_the_source_of_the_whole_sequence_is_the_main_one_before_the_first(tmp_path):
    """ルールの main source（common.features.get_main_source）と同じもの: 全長の source が先頭より先。"""
    record = _record()
    entry = record["sequences"]["entries"][1]
    whole = entry["source_features"][0]
    entry["source_features"] = [{"location": "1..4", "source": {"organism": {"name": "Escherichia coli"}}}, whole]
    lines = _sections(_write(tmp_path, record)[0])["contig2"]

    assert lines[lines.index("source\t1..10\torganism\tEscherichia coli") + 1] == "\t\tmol_type\tgenomic DNA"
    assert lines[lines.index("source\t1..4\torganism\tEscherichia coli") + 1].startswith("source")


def test_the_report_says_where_in_the_record(tmp_path, monkeypatch):
    """CLI を通して: validation_report.json の messages に record_path が載り、fixed/ は作らない。"""
    import sys

    from apps.ddbj import cli

    path = tmp_path / "rec.json"
    record = _record()
    record["features"].append({"sequence_id": "contig9", "type": "gene", "location": "1..3"})
    path.write_text(json.dumps(record))
    monkeypatch.setattr(sys, "argv", ["ddbj", "-r", str(path), "-l", "--json", "-j", "1"])
    cli.main()

    report = json.loads((tmp_path / "reports" / "validation_report.json").read_text())
    by_rule = {m["id"]: m for m in report["messages"]}
    assert by_rule["RCD0010"]["record_path"] == "/features/2" and by_rule["RCD0010"]["level"] == "error"
    assert by_rule["RCD0010"]["external"] is False, "検証されなかったものがある、は ignore できない"
    assert by_rule["ANN1210"]["record_path"].startswith("/sequences/entries/")
    assert report["validity"] is False
    assert not (tmp_path / "fixed").exists() and not (tmp_path / "aa").exists()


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


def test_why_a_record_is_refused_is_said_on_one_line(tmp_path):
    """web api が返せるのは出力の最後の 1 行だけなので、理由は 1 行に収める。"""
    record = _record()
    record["sequences"]["entries"] += [dict(record["sequences"]["entries"][0]) for _ in range(30)]
    with pytest.raises(record_reader.RecordError) as refused:
        _write(tmp_path, record)
    assert "\n" not in str(refused.value) and "ほか 10 件" in str(refused.value)
