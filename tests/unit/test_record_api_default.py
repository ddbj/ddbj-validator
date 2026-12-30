"""record API を既定の経路にした参照の照会（2026-12-29）。

`DDBJ_RECORD_API_URL` があれば、引用可否・権限・BioProject（PSUB↔PRJDB / umbrella）・
BioSample の locus_tag_prefix・submitter を record API で引き、取れなければ直接 SQL に戻す。
validator が DB の内部規約（ext_permit の ref_name、acc_no のゼロ埋め、status の番号など）を
知らずに済むようにするため。3 月に BP / BS / DRA が新しいスキーマに移ると直接 SQL は通らなくなる。

固定すること:
- 直接 SQL と同じ形の dict / set を返す（呼び出し側とルールはそのまま）
- 取れなければ None（呼び出し側が直接 SQL に戻す）
- biosample / ddbj の「権限が無い」は authorized（umbrella・status は問わない）で判定する

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_default.py`
"""
from types import SimpleNamespace

import pytest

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
    monkeypatch.delenv(record_api.ONLY_ENV, raising=False)
    return record_api


def _bp(i, exists=True, sub="PSUB000001", acc="PRJDB1", ptype="primary", umb=False, st=5500):
    return {"id": i, "id_type": "bioproject", "exists": exists, "submission_id": sub if exists else None,
            "accession": acc if exists else None, "project_type": ptype if exists else None,
            "is_umbrella": umb, "status_id": st if exists else None}


# --- BioProject -------------------------------------------------------------------

def test_bp_psubs_same_shape_as_sql(api, monkeypatch):
    seen = []

    def fake_get(url, params=None, timeout=None):
        seen.append(url)
        return _Resp({"results": [_bp("PRJDB1"), _bp("PRJDB9", exists=False)]})

    monkeypatch.setattr(api.requests, "get", fake_get)
    got = api.bp_psubs(["PRJDB1", "PRJDB9", "PRJNA1"])
    assert seen == ["https://record.example/api/bioproject/PRJDB1,PRJDB9"]   # PRJDB だけ引く
    assert got == {"PRJDB1": {"submission_id": "PSUB000001", "project_type": "primary", "status_id": 5500}}


def test_prjdb_by_psub_unissued_accession_is_none(api, monkeypatch):
    monkeypatch.setattr(api.requests, "get", lambda *a, **k: _Resp({"results": [
        _bp("PSUB000001"), {**_bp("PSUB000002", sub="PSUB000002"), "accession": None}]}))
    got = api.prjdb_by_psub(["PSUB000001", "PSUB000002"])
    assert got == {"PSUB000001": {"accession": "PRJDB1", "status_id": 5500},
                   "PSUB000002": {"accession": None, "status_id": 5500}}


def test_umbrella_accessions_skips_withdrawn(api, monkeypatch):
    monkeypatch.setattr(api.requests, "get", lambda *a, **k: _Resp({"results": [
        _bp("PRJDB1", umb=True, ptype="umbrella"), _bp("PRJDB2", umb=True, ptype="umbrella", st=5600),
        _bp("PSUB000003", umb=True, ptype="umbrella"), _bp("PRJDB4")]}))
    assert api.umbrella_accessions(["PRJDB1", "PRJDB2", "PSUB000003", "PRJDB4"]) == {"PRJDB1", "PSUB000003"}


def test_bioproject_failure_returns_none(api, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(api.requests, "get", boom)
    assert api.bp_psubs(["PRJDB1"]) is None
    assert api.umbrella_accessions(["PRJDB1"]) is None


def test_ltag_prefixes_chunks_by_30(api, monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        ids = url.split("/api/id/")[1].split("/ltag_prefix")[0].split(",")
        calls.append(len(ids))
        return _Resp({"results": [{"id": i, "id_type": "biosample", "exists": True,
                                   "ltag_prefixes": ["P" + i[-3:]] if i != "SAMD00000002" else []}
                                  for i in ids]})

    monkeypatch.setattr(api.requests, "get", fake_get)
    samds = [f"SAMD{n:08d}" for n in range(1, 65)]
    got = api.biosample_ltag_prefixes(samds)
    assert calls == [30, 30, 4]
    assert got["SAMD00000001"] == {"P001"} and "SAMD00000002" not in got


# --- biosample の所属判定 --------------------------------------------------------------

def test_biosample_fetch_account_record_api(api, monkeypatch):
    from apps.biosample import cli
    monkeypatch.setattr(api, "check_refs", lambda a, ids: api.RefCheck(
        set(ids), set(), {"PSUB000001", "SAMD00000001", "PRJDB7"}, {}))
    monkeypatch.setattr(api, "prjdb_by_psub", lambda ps: {"PSUB000001": {"accession": "PRJDB1", "status_id": 5500}})
    monkeypatch.setattr(api, "bp_psubs", lambda ps: {"PRJDB7": {"submission_id": "PSUB7", "project_type": "umbrella",
                                                               "status_id": 5500}})
    ctx = SimpleNamespace(account="acct", authorized_projects=set(), authorized_samds=set(),
                          psub_to_prjd={}, bp_meta={})
    ok = cli._fetch_account_record_api(ctx, {"PSUB000001", "PRJDB7", "PRJDB8"}, {"PSUB000001"},
                                       {"SAMD00000001", "SAMD00000002"})
    assert ok is True
    # 所属している PSUB の PRJDB も所属に入る。umbrella の PRJDB7 も「所属」（R0070 が別に報告）
    assert ctx.authorized_projects == {"PSUB000001", "PRJDB1", "PRJDB7"}
    assert ctx.authorized_samds == {"SAMD00000001"}
    assert ctx.bp_meta["PRJDB7"]["project_type"] == "umbrella"


def test_biosample_fetch_account_record_api_failure(api, monkeypatch):
    from apps.biosample import cli
    monkeypatch.setattr(api, "check_refs", lambda a, ids: None)
    ctx = SimpleNamespace(account="acct", authorized_projects=set(), authorized_samds=set())
    assert cli._fetch_account_record_api(ctx, {"PRJDB1"}, set(), set()) is False
    assert ctx.authorized_projects == set()


# --- ddbj の権限確認 ---------------------------------------------------------------

def test_ddbj_authorized_by_record_api(api, monkeypatch):
    from apps.ddbj import fetch
    monkeypatch.setattr(api, "check_refs", lambda a, ids: api.RefCheck(
        set(ids), set(), {"PRJDB1", "SAMD00000001", "DRR000001"}, {}))
    got = fetch._authorized_by_record_api("acct", {"PRJDB1", "PRJDB2"}, {"SAMD00000001"}, {"DRR000001"})
    assert got == ({"PRJDB1"}, {"SAMD00000001"}, {"DRR000001"})


def test_ddbj_authorized_none_without_api(monkeypatch):
    from apps.ddbj import fetch
    monkeypatch.delenv(record_api.BASE_URL_ENV, raising=False)
    assert fetch._authorized_by_record_api("acct", {"PRJDB1"}, set(), set()) is None


def test_ddbj_authorized_none_on_failure(api, monkeypatch):
    from apps.ddbj import fetch
    monkeypatch.setattr(api, "check_refs", lambda a, ids: None)
    assert fetch._authorized_by_record_api("acct", {"PRJDB1"}, set(), set()) is None


# --- submitter（PSUB / ESUB → account） ------------------------------------------------

def test_bioproject_account_from_psub_api_then_sql(api, monkeypatch):
    from apps.bioproject import cli, db_meta
    monkeypatch.setattr(api, "fetch_account", lambda i: None)          # API で見つからない
    monkeypatch.setattr(db_meta, "fetch_submitter_by_submission", lambda c, p: "fromsql")
    import common.db_manager as dbm
    monkeypatch.setattr(dbm, "DatabaseManager", lambda: SimpleNamespace(get_bp_conn=lambda: None))
    assert cli._account_from_psub("PSUB000001") == "fromsql"
    monkeypatch.setattr(api, "fetch_account", lambda i: "alice")
    assert cli._account_from_psub("PSUB000001") == "alice"
