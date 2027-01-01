"""内部 DB の参照は record API だけで引く（2027-01-01。直接 SQL の戻り先と `DDBJ_RECORD_API_ONLY` を消した）。

固定すること:
- `DatabaseManager` は taxonomy（g-actual）にしか接続しない
- record API に届かない（URL 未設定・接続できない・5xx）ときは `Unavailable` を投げ、
  `except Exception` に握りつぶされない。入口（main.py）がレポートを出さずに終了コード 3 で止める
- 形式の崩れた ID は record API が問い合わせ全体を 400 で断るので、1 件ずつ引き直して
  その ID だけ「存在しない」にする
- record API が判定できない ID（ADF の `A-GEAD-…` など、`id_type: null`）は
  「存在しない」「引用できない」と読まない（両方の集合に入れる＝スキップと同じ）
- MB / GEA / DRA が実在・引用可否を record API から context に入れる

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_required.py`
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
    """record API の URL を設定した record_api（名前は旧 only モードの名残）。"""
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    return record_api


# --- DatabaseManager ---------------------------------------------------------

def test_database_manager_has_only_taxonomy():
    """業務 DB（bp / bs / dra / gea / submitter）への接続口は無い。"""
    from common import db_manager
    dm = db_manager.DatabaseManager()
    for name in ("get_bp_conn", "get_bs_conn", "get_dra_conn", "get_gea_conn", "get_submitter_conn"):
        assert not hasattr(dm, name)
    assert hasattr(dm, "get_tax_conn")


def test_taxonomy_db_is_used(monkeypatch):
    from common import db_manager
    sentinel = object()
    monkeypatch.setattr(db_manager.psycopg2, "connect", lambda **k: sentinel)
    monkeypatch.setattr(db_manager.DatabaseManager, "_conns", {k: None for k in db_manager.DatabaseManager._conns})
    assert db_manager.DatabaseManager().get_tax_conn() is sentinel


# --- 届かないときは Unavailable -------------------------------------------------

def test_unavailable_is_not_swallowed_by_except_exception():
    """取得は各所で except Exception に包まれているので、Exception の外に置く。"""
    assert not issubclass(record_api.Unavailable, Exception)
    try:
        try:
            raise record_api.Unavailable("x")
        except Exception:
            pytest.fail("swallowed")
    except record_api.Unavailable:
        pass


def test_invalid_id_is_retried_one_by_one(only, monkeypatch):
    """形式の崩れた ID が混ざると 400 で全体が断られるので、1 件ずつ引き直す。"""
    calls = []

    def fake_get(url, params=None, timeout=None):
        ids = url.rsplit("/", 1)[1].split(",")
        calls.append(ids)
        if "SAMD1" in ids:
            return _Resp({"detail": {"error": "invalid_id", "message": "'SAMD1' is not a valid SAMD ID"}}, 400)
        return _Resp({"results": [{"id": i, "id_type": "biosample", "exists": True} for i in ids]})

    monkeypatch.setattr(only.requests, "get", fake_get)
    existing, citable = only.resolve_refs(None, ["SAMD1", "SAMD00000002"])
    assert calls == [["SAMD00000002", "SAMD1"], ["SAMD00000002"], ["SAMD1"]]
    assert existing == {"SAMD00000002"} and citable is None


def test_get_json_404_is_none(only, monkeypatch):
    monkeypatch.setattr(only.requests, "get", lambda url, **k: _Resp({"detail": {"error": "not_found"}}, 404))
    assert only._get_json("/api/dra/DRA999999/run") is None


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


def test_resolve_refs_failure_raises(only, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("refused")
    monkeypatch.setattr(only.requests, "get", boom)
    with pytest.raises(record_api.Unavailable, match="refused"):
        only.resolve_refs("acct", ["PRJDB1"])


def test_resolve_refs_5xx_raises(only, monkeypatch):
    monkeypatch.setattr(only.requests, "get", lambda *a, **k: _Resp({}, 503))
    with pytest.raises(record_api.Unavailable):
        only.resolve_refs("acct", ["PRJDB1"])


def test_resolve_refs_without_url_raises(monkeypatch):
    """URL 未設定なら参照を引けないので検証を止める。"""
    monkeypatch.delenv(record_api.BASE_URL_ENV, raising=False)
    with pytest.raises(record_api.Unavailable, match=record_api.BASE_URL_ENV):
        record_api.resolve_refs("acct", ["PRJDB1"])


def test_main_exits_3_without_a_report(monkeypatch, capsys):
    """入口は Unavailable を受けてレポートを出さずに終了コード 3 で止め、理由を最後の行に出す。"""
    import main as entry
    from apps.dra import cli as dra_cli

    def boom():
        raise record_api.Unavailable("DDBJ_RECORD_API_URL is not set")
    monkeypatch.setattr(dra_cli, "main", boom)
    monkeypatch.setattr(entry.sys, "argv", ["ddbj-validator", "dra"])
    with pytest.raises(SystemExit) as e:
        entry.main()
    assert e.value.code == 3
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith("[ERROR] record API unavailable") and "DDBJ_RECORD_API_URL" in last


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
    # BioSample 属性の突合は呼ばれることだけ確かめる（中身は test_record_api_magetab_attrs.py）
    called = []
    monkeypatch.setattr(cli, "_fetch_biosample_attrs", lambda *a: called.append(a))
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


def test_mb_api_failure_stops_the_validation(only, monkeypatch):
    from apps.metabobank import cli
    from apps.metabobank.context import ValidationContext

    def boom(*a, **k):
        raise ConnectionError("refused")
    monkeypatch.setattr(only.requests, "get", boom)
    ctx = ValidationContext(account="acct", skip_db=False, skip_ncbi=True, skip_auth=False)
    with pytest.raises(record_api.Unavailable):
        cli._fetch_db_refs(ctx, _mb_sub(["PRJDB1"], ["SAMD1"]), "acct")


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
    # ADF / DRA の組は別の関数（_fetch_adf_record_api / _fetch_dra_record_api）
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

def test_ddbj_internal_mode_uses_record_api(monkeypatch):
    """既定（内部 DB モード）は skip_db にならない（旧 only モードは -n と同じにしていた）。"""
    from apps.ddbj import cli
    monkeypatch.setenv("DDBJ_RECORD_API_ONLY", "1")   # 残っていても何も変えない
    args = argparse.Namespace(local=False, ncbi_api=False, skip_db=False, skip_ncbi=False,
                              skip_auth=False, jobs=1)
    skip_db, skip_ncbi, _auth, _jobs = cli._resolve_modes(args)
    assert skip_db is False and skip_ncbi is False
