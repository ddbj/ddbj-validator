"""DRA_R0041 / R0015 の account BioProject 集合（2026-10-06）。

古い DRA 登録は外部参照許可（ext_permit）に PRJDA / PRJNA で登録されている。
- record-api があれば `?scope=citable`（own ＋ permitted。PRJDA / PRJNA も入る）を使う。
- API が None（未設定 / 失敗 / truncated）なら直 SQL にフォールバックし、
  そちらでも ext_permit の PRJ* をそのまま許可として通す。
"""
from types import SimpleNamespace

from apps.dra import cli, db_meta
from apps.dra.context import ValidationContext
from apps.dra.rules.account import DRA_R0015
from common import record_api


def _try(label, fn):
    return fn()


_DM = SimpleNamespace(get_bp_conn=lambda: None)


def _patch_dm(monkeypatch):
    """_fetch_db_meta の DatabaseManager を、どの接続も None を返す偽物に差し替える。"""
    import common.db_manager as dbm
    monkeypatch.setattr(dbm, "DatabaseManager", lambda: SimpleNamespace(
        get_dra_conn=lambda: None, get_bp_conn=lambda: None, get_bs_conn=lambda: None,
        get_submitter_conn=lambda: None))
    monkeypatch.setattr(db_meta, "fetch_submitter_center_name", lambda *a: None)
    monkeypatch.setattr(db_meta, "fetch_account_object_names", lambda *a: set())


def _dra_sub(study="PRJDA43375", sample="SAMN13091859"):
    exp = SimpleNamespace(study_ref=study, sample_ref=sample, label="e1")
    return SimpleNamespace(experiments=[exp], analyses=[])


def _ctx():
    return ValidationContext(account="makokuro", skip_db=False, skip_ncbi=True, skip_auth=False)


def test_uses_record_api_check_when_enabled(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    _patch_dm(monkeypatch)
    monkeypatch.setattr(record_api, "check_refs", lambda a, ids: record_api.RefCheck(
        set(ids), {"PRJDA43375"}, {"PRJDA43375"}, {}))
    for fn in ("fetch_account_bioprojects", "fetch_account_biosamples", "fetch_account_runs"):
        monkeypatch.setattr(db_meta, fn, lambda *a: (_ for _ in ()).throw(AssertionError("SQL は呼ばない")))
    ctx = _ctx()
    cli._fetch_db_meta(ctx, _dra_sub(), "makokuro")
    assert ctx.account_bioprojects == {"PRJDA43375"}
    assert ctx.account_biosamples == set()


def test_falls_back_to_sql_when_api_fails(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    _patch_dm(monkeypatch)
    monkeypatch.setattr(record_api, "check_refs", lambda a, ids: None)
    monkeypatch.setattr(db_meta, "fetch_account_bioprojects", lambda *a: {"PRJDB1"})
    monkeypatch.setattr(db_meta, "fetch_account_biosamples", lambda *a: {"SAMD1"})
    monkeypatch.setattr(db_meta, "fetch_account_runs", lambda *a: set())
    ctx = _ctx()
    cli._fetch_db_meta(ctx, _dra_sub(), "makokuro")
    assert ctx.account_bioprojects == {"PRJDB1"} and ctx.account_biosamples == {"SAMD1"}


def test_sql_only_when_api_disabled(monkeypatch):
    monkeypatch.delenv(record_api.BASE_URL_ENV, raising=False)
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    _patch_dm(monkeypatch)
    monkeypatch.setattr(record_api, "check_refs",
                        lambda *a: (_ for _ in ()).throw(AssertionError("API は呼ばない")))
    monkeypatch.setattr(db_meta, "fetch_account_bioprojects", lambda *a: {"PRJDB2"})
    monkeypatch.setattr(db_meta, "fetch_account_biosamples", lambda *a: set())
    monkeypatch.setattr(db_meta, "fetch_account_runs", lambda *a: set())
    ctx = _ctx()
    cli._fetch_db_meta(ctx, _dra_sub(), "makokuro")
    assert ctx.account_bioprojects == {"PRJDB2"}


def test_sql_permit_passes_prjda_and_prjna():
    # bp_conn 無し: PSUB の PRJDB 変換はできないが、PRJ* の許可はそのまま通る
    got = db_meta._psub_to_prjdb(None, {"PRJDA43375", "prjna45951", "PRJDB9", "PSUB000001"})
    assert got == {"PRJDA43375", "PRJNA45951", "PRJDB9"}


def test_r0015_passes_permitted_prjda():
    ctx = ValidationContext(account="makokuro", skip_db=False, skip_ncbi=True, skip_auth=False)
    ctx.account_bioprojects = {"PRJDA43375"}
    ana = SimpleNamespace(study_ref="PRJDA43375", label="makokuro-0006_Analysis_0001")
    sub = SimpleNamespace(analyses=[ana])
    assert DRA_R0015().validate(sub, ctx) == []
    ana.study_ref = "PRJDA99999"
    assert len(DRA_R0015().validate(sub, ctx)) == 1


# --- citable/check が判定できない他極の ID は一覧で補う（2026-12-29） ---

def _check_resp(rows):
    class R:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"results": rows}
    return R()


def test_unjudged_foreign_ids_use_citable_list(monkeypatch):
    """PRJNA / SAMN は citable/check で判定できない（id_type null）→ 一覧（permitted 込み）で判定する。"""
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    rows = [{"id": i, "id_type": None, "exists": False, "citable": False}
            for i in ("PRJNA45951", "PRJNA1", "SAMN13091859", "A-GEAD-1")]
    monkeypatch.setattr(record_api.requests, "get", lambda *a, **k: _check_resp(rows))
    lists = {"bioproject": {"PRJNA45951"}, "biosample": {"SAMN13091859"}}
    monkeypatch.setattr(record_api, "fetch_citable", lambda a, t: lists[t])
    chk = record_api.check_refs("makokuro", ["PRJNA45951", "PRJNA1", "SAMN13091859", "A-GEAD-1"])
    assert chk.citable == {"PRJNA45951", "SAMN13091859", "A-GEAD-1"}   # PRJNA1 は許可が無い
    assert chk.authorized == chk.citable


def test_unjudged_stay_citable_when_list_unavailable(monkeypatch):
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    rows = [{"id": "PRJNA1", "id_type": None, "exists": False, "citable": False}]
    monkeypatch.setattr(record_api.requests, "get", lambda *a, **k: _check_resp(rows))
    monkeypatch.setattr(record_api, "fetch_citable", lambda a, t: None)   # 失敗 / truncated
    assert record_api.check_refs("acct", ["PRJNA1"]).citable == {"PRJNA1"}


def test_authorized_ignores_umbrella_and_status(monkeypatch):
    """umbrella や引用できない status は「権限が無い」ではない（ANN0463 / BS_R0006 にしない）。"""
    monkeypatch.setenv(record_api.BASE_URL_ENV, "https://record.example/")
    rows = [
        {"id": "PRJDB1", "id_type": "bioproject", "exists": True, "citable": False, "scope": None,
         "reason": "This is an umbrella project; it cannot be linked to data directly."},
        {"id": "SAMD1", "id_type": "biosample", "exists": True, "citable": False, "scope": None,
         "reason": "The status (Withdrawn) is not one that can be cited."},
        {"id": "SAMD2", "id_type": "biosample", "exists": True, "citable": False, "scope": None,
         "reason": "Neither registered by this account nor permitted in the permit group."},
        {"id": "DRR1", "id_type": "dra_run", "exists": True, "citable": True, "scope": "permitted"},
        {"id": "SAMD9", "id_type": "biosample", "exists": False, "citable": False, "scope": None,
         "reason": "Not found in the database."},
    ]
    monkeypatch.setattr(record_api.requests, "get", lambda *a, **k: _check_resp(rows))
    chk = record_api.check_refs("acct", ["PRJDB1", "SAMD1", "SAMD2", "DRR1", "SAMD9"])
    assert chk.citable == {"DRR1"}
    assert chk.authorized == {"PRJDB1", "SAMD1", "DRR1"}
    assert chk.existing == {"PRJDB1", "SAMD1", "SAMD2", "DRR1"}
