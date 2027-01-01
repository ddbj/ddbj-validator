"""SSUB 単位の全サンプル＋属性（-b の SSUB TSV、GEA / MB の sdrf2bs）を record API で引く（2026-12-31。段 2-5）。

`common/record_api.biosample_ssub` が `/api/biosample/samples`（SAMD → SSUB）と
`/api/biosample/submission/{ssub}/samples`（SSUB の全サンプル）から、直接 SQL の
旧直接 SQL の `fetch_biosample_ssub`（2027-01-01 に消した）と同じ形を組むことを固定する。

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_bs_ssub.py`
"""
import pytest

from common import record_api

SAMPLES = {"results": [
    {"id": "SAMD00000001", "sample_name": "s1", "status_id": 5500, "status": "Public",
     "package": "MIGS.ba", "package_group": "MIGS", "env_package": None,
     "attributes": [{"name": "sample_name", "value": "s1"}, {"name": "organism", "value": "E. coli"},
                    {"name": "strain", "value": None}]},
    {"id": None, "sample_name": "s2", "status_id": 5100, "status": "Unsubmitted",
     "package": "MIGS.ba", "package_group": "MIGS", "env_package": None,
     "attributes": [{"name": "sample_name", "value": "s2"}]},
]}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.setattr(record_api, "_results_by_id", lambda *a, **k: {
        "SAMD00000001": {"exists": True, "submission_id": "SSUB000001"},
        "SAMD99999999": {"exists": False}})
    asked = []

    def fake_get(path, params=None, label=""):
        asked.append(path)
        return SAMPLES
    monkeypatch.setattr(record_api, "_get_json", fake_get)
    return asked


def test_same_shape_as_sql(api):
    ssub_map, found = record_api.biosample_ssub(["samd00000001", "SAMD99999999", "PRJDB1"])
    assert found == {"SAMD00000001"}
    assert api == ["/api/biosample/submission/SSUB000001/samples"]
    s1, s2 = ssub_map["SSUB000001"]["samples"]
    assert s1["accession_id"] == "SAMD00000001" and s1["status_id"] == 5500
    assert (s1["package"], s1["package_group"], s1["env_package"]) == ("MIGS.ba", "MIGS", None)
    # 属性は登録の順（seq_no 順）を保つ。値の None もそのまま
    assert list(s1["attributes"].items()) == [("sample_name", "s1"), ("organism", "E. coli"), ("strain", None)]
    # accession 未発行のサンプルも入る（TSV は SSUB の全サンプルを並べる）
    assert s2["accession_id"] is None and s2["sample_name"] == "s2"


def test_truncated_returns_none(api, monkeypatch):
    monkeypatch.setattr(record_api, "_get_json", lambda *a, **k: {"truncated": True, "results": []})
    assert record_api.biosample_ssub(["SAMD00000001"]) is None


def test_truncated_submission_returns_none(api, monkeypatch):
    monkeypatch.setattr(record_api, "_results_by_id", lambda *a, **k: {
        "SAMD00000001": {"exists": True, "submission_id": "SSUB000001"}})
    monkeypatch.setattr(record_api, "_get_json", lambda *a, **k: {"results": [], "truncated": True})
    assert record_api.biosample_ssub(["SAMD00000001"]) is None


def test_no_samd_is_empty(api):
    assert record_api.biosample_ssub(["PRJDB1"]) == ({}, set())
