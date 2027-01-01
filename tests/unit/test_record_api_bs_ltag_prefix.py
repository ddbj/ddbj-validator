"""BioSample の locus_tag_prefix（BS_R0091）と cancel 済み sample（R0091 / R0102）を record API で引く（2026-12-31）。

直接 SQL の `fetch_registered_locus_tag_prefixes` / `fetch_cancelled_samples` と同じ形
（`{prefix: {SSUB}}` / `{sample_name, SAMD}`）を返し、biosample cli がそれを context に入れることを固定する。

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_bs_ltag_prefix.py`
"""
import types

import pytest

from apps.biosample import cli as bs_cli
from apps.biosample.context import ValidationContext
from common import record_api


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    return record_api


def test_ltag_prefix_usage_posts_only_well_formed_prefixes_and_keeps_used_ones(api, monkeypatch):
    seen = []

    def fake_post(url, json=None, timeout=None):
        seen.append((url, json))
        return _Resp({"results": [
            {"prefix": "ABC", "used": True, "submission_ids": ["SSUB000001", "SSUB000002"],
             "ids": ["SAMD00000001"], "excluded_submission_ids": []},
            {"prefix": "DEF", "used": False, "submission_ids": [], "ids": [],
             "excluded_submission_ids": ["SSUB000009"]},
        ]})

    monkeypatch.setattr(record_api.requests, "post", fake_post)
    got = api.biosample_ltag_prefix_usage(["ABC", " DEF ", "not applicable", "AB-1", ""])
    assert got == {"ABC": {"SSUB000001", "SSUB000002"}}
    # 形式外（空白・記号）は送らない（1 つでも混ざると record API はまとめて 400 を返す）
    assert seen == [("https://record.example/api/biosample/ltag_prefix", {"prefixes": ["ABC", "DEF"]})]


def test_ltag_prefix_usage_asks_1000_at_a_time(api, monkeypatch):
    sizes = []

    def fake_post(url, json=None, timeout=None):
        sizes.append(len(json["prefixes"]))
        return _Resp({"results": []})

    monkeypatch.setattr(record_api.requests, "post", fake_post)
    assert api.biosample_ltag_prefix_usage([f"P{i}" for i in range(2500)]) == {}
    assert sizes == [1000, 1000, 500]


def test_ltag_prefix_usage_without_prefixes_does_not_ask(api, monkeypatch):
    monkeypatch.setattr(record_api.requests, "post", lambda *a, **k: pytest.fail("asked"))
    assert api.biosample_ltag_prefix_usage(["not applicable", "", None]) == {}


def test_ltag_prefix_usage_failure_is_none(api, monkeypatch):
    monkeypatch.setattr(record_api.requests, "post", lambda *a, **k: _Resp({}, status=500))
    assert api.biosample_ltag_prefix_usage(["ABC"]) is None


def test_cancelled_samples_have_the_sql_shape(api, monkeypatch):
    seen = []

    def fake_get(url, params=None, timeout=None):
        seen.append((url, params))
        return _Resp({"submission_id": "SSUB000001", "exists": True, "results": [
            {"id": None, "sample_name": "Sample 1", "status_id": 5700},
            {"id": "SAMD00000002", "sample_name": "Sample 2", "status_id": 5600},
        ]})

    monkeypatch.setattr(record_api.requests, "get", fake_get)
    assert api.biosample_cancelled_samples("SSUB000001") == {"Sample 1", "Sample 2", "SAMD00000002"}
    assert seen[0][0] == "https://record.example/api/biosample/submission/SSUB000001/samples"
    assert seen[0][1]["status"] == "withdrawn,canceled"


def test_cancelled_samples_truncated_is_none(api, monkeypatch):
    monkeypatch.setattr(record_api.requests, "get",
                        lambda *a, **k: _Resp({"results": [], "truncated": True}))
    assert api.biosample_cancelled_samples("SSUB000001") is None


def _submission(*prefixes, submission_id="SSUB000003"):
    recs = [types.SimpleNamespace(attr_values=lambda name, p=p: [p] if name == "locus_tag_prefix" else [])
            for p in prefixes]
    return types.SimpleNamespace(records=recs, submission_id=submission_id)


def test_cli_fills_the_context_from_record_api_without_sql(api, monkeypatch):
    monkeypatch.setattr(record_api, "biosample_ltag_prefix_usage",
                        lambda ps: {p: {"SSUB000001"} for p in ps if p == "ABC"})
    monkeypatch.setattr(record_api, "biosample_cancelled_samples", lambda s: {"Sample 9"})

    def no_sql():
        pytest.fail("直接 SQL に戻った")

    monkeypatch.setattr("common.db_manager.DatabaseManager", no_sql)
    ctx = ValidationContext()
    bs_cli._fetch_registered_prefixes(ctx, _submission("ABC", "XYZ", "missing"))
    assert ctx.registered_locus_tag_prefixes == {"ABC": {"SSUB000001"}}
    assert ctx.cancelled_samples == {"Sample 9"}


def test_cli_in_record_api_only_mode_does_not_fall_back(api, monkeypatch):
    monkeypatch.setenv(record_api.ONLY_ENV, "1")
    monkeypatch.setattr(record_api, "biosample_ltag_prefix_usage", lambda ps: None)
    monkeypatch.setattr(record_api, "biosample_cancelled_samples", lambda s: None)
    monkeypatch.setattr("common.db_manager.DatabaseManager", lambda: pytest.fail("直接 SQL に戻った"))
    ctx = ValidationContext()
    bs_cli._fetch_registered_prefixes(ctx, _submission("ABC"))
    assert ctx.registered_locus_tag_prefixes == {}
    assert ctx.cancelled_samples == set()


# ---------------------------------------------------------------- BP_R0004（2026-12-31。段 2-2）
def test_account_project_names_have_the_sql_shape_and_add_own_umbrellas(api, monkeypatch):
    """`scope=own` と `scope=umbrella` を引き、umbrella は自分の（`scope=own`）行だけ足す。"""
    seen = []
    pages = {
        "own": {"results": [
            {"id": "PRJDB1", "scope": "own", "submission_id": "PSUB000001", "title": " T1 ",
             "detail": {"description": "D1 "}},
            {"id": "PRJDB2", "scope": "own", "submission_id": "PSUB000002", "title": "T2",
             "detail": {"description": None}},
        ]},
        "umbrella": {"results": [
            {"id": "PRJDB3", "scope": "own", "submission_id": "PSUB000003", "title": "U",
             "detail": {"description": "UD"}},
            {"id": "PRJDB9", "scope": "permitted", "submission_id": "PSUB000009", "title": "X",
             "detail": {"description": "Y"}},
        ]},
    }

    def fake_get(url, params=None, timeout=None):
        seen.append((url, params))
        return _Resp(pages[params["scope"]])

    monkeypatch.setattr(record_api.requests, "get", fake_get)
    assert api.account_project_names("acct") == [
        ("T1", "D1", "PRJDB1", "PSUB000001"),
        ("T2", "", "PRJDB2", "PSUB000002"),
        ("U", "UD", "PRJDB3", "PSUB000003"),
    ]
    assert all(u == "https://record.example/api/account/acct/bioproject" for u, _ in seen)
    assert {p["scope"] for _, p in seen} == {"own", "umbrella"}
    # 直接 SQL と同じく Withdrawn / Canceled だけを落とす
    assert all(p["status"] == "all" and p["exclude_status"] == "withdrawn,canceled"
               and p["include_description"] == "true" for _, p in seen)


def test_account_project_names_truncated_or_failed_is_none(api, monkeypatch):
    monkeypatch.setattr(record_api.requests, "get",
                        lambda *a, **k: _Resp({"results": [], "truncated": True}))
    assert api.account_project_names("acct") is None
    monkeypatch.setattr(record_api.requests, "get", lambda *a, **k: _Resp({}, status=500))
    assert api.account_project_names("acct") is None


def test_bp_cli_uses_record_api_for_r0004_without_sql(api, monkeypatch):
    from apps.bioproject import cli as bp_cli
    from apps.bioproject import db_meta as bp_db_meta
    monkeypatch.setattr(record_api, "account_project_names", lambda a: [("T", "D", "PRJDB1", "PSUB1")])
    monkeypatch.setattr(bp_db_meta, "fetch_account_project_names",
                        lambda c, a: pytest.fail("直接 SQL に戻った"))
    ctx = types.SimpleNamespace()
    sub = types.SimpleNamespace(records=[])
    bp_cli._fetch_db_meta(ctx, sub, "acct")
    assert ctx.project_names == [("T", "D", "PRJDB1", "PSUB1")]


def test_bp_cli_in_record_api_only_mode_does_not_fall_back(api, monkeypatch):
    from apps.bioproject import cli as bp_cli
    from apps.bioproject import db_meta as bp_db_meta
    monkeypatch.setenv(record_api.ONLY_ENV, "1")
    monkeypatch.setattr(record_api, "account_project_names", lambda a: None)
    monkeypatch.setattr(bp_db_meta, "fetch_account_project_names",
                        lambda c, a: pytest.fail("直接 SQL に戻った"))
    ctx = types.SimpleNamespace()
    bp_cli._fetch_db_meta(ctx, types.SimpleNamespace(records=[]), "acct")
    assert ctx.project_names == []
