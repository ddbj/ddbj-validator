"""ddbj の BioSample / DRA を record API で引く（2026-12-30）。

直接 SQL の `fetch_biosample_data` / `fetch_biosample_submitters` / `fetch_dra_refs` /
`fetch_dra_library_metadata` / `fetch_drr_status` と同じ形を返すことを固定する。

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_ddbj_refs.py`
"""
import pytest

from apps.ddbj.fetch import _dra_from_record_api
from common import record_api


class _Resp:
    def __init__(self, payload):
        self._payload, self.status_code = payload, 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    return record_api


def _serve(monkeypatch, payload, seen=None):
    def fake_get(url, params=None, timeout=None):
        if seen is not None:
            seen.append((url, params))
        return _Resp(payload)

    monkeypatch.setattr(record_api.requests, "get", fake_get)


def test_biosample_samples_have_the_sql_shape(api, monkeypatch):
    seen = []
    _serve(monkeypatch, {"results": [
        {"id": "SAMD00000001", "exists": True, "status_id": 5500,
         "attributes": {"organism": "Homo sapiens", "strain": "x"}},
        {"id": "SAMD99999999", "exists": False},
    ]}, seen)
    got = api.biosample_samples(["SAMD00000001", "SAMD99999999", "PRJDB1"])
    assert got == {"SAMD00000001": {"status_id": 5500, "organism": "Homo sapiens", "strain": "x"}}
    assert seen[0][0].endswith("/api/biosample/samples")
    assert seen[0][1] == {"ids": "SAMD00000001,SAMD99999999"}


def test_biosample_submitters_use_only_the_biosample_contacts(api, monkeypatch):
    _serve(monkeypatch, {"results": [{"id": "SAMD00000001", "submitters": [
        {"email": " a@x ", "first_name": "A", "last_name": "B", "source": "biosample:contact"},
        {"email": "c@x", "first_name": "C", "last_name": "D", "source": "submitterdb:contact"},
    ]}]})
    assert api.biosample_submitters(["SAMD00000001"]) == {
        "SAMD00000001": [{"email": "a@x", "first": "A", "last": "B"}]}


def test_dra_runs_drop_what_does_not_exist(api, monkeypatch):
    seen = []
    _serve(monkeypatch, {"results": [
        {"id": "DRR000001", "exists": True, "in_table": True, "bioproject": "PRJDB1",
         "biosample": "SAMD00000001", "experiment": "DRX000001", "library_source": "GENOMIC",
         "library_selection": "RANDOM", "library_strategy": "WGS", "instrument_model": "x"},
        {"id": "DRR000002", "exists": True, "in_table": False},
        {"id": "DRR9999999", "exists": False},
    ]}, seen)
    runs = api.dra_runs(["DRR000001", "DRR000002", "DRR9999999"])
    assert sorted(runs) == ["DRR000001", "DRR000002"]
    assert seen[0][0].endswith("/api/dra/run")

    refs, lib = _dra_from_record_api(runs)
    # 実在するが表に載らない run は、参照を空にして実在だけ残す（ANN0470 が「無い」と言わない）
    assert refs == {"DRR000001": {"PRJDB1", "SAMD00000001"}, "DRR000002": set()}
    assert lib == {"DRR000001": {"source": "GENOMIC", "selection": "RANDOM", "strategy": "WGS",
                                 "instrument_model": "x", "drx": "DRX000001"}}


def test_drr_statuses_follow_the_sql_rules(api, monkeypatch):
    _serve(monkeypatch, {"results": [
        {"id": "DRR000001", "exists": True, "detail": {"submission_status_id": 800}},
        {"id": "DRR000002", "exists": True,
         "detail": {"submission_status_id": 800, "was_public": True, "is_delete": True}},
        {"id": "DRR000003", "exists": True, "detail": {"submission_status_id": 1200}},
        # 新 DRA は番号を返さない。表示名から寄せる
        {"id": "DRR000004", "exists": True, "status": "Canceled", "detail": {}},
        {"id": "DRR000005", "exists": True, "status": "Private", "detail": {}},
        {"id": "DRR000006", "exists": False},
    ]})
    got = api.drr_statuses([f"DRR00000{i}" for i in range(1, 7)])
    assert got == {"DRR000001": 800, "DRR000002": 1100, "DRR000003": 1200,
                   "DRR000004": 1000, "DRR000005": "Private"}


def test_failure_raises(api, monkeypatch):
    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(record_api.requests, "get", boom)
    with pytest.raises(record_api.Unavailable):
        api.biosample_samples(["SAMD00000001"])
    with pytest.raises(record_api.Unavailable):
        api.dra_runs(["DRR000001"])


# ---------------------------------------------------------------- DRA_R0004 / R0009・GEA の submission type
def test_account_organization(api, monkeypatch):
    _serve(monkeypatch, {"exists": True, "organization": " Some Univ "})
    assert api.account_organization("acc") == (True, "Some Univ")
    _serve(monkeypatch, {"exists": False, "organization": None})
    assert api.account_organization("acc") == (True, None)


def test_account_dra_object_names_skip_studies_and_unissued_ids(api, monkeypatch):
    _serve(monkeypatch, {"truncated": False, "results": [
        {"id": "DRA000001", "kind": "submission", "alias": "acc-0001_Submission", "issued": True},
        {"id": "DRR000001", "kind": "run", "alias": "acc-0001_Run_0001", "issued": True},
        {"id": None, "kind": "experiment", "alias": "acc-0002_Experiment_0001", "issued": False},
        {"id": "DRP000001", "kind": "study", "alias": "acc-0001_Study", "issued": True},
    ]})
    assert api.account_dra_object_names("acc") == {
        "DRA000001", "acc-0001_Submission", "DRR000001", "acc-0001_Run_0001", "acc-0002_Experiment_0001"}


def test_account_dra_object_names_refuse_a_truncated_list(api, monkeypatch):
    _serve(monkeypatch, {"truncated": True, "results": []})
    assert api.account_dra_object_names("acc") is record_api._MISSING


def test_gea_submission_type(api, monkeypatch):
    _serve(monkeypatch, {"results": [
        {"id": "E-GEAD-500", "exists": True, "detail": {"submission_type_id": 2}}]})
    assert api.gea_submission_type("e-gead-500") == 2
    monkeypatch.setattr(record_api.requests, "get", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    with pytest.raises(record_api.Unavailable):
        api.gea_submission_type("E-GEAD-500")
