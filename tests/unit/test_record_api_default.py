"""record API で引く参照の照会（2026-12-29。2027-01-01 から直接 SQL の戻り先は無い）。

引用可否・権限・BioProject（PSUB↔PRJDB / umbrella）・BioSample の locus_tag_prefix・
submitter を record API で引き、届かなければ record_api.Unavailable で検証を止める。
validator が DB の内部規約（ext_permit の ref_name、acc_no のゼロ埋め、status の番号など）を
知らずに済むようにするため。3 月に BP / BS / DRA が新しいスキーマに移ると直接 SQL は通らなくなる。

固定すること:
- 直接 SQL と同じ形の dict / set を返す（呼び出し側とルールはそのまま）
- 届かなければ record_api.Unavailable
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


def test_bioproject_failure_raises(api, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(api.requests, "get", boom)
    with pytest.raises(api.Unavailable):
        api.bp_psubs(["PRJDB1"])
    with pytest.raises(api.Unavailable):
        api.umbrella_accessions(["PRJDB1"])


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

def _bs_submission(bioproject_ids, derived_from=()):
    recs = [SimpleNamespace(attr=lambda k, v=v: v if k == "bioproject_id" else None) for v in bioproject_ids]
    recs += [SimpleNamespace(attr=lambda k, v=v: v if k == "derived_from" else None) for v in derived_from]
    return SimpleNamespace(records=recs)


def test_biosample_fetch_account_record_api(api, monkeypatch):
    from apps.biosample import cli
    monkeypatch.setattr(api, "check_refs", lambda a, ids: api.RefCheck(
        set(ids), set(), {"PSUB000001", "SAMD00000001", "PRJDB7"}, {}))
    monkeypatch.setattr(api, "prjdb_by_psub", lambda ps: {"PSUB000001": {"accession": "PRJDB1", "status_id": 5500}})
    monkeypatch.setattr(api, "bp_psubs", lambda ps: {"PRJDB7": {"submission_id": "PSUB7", "project_type": "umbrella",
                                                               "status_id": 5500}})
    ctx = SimpleNamespace(account="acct", authorized_projects=set(), authorized_samds=set(),
                          psub_to_prjd={}, bp_meta={})
    cli._fetch_account(ctx, _bs_submission(["PSUB000001", "PRJDB7", "PRJDB8"],
                                           ["SAMD00000001,SAMD00000002"]))
    # 所属している PSUB の PRJDB も所属に入る。umbrella の PRJDB7 も「所属」（R0070 が別に報告）
    assert ctx.authorized_projects == {"PSUB000001", "PRJDB1", "PRJDB7"}
    assert ctx.authorized_samds == {"SAMD00000001"}
    assert ctx.bp_meta["PRJDB7"]["project_type"] == "umbrella"


def test_biosample_fetch_account_failure_raises(api, monkeypatch):
    from apps.biosample import cli

    def boom(*a, **k):
        raise ConnectionError("refused")
    monkeypatch.setattr(api.requests, "get", boom)
    ctx = SimpleNamespace(account="acct", authorized_projects=set(), authorized_samds=set())
    with pytest.raises(api.Unavailable):
        cli._fetch_account(ctx, _bs_submission(["PRJDB1"]))


# --- ddbj の権限確認 ---------------------------------------------------------------

def test_ddbj_authorized_by_record_api(api, monkeypatch):
    from apps.ddbj import fetch
    monkeypatch.setattr(api, "check_refs", lambda a, ids: api.RefCheck(
        set(ids), set(), {"PRJDB1", "SAMD00000001", "DRR000001"}, {}))
    got = fetch._authorized_by_record_api("acct", {"PRJDB1", "PRJDB2"}, {"SAMD00000001"}, {"DRR000001"})
    assert got == ({"PRJDB1"}, {"SAMD00000001"}, {"DRR000001"})


def test_ddbj_authorized_without_api_raises(monkeypatch):
    from apps.ddbj import fetch
    monkeypatch.delenv(record_api.BASE_URL_ENV, raising=False)
    with pytest.raises(record_api.Unavailable):
        fetch._authorized_by_record_api("acct", {"PRJDB1"}, set(), set())


# --- submitter（PSUB / ESUB → account） ------------------------------------------------

def test_bioproject_account_from_psub(api, monkeypatch):
    from apps.bioproject import cli
    monkeypatch.setattr(api, "fetch_account", lambda i: None)          # 見つからない
    assert cli._account_from_psub("PSUB000001") is None
    monkeypatch.setattr(api, "fetch_account", lambda i: "alice")
    assert cli._account_from_psub("PSUB000001") == "alice"
