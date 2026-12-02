"""sequencing で全行に Run accession があれば、空の `Raw Data File` を `GEA_ADN0001` の error にしないこと。

sequencing の raw は DRA に登録済みで `Comment[SRA_RUN]` の Run accession で参照する。Submission Portal は
DRA タブで選んだ Run から SDRF を作り `Raw Data File` を空欄で配るので、そのまま上げると error になって
submit できなかった（2026-12-02、ddbj-apps からの依頼。staging の ESUB002808）。

ここでは依頼書の確かめ方の例 A〜D と、**sequencing 以外・Run の無い行があるときは従来どおり error**
であることを固定する。Run accession の判定は GEA_SR0003 と共通（`rows_with_run_accession`）。
"""
from apps.gea.context import ValidationContext
from apps.gea.model import GeaSubmission, Idf
from apps.gea.rules.nodes import GEA_ADN0001
from common.magetab.model import Sdrf


def _ids(header, rows, sub_type="Sequencing"):
    """SDRF を作って GEA_ADN0001 を回し、結果の一覧を返す（出れば 1 件）。"""
    idf = Idf()
    idf.fields = {"Comment[Submission Type]": [sub_type]}
    idf.field_order = ["Comment[Submission Type]"]
    sdrf = Sdrf()
    sdrf.header, sdrf.rows = header, rows
    sub = GeaSubmission()
    sub.idf, sub.sdrf = idf, sdrf
    ctx = ValidationContext(skip_db=True, skip_ncbi=True, skip_auth=True)
    return GEA_ADN0001().validate(sub, ctx)


H = ["Assay Name", "Comment[SRA_RUN]", "Raw Data File"]


def test_a_all_rows_have_run_accession_is_not_error():
    """A: 全行に DRR、Raw Data File は全行空 → 出さない（今回の依頼）。"""
    assert _ids(H, [["a1", "DRR000001", ""], ["a2", "DRR000002", ""]]) == []


def test_b_a_row_without_run_accession_is_error():
    """B: Run の無い行が空 → 出す。"""
    assert len(_ids(H, [["a1", "DRR000001", ""], ["a2", "", ""]])) == 1


def test_c_experiment_only_is_error():
    """C: DRX（Experiment）だけは Run accession ではない → 出す。"""
    assert len(_ids(H, [["a1", "DRX000001", ""], ["a2", "DRX000002", ""]])) == 1


def test_d_not_all_empty_is_not_error_as_before():
    """D: 全行空ではない → 今までどおり出さない。"""
    assert _ids(H, [["a1", "", "a.fastq.gz"], ["a2", "", ""]]) == []


def test_old_column_name_and_err_srr_count():
    """旧列名 `Comment[DRA Run]`、ERR / SRR も Run accession。"""
    header = ["Assay Name", "Comment[DRA Run]", "Raw Data File"]
    assert _ids(header, [["a1", "ERR000001", ""], ["a2", "SRR000002", ""]]) == []


def test_any_one_of_several_run_columns_is_enough():
    """Run 列が複数あるとき、行ごとにどれか 1 つに書いてあればよい。"""
    header = ["Comment[SRA_RUN]", "Comment[DRA Run]", "Raw Data File"]
    assert _ids(header, [["DRR000001", "", ""], ["", "DRR000002", ""]]) == []


def test_not_sequencing_is_error_as_before():
    """sequencing 以外は Run accession があっても今までどおり error（依頼の範囲は sequencing だけ）。"""
    rows = [["a1", "DRR000001", ""], ["a2", "DRR000002", ""]]
    for t in ("Microarray", "Xenium", "Other"):
        assert len(_ids(H, rows, sub_type=t)) == 1, t


def test_without_run_column_is_error_as_before():
    """Run 列が無い sequencing の SDRF は今までどおり error。"""
    assert len(_ids(["Assay Name", "Raw Data File"], [["a1", ""], ["a2", ""]])) == 1
