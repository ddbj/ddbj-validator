"""GEA・MB の BioSample 属性の突合（GEA_BS0001-0003 / MB_SR0021-0023）を record API で引く（2026-12-31。段 2-3）。

`common/magetab/biosample.fetch_attrs_gated` が
- allowed（account 所有 ∪ 許可）を `citable/check` の authorized から、
- 属性を `/api/biosample/samples` から（allowed で絞った SAMD だけ）
取り、旧直接 SQL と同じ形で context に入れることを固定する。

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_magetab_attrs.py`
"""
import types

import pytest

from common import record_api
from common.magetab import biosample as mbs
from common.magetab.model import Idf, Sdrf, Submission

COLS = ("Comment[BioSample]",)


def _sub(*samds):
    idf = Idf()
    idf.fields, idf.field_order = {}, []
    return Submission(idf=idf, sdrf=Sdrf(header=["Comment[BioSample]"], rows=[[s] for s in samds]))


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    return record_api


def _check(authorized):
    return lambda account, ids: record_api.RefCheck(set(ids), set(), set(authorized), {})


def test_attrs_are_read_only_for_allowed_samds(api, monkeypatch):
    asked = []
    monkeypatch.setattr(record_api, "check_refs", _check({"SAMD00000001"}))

    def fake_samples(samds):
        asked.append(list(samds))
        return {"SAMD00000001": {"status_id": 5500, "organism": "Homo sapiens"}}

    monkeypatch.setattr(record_api, "biosample_samples", fake_samples)
    ctx = types.SimpleNamespace()
    mbs.fetch_attrs_gated(ctx, _sub("SAMD00000001", "SAMD00000002"), "acct", COLS, "w",
                          share_account_biosamples=True)
    assert ctx.allowed_biosamples == {"SAMD00000001"}
    assert ctx.account_biosamples == {"SAMD00000001"}
    # 他人の SAMD00000002 の属性は引かない。status_id は属性に混ぜない
    assert asked == [["SAMD00000001"]]
    assert ctx.biosample_attrs == {"SAMD00000001": {"organism": "Homo sapiens"}}


def test_without_account_there_is_no_gate(api, monkeypatch):
    monkeypatch.setattr(record_api, "check_refs", lambda *a: pytest.fail("account 無しで照会した"))
    monkeypatch.setattr(record_api, "biosample_samples",
                        lambda s: {x: {"status_id": 5500, "strain": "A"} for x in s})
    ctx = types.SimpleNamespace()
    mbs.fetch_attrs_gated(ctx, _sub("SAMD00000001", "SAMD00000002"), None, COLS, "w")
    assert ctx.allowed_biosamples is None
    assert set(ctx.biosample_attrs) == {"SAMD00000001", "SAMD00000002"}


def test_failure_stops_the_validation(api, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("refused")
    monkeypatch.setattr(record_api.requests, "get", boom)
    ctx = types.SimpleNamespace()
    with pytest.raises(record_api.Unavailable):
        mbs.fetch_attrs_gated(ctx, _sub("SAMD00000001"), "acct", COLS, "w")
