"""GEA と DRA の連携（GEA_REF0002 の引き写し・REF0003 / 0004 / 0008・LC0004）を record API で引く（2026-12-31。段 2-4）。

`apps/gea/cli.dra_links_from_api` / `_fetch_dra_record_api` が
- 参照 DRR の登録を `/api/dra/run`、登録の全 run を `/api/dra/{DRA}/run`、
- 引用してよい登録を参照 DRR の `citable/check`（authorized）、
- DRX の library を `/api/dra/experiment`
から取り、直接 SQL（`apps/gea/db_meta.fetch_dra_*`）と同じ形で context に入れることを固定する。

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_gea_dra.py`
"""
import types

import pytest

from apps.gea import cli as gea_cli
from common import record_api
from common.magetab.model import Idf, Sdrf, Submission

RUNS = {
    "DRR000001": {"exists": True, "in_table": True, "dra_submission": "DRA000001",
                  "experiment": "DRX000001", "biosample": "SAMD00000001", "bioproject": "PRJDB1"},
    "DRR000003": {"exists": True, "in_table": True, "dra_submission": "DRA000002",
                  "experiment": "DRX000003", "biosample": "DRS000003", "bioproject": "PRJDB2"},
}
ROWS = [
    {"dra_submission": "DRA000001", "run": "DRR000001", "experiment": "DRX000001",
     "biosample": "SAMD00000001", "bioproject": "PRJDB1"},
    {"dra_submission": "DRA000001", "run": "DRR000002", "experiment": "DRX000002",
     "biosample": "SAMD00000002", "bioproject": "PRJDB1"},
    {"dra_submission": "DRA000002", "run": "DRR000003", "experiment": "DRX000003",
     "biosample": "DRS000003", "bioproject": "PRJDB2"},
]


def _sub(rows):
    idf = Idf()
    idf.fields, idf.field_order = {}, []
    header = ["Comment[SRA_RUN]", "Comment[SRA_EXPERIMENT]"]
    return Submission(idf=idf, sdrf=Sdrf(header=header, rows=rows))


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    monkeypatch.setattr(record_api, "dra_runs", lambda drrs: {d: RUNS[d] for d in drrs if d in RUNS})
    monkeypatch.setattr(record_api, "dra_submission_run_rows",
                        lambda subs: [r for r in ROWS if r["dra_submission"] in subs])
    # DRR000001（DRA000001）だけ account の所有か許可。DRR000003（DRA000002）は他人のもの
    monkeypatch.setattr(record_api, "check_refs",
                        lambda a, ids: record_api.RefCheck(set(ids), set(), {"DRR000001"} & set(ids), {}))
    return record_api


def test_links_cover_the_whole_submission(api):
    out = gea_cli.dra_links_from_api("acct", {"DRR000001", "DRR000003", "DRR9999999"})
    # 参照した登録の全 run（参照していない DRR000002 も入る＝REF0003 の材料）
    assert out["runs"] == {"DRR000001", "DRR000002", "DRR000003"}
    # DRS（旧登録の sample）は BioSample に数えない（SQL と同じ）
    assert out["biosamples"] == {"SAMD00000001", "SAMD00000002"}
    assert out["triples"]["DRR000001"] == {"drx": "DRX000001", "biosample": "SAMD00000001",
                                            "bioproject": "PRJDB1"}
    assert out["triples"]["DRR000003"]["biosample"] is None
    assert "DRR9999999" not in out["triples"]


def test_citable_is_only_from_submissions_the_account_may_cite(api):
    out = gea_cli.dra_links_from_api("acct", {"DRR000001", "DRR000003"})
    runs, samds, prjdbs = out["citable"]
    assert runs == {"DRR000001", "DRR000002"}
    assert samds == {"SAMD00000001", "SAMD00000002"}
    assert prjdbs == {"PRJDB1"}


def test_malformed_drr_is_not_sent(api, monkeypatch):
    sent = []
    monkeypatch.setattr(record_api, "dra_runs", lambda drrs: sent.append(set(drrs)) or {})
    gea_cli.dra_links_from_api("acct", {"DRR000001", "DRR12", "DRR01092403", "DRR00NONE"})
    assert sent == [{"DRR000001"}]


def test_citable_is_none_without_account(api):
    assert gea_cli.dra_links_from_api(None, {"DRR000001"})["citable"] is None


def test_api_failure_returns_none(api, monkeypatch):
    monkeypatch.setattr(record_api, "dra_submission_run_rows", lambda subs: None)
    assert gea_cli.dra_links_from_api("acct", {"DRR000001"}) is None


def test_fetch_fills_context_and_reports_done(api, monkeypatch):
    monkeypatch.setattr(record_api, "dra_experiment_library",
                        lambda drxs: {"DRX000001": {"library_source": "GENOMIC"}})
    ctx = types.SimpleNamespace(skip_auth=False)
    done = gea_cli._fetch_dra_record_api(ctx, _sub([["DRR000001", "DRX000001"]]), "acct")
    assert done == {"link": True, "lib": True}
    assert ctx.dra_experiment_library == {"DRX000001": {"library_source": "GENOMIC"}}
    assert ctx.dra_submission_runs == {"DRR000001", "DRR000002"}
    assert ctx.dra_citable_runs == {"DRR000001", "DRR000002"}
    assert set(ctx.dra_run_triples) == {"DRR000001"}


def test_fetch_without_account_reads_only_library(api, monkeypatch):
    monkeypatch.setattr(record_api, "dra_experiment_library", lambda drxs: {})
    monkeypatch.setattr(record_api, "dra_runs", lambda drrs: pytest.fail("account が無いのに引いた"))
    ctx = types.SimpleNamespace(skip_auth=True)
    done = gea_cli._fetch_dra_record_api(ctx, _sub([["DRR000001", "DRX000001"]]), None)
    assert done == {"link": False, "lib": True}
    assert ctx.dra_experiment_library == {}


def test_library_wrapper_keeps_only_rows_in_table(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.setattr(record_api, "_results_by_id", lambda *a, **k: {
        "DRX000001": {"in_table": True, "library_source": "GENOMIC ", "library_layout": "PAIRED",
                      "library_selection": None},
        "DRX000002": {"in_table": False}})
    out = record_api.dra_experiment_library(["drx000001", "DRX000002", "SAMD1"])
    assert out == {"DRX000001": {"library_source": "GENOMIC", "library_selection": "",
                                 "library_strategy": "", "library_layout": "PAIRED",
                                 "instrument_model": ""}}


def test_submission_type_is_read_in_only_mode(monkeypatch):
    """only モードでも submission type は record API で引く（引かないと Other になり sequencing 限定ルールが止まる）。"""
    from apps.gea.context import ValidationContext
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.setenv(record_api.ONLY_ENV, "1")
    monkeypatch.setattr(record_api, "gea_submission_type", lambda acc: 1)
    idf = Idf()
    idf.fields, idf.field_order = {}, []
    ctx = ValidationContext(account="acct")
    gea_cli._fetch_db_submission_type(ctx, Submission(idf=idf, sdrf=None), "E-GEAD-1")
    mapping = ctx.definitions.get("db_submission_type_map", {})
    assert ctx.db_submission_type == mapping.get("1")
