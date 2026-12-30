"""GEA_REF0005 の ADF を record API で判定する（2026-12-30）。

`/api/array_design/{ids}?account=` の答えから「その account の登録 ∪ 公開 ∪ 外部」を許す。
直接 SQL の `apps/gea/db_meta.fetch_array_designs` と同じ判定になることを固定する。

実行: リポジトリルートで `.venv/bin/python -m pytest tests/unit/test_record_api_array_design.py`
"""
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


def _adf(i, exists=True, scope=None, public=False, external=False):
    return {"id": i, "exists": exists, "scope": scope, "public": public, "is_external": external}


def test_own_public_and_external_are_allowed(api, monkeypatch):
    seen = []

    def fake_get(url, params=None, timeout=None):
        seen.append((url, params))
        return _Resp({"results": [
            _adf("A-GEAD-10", scope="own"),                      # 自分の非公開
            _adf("A-GEAD-2", scope="other", public=True),        # 他人の公開
            _adf("A-GEOD-4", public=True, external=True),        # ArrayExpress のミラー
            _adf("A-GEAD-11", scope="other"),                    # 他人の非公開 → 不可
            _adf("A-GEAD-999999", exists=False),                 # どこにも無い → 不可
        ]})

    monkeypatch.setattr(record_api.requests, "get", fake_get)
    allowed = api.array_designs_allowed(
        "someone", ["a-gead-10", "A-GEAD-2", "A-GEOD-4", "A-GEAD-11", "A-GEAD-999999"])
    assert allowed == {"A-GEAD-10", "A-GEAD-2", "A-GEOD-4"}
    url, params = seen[0]
    assert url.startswith("https://record.example/api/array_design/")
    assert params == {"account": "someone"}


def test_nothing_to_check_does_not_call_the_api(api, monkeypatch):
    monkeypatch.setattr(record_api.requests, "get", lambda *a, **k: pytest.fail("呼ばない"))
    assert api.array_designs_allowed("someone", []) == set()


def test_failure_returns_none(api, monkeypatch):
    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(record_api.requests, "get", boom)
    assert api.array_designs_allowed("someone", ["A-GEAD-2"]) is None
