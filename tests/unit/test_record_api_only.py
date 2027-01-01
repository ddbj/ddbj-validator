"""直接 SQL を使わないモード（`DDBJ_RECORD_API_ONLY`、B-2）のユニットテスト。

新システムの DB（Django 形式の新スキーマ）を向く validator（ddbj-apps dev 用の for-apps-dev）は
現行スキーマ前提の直接 SQL を投げられない。参照系は record API の ID 単位の問い合わせ
（`/api/account/{account}/citable/check?ids=` と `/api/id/{ids}`）で実在と引用可否だけを取り、
record API で引けないものはスキップする。

固定すること:
- 業務 DB（bp / bs / dra / gea / submitter）への接続は拒否し、taxonomy は許す
- record API が判定できない ID（ADF の `A-GEAD-…` など、`id_type: null`）は
  「存在しない」「引用できない」と読まない（両方の集合に入れる＝スキップと同じ）
- 取得に失敗したら None（ルールをスキップ）
- MB / GEA / DRA が実在・引用可否を record API から context に入れる
- BioSample は認証系をスキップ、ddbj は -n と同じく内部 DB を使わない

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_only.py`
"""
import argparse

import pytest

from common import record_api


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def _check_payload(rows):
    """citable/check の応答。rows = [(id, id_type, exists, citable), ...]"""
    return {"results": [{"id": i, "id_type": t, "exists": e, "citable": c} for i, t, e, c in rows]}


@pytest.fixture
def only(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.setenv(record_api.ONLY_ENV, "1")
    return record_api


# --- モード判定 ---------------------------------------------------------------

@pytest.mark.parametrize("val,expected", [("1", True), ("true", True), ("", False), ("0", False), ("no", False)])
def test_only_env(monkeypatch, val, expected):
    monkeypatch.setenv(record_api.ONLY_ENV, val)
    assert record_api.only() is expected


def test_only_unset(monkeypatch):
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    assert record_api.only() is False


# --- DatabaseManager ---------------------------------------------------------

def test_business_db_is_refused(only, monkeypatch):
    """業務 DB は接続を試みずに DirectSqlDisabled を投げる（呼び出し側は None に吸収する）。"""
    from common import db_manager
    called = []
    monkeypatch.setattr(db_manager.psycopg2, "connect", lambda **k: called.append(k) or object())
    monkeypatch.setattr(db_manager.DatabaseManager, "_conns", {k: None for k in db_manager.DatabaseManager._conns})
    dm = db_manager.DatabaseManager()
    for getter in (dm.get_bp_conn, dm.get_bs_conn, dm.get_dra_conn, dm.get_gea_conn, dm.get_submitter_conn):
        with pytest.raises(db_manager.DirectSqlDisabled):
            getter()
    assert called == []


def test_taxonomy_db_is_allowed(only, monkeypatch):
    """taxonomy は新システムと無関係の参照データなので接続してよい。"""
    from common import db_manager
    sentinel = object()
    monkeypatch.setattr(db_manager.psycopg2, "connect", lambda **k: sentinel)
    monkeypatch.setattr(db_manager.DatabaseManager, "_conns", {k: None for k in db_manager.DatabaseManager._conns})
    assert db_manager.DatabaseManager().get_tax_conn() is sentinel


def test_business_db_allowed_without_only(monkeypatch):
    """モードでなければ従来どおり接続する。"""
    from common import db_manager
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    sentinel = object()
    monkeypatch.setattr(db_manager.psycopg2, "connect", lambda **k: sentinel)
    monkeypatch.setattr(db_manager.DatabaseManager, "_conns", {k: None for k in db_manager.DatabaseManager._conns})
    assert db_manager.DatabaseManager().get_bp_conn() is sentinel


# --- resolve_refs -------------------------------------------------------------

def test_resolve_refs_with_account(only, monkeypatch):
    seen = {}

    def fake_get(url, params=None, timeout=None):
        seen["url"], seen["params"] = url, params
        return _Resp(_check_payload([
            ("PRJDB1", "bioproject", True, True),
            ("SAMD2", "biosample", True, False),      # 実在するが他人のもの
            ("SAMD9", "biosample", False, False),     # 存在しない
            ("A-GEAD-1", None, False, False),         # record API が形式を知らない
        ]))

    monkeypatch.setattr(only.requests, "get", fake_get)
    existing, citable = only.resolve_refs("acct", ["prjdb1", "SAMD2", "SAMD9", "A-GEAD-1", "DRR7"])
    assert seen["url"] == "https://record.example/api/account/acct/citable/check"
    assert set(seen["params"]["ids"].split(",")) == {"PRJDB1", "SAMD2", "SAMD9", "A-GEAD-1", "DRR7"}
    # 判定できない A-GEAD-1 と、結果に無い DRR7 は両方に入る（誤検知にしない）
    assert existing == {"PRJDB1", "SAMD2", "A-GEAD-1", "DRR7"}
    assert citable == {"PRJDB1", "A-GEAD-1", "DRR7"}


def test_resolve_refs_without_account_uses_id(only, monkeypatch):
    seen = {}

    def fake_get(url, params=None, timeout=None):
        seen["url"] = url
        return _Resp({"results": [{"id": "PRJDB1", "id_type": "bioproject", "exists": True},
                                  {"id": "PRJDB2", "id_type": "bioproject", "exists": False}]})

    monkeypatch.setattr(only.requests, "get", fake_get)
    existing, citable = only.resolve_refs(None, ["PRJDB1", "PRJDB2"])
    assert seen["url"] == "https://record.example/api/id/PRJDB1,PRJDB2"
    assert existing == {"PRJDB1"} and citable is None


def test_resolve_refs_chunks(only, monkeypatch):
    """ID が多いときは分けて問い合わせる（URL 長を抑える）。"""
    calls = []

    def fake_get(url, params=None, timeout=None):
        ids = params["ids"].split(",")
        calls.append(len(ids))
        return _Resp(_check_payload([(i, "biosample", True, True) for i in ids]))

    monkeypatch.setattr(only.requests, "get", fake_get)
    ids = [f"SAMD{i:08d}" for i in range(250)]
    existing, citable = only.resolve_refs("acct", ids)
    assert calls == [100, 100, 50]
    assert existing == set(ids) == citable


def test_resolve_refs_failure_is_none(only, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("refused")
    monkeypatch.setattr(only.requests, "get", boom)
    assert only.resolve_refs("acct", ["PRJDB1"]) == (None, None)


def test_resolve_refs_without_url_is_none(monkeypatch):
    """URL 未設定なら何も引けない＝スキップ。"""
    monkeypatch.delenv(record_api.BASE_URL_ENV, raising=False)
    assert record_api.resolve_refs("acct", ["PRJDB1"]) == (None, None)


def test_fetch_account(only, monkeypatch):
    monkeypatch.setattr(only.requests, "get", lambda url, **k: _Resp(
        {"results": [{"id": "ESUB000123", "id_type": "gea_submission", "exists": True, "account": "alice"}]}))
    assert only.fetch_account("ESUB000123") == "alice"


def test_fetch_account_missing(only, monkeypatch):
    monkeypatch.setattr(only.requests, "get", lambda url, **k: _Resp(
        {"results": [{"id": "E-GEAD-9", "id_type": "gea", "exists": False, "account": None}]}))
    assert only.fetch_account("E-GEAD-9") is None


# --- MetaboBank -----------------------------------------------------------------

def _mb_sub(bioprojects=(), biosamples=()):
    from common.magetab.model import Idf, Sdrf, Submission
    idf = Idf()
    idf.fields = {"Comment[BioProject]": list(bioprojects)}
    idf.field_order = ["Comment[BioProject]"]
    sdrf = Sdrf(header=["Comment[BioSample]"], rows=[[s] for s in biosamples])
    return Submission(idf=idf, sdrf=sdrf)


def _fake_resolve(existing, citable):
    """record_api.check_refs の代わり（authorized は citable と同じにする）。"""
    def f(account, ids):
        ids = {i.upper() for i in ids}
        c = citable & ids if account else None
        return record_api.RefCheck(existing & ids, c, c, {})
    return f


def test_mb_fills_existing_and_citable(only, monkeypatch):
    from apps.metabobank import cli
    from apps.metabobank.context import ValidationContext
    monkeypatch.setattr(only, "check_refs", _fake_resolve({"PRJDB1", "SAMD1"}, {"PRJDB1"}))
    # 直接 SQL の経路を通ったら失敗にする
    # BioSample 属性の突合は only モードでも record API で引く（2026-12-31。段 2-3）。
    # ここでは呼ばれることだけ確かめる（中身は test_record_api_magetab_attrs.py）
    called = []
    monkeypatch.setattr(cli, "_fetch_biosample_attrs", lambda *a: called.append(a))
    monkeypatch.setattr(cli, "_fetch_existing_refs", lambda *a: pytest.fail("direct SQL"))
    ctx = ValidationContext(account="acct", skip_db=False, skip_ncbi=True, skip_auth=False)
    cli._fetch_db_refs(ctx, _mb_sub(["PRJDB1", "PRJDB2"], ["SAMD1", "SAMD2"]), "acct")
    assert called
    assert ctx.existing_bioprojects == {"PRJDB1"} and ctx.existing_biosamples == {"SAMD1"}
    assert ctx.account_bioprojects == {"PRJDB1"} and ctx.account_biosamples == set()


def test_mb_skip_auth_fills_existing_only(only, monkeypatch):
    from apps.metabobank import cli
    from apps.metabobank.context import ValidationContext
    monkeypatch.setattr(only, "check_refs", _fake_resolve({"PRJDB1"}, {"PRJDB1"}))
    ctx = ValidationContext(account=None, skip_db=False, skip_ncbi=True, skip_auth=True)
    cli._fetch_db_refs(ctx, _mb_sub(["PRJDB1"]), None)
    assert ctx.existing_bioprojects == {"PRJDB1"}
    assert ctx.account_bioprojects is None


def test_mb_api_failure_leaves_none(only, monkeypatch):
    from apps.metabobank import cli
    from apps.metabobank.context import ValidationContext
    monkeypatch.setattr(only, "check_refs", lambda a, i: None)
    ctx = ValidationContext(account="acct", skip_db=False, skip_ncbi=True, skip_auth=False)
    cli._fetch_db_refs(ctx, _mb_sub(["PRJDB1"], ["SAMD1"]), "acct")
    assert getattr(ctx, "existing_bioprojects", None) is None
    assert ctx.account_bioprojects is None


# --- GEA --------------------------------------------------------------------------

def _gea_sub(prjdb="PRJDB1", samd="SAMD1", drr="DRR1", adf="A-GEAD-1"):
    from apps.gea.model import GeaSubmission, Idf
    from common.magetab.model import Sdrf
    idf = Idf()
    idf.fields = {"Comment[BioProject]": [prjdb]}
    idf.field_order = ["Comment[BioProject]"]
    sdrf = Sdrf()
    sdrf.header = ["Comment[BioSample]", "Comment[SRA_RUN]", "Array Design REF"]
    sdrf.rows = [[samd, drr, adf]]
    sub = GeaSubmission()
    sub.idf, sub.sdrf = idf, sdrf
    return sub


def test_gea_fills_existing_and_citable(only, monkeypatch):
    from apps.gea import cli
    from apps.gea.context import ValidationContext
    monkeypatch.setattr(only, "check_refs", _fake_resolve({"PRJDB1", "SAMD1"}, {"PRJDB1", "SAMD1"}))
    ctx = ValidationContext(account="acct", skip_db=False, skip_ncbi=True, skip_auth=False)
    cli._fetch_refs_record_api(ctx, _gea_sub(), "acct")
    assert ctx.existing_bioprojects == {"PRJDB1"}
    assert ctx.existing_biosamples == {"SAMD1"}
    assert ctx.existing_runs == set()           # DRR1 は存在しない → GEA_REF0009
    assert ctx.account_runs == set()
    # ADF / DRA の組は引かない（GEA_REF0005 / 0003 / 0004 はスキップ）
    assert ctx.array_designs_registered is None and ctx.dra_run_triples is None


def test_gea_ref0009_fires_only_for_missing(only, monkeypatch):
    """record API で実在しないと分かった Run だけが GEA_REF0009 になる。"""
    from apps.gea import cli
    from apps.gea.context import ValidationContext
    from apps.gea.rules.reference_db import GEA_REF0009
    monkeypatch.setattr(only, "check_refs", _fake_resolve({"PRJDB1", "SAMD1"}, set()))
    ctx = ValidationContext(account=None, skip_db=False, skip_ncbi=True, skip_auth=True)
    sub = _gea_sub()
    cli._fetch_refs_record_api(ctx, sub, None)
    res = GEA_REF0009().validate(sub, ctx)
    assert [r["message"] for r in res] == ["Referenced accession does not exist. (Run: 'DRR1')"]


def test_gea_account_from_record_api(only, monkeypatch):
    from apps.gea import cli
    monkeypatch.setattr(only, "fetch_account", lambda i: "alice" if i == "ESUB000001" else None)
    assert cli._account_from_gea_accession("ESUB000001") == "alice"


# --- DRA --------------------------------------------------------------------------

def test_dra_citable_from_check(only, monkeypatch):
    from apps.dra import cli
    from apps.dra.context import ValidationContext
    monkeypatch.setattr(only, "check_refs", _fake_resolve({"PRJDB1", "SAMD1", "DRR1"}, {"PRJDB1", "DRR1"}))
    ctx = ValidationContext(account="acct", skip_db=False, skip_ncbi=True, skip_auth=False)
    cli._fetch_citable_record_api(ctx, "acct", {"PRJDB1"}, {"SAMD1"}, {"drr1"})
    assert ctx.account_bioprojects == {"PRJDB1"}
    assert ctx.account_biosamples == set()
    assert ctx.account_runs == {"DRR1"}


# --- ddbj ---------------------------------------------------------------------------

def test_ddbj_internal_db_is_not_used(only, monkeypatch):
    """ddbj の DB 参照は record API に移していないので、-n と同じく内部 DB を使わない。"""
    from apps.ddbj import cli
    args = argparse.Namespace(local=False, ncbi_api=False, skip_db=False, skip_ncbi=False,
                              skip_auth=False, jobs=1)
    skip_db, skip_ncbi, _auth, _jobs = cli._resolve_modes(args)
    assert skip_db is True and skip_ncbi is False
