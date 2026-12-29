"""record-api（DDBJ 内部 RDB の読み取り専用 REST API）のクライアント。

<https://record.ddbj.nig.ac.jp>（OpenAPI は `/docs`）。

**`DDBJ_RECORD_API_URL` が設定されているときだけ使う。** 未設定なら呼び出し側は
従来どおり内部 DB を直接引く。API 側の障害で validator 全体が止まらないよう、
失敗は例外にせず `None`（＝そのルールをスキップ）で返す。

いま使っているのは「account が引用できる ID の一覧」（`fetch_citable`）と、
**直接 SQL を使わないモード**（`DDBJ_RECORD_API_ONLY`、下記）用の ID 単位の実在・引用可否
（`resolve_refs`）。直 SQL との違いは:

- **`permitted`（他人の登録で外部参照を許可されたもの）を含む**
- **umbrella の BioProject を除く**（umbrella は直接データに紐づけられないので引用できない）
- accession 未発行のものを含まない

**`DDBJ_RECORD_API_ONLY=1`（B-2、2026-12-29）。** 参照系の直接 SQL を使わず、record API で
引けるもの（参照 accession の実在と、account が引用できるか）だけを判定し、引けないもの
（BioSample 属性の突合・ADF・DRA の組・submitter 等）はスキップする。新システムの DB
（Django 形式の新スキーマ）を向く validator（ddbj-apps dev 用の for-apps-dev）のためのモード。
現行スキーマ前提の直接 SQL はそこでは通らない。業務 DB（bp / bs / dra / gea / submitter）への接続は
`common.db_manager` が拒否する。taxonomy DB は新システムと無関係の参照データなので許す。
"""
import logging
import os

import requests

logger = logging.getLogger(__name__)

BASE_URL_ENV = "DDBJ_RECORD_API_URL"
ONLY_ENV = "DDBJ_RECORD_API_ONLY"

# 一覧の取得上限。API 側の最大は 100,000。これを超える account では引用可否を
# 判定できないので、部分的な一覧で「引用不可」と言わずにスキップする（§fetch_citable）。
_LIMIT = 100_000
_TIMEOUT = 30


def base_url():
    """設定されていれば末尾スラッシュを落とした base URL、無ければ None。"""
    v = (os.environ.get(BASE_URL_ENV) or "").strip()
    return v.rstrip("/") or None


def enabled():
    return base_url() is not None


def only():
    """直接 SQL を使わないモード（`DDBJ_RECORD_API_ONLY`）か。

    URL が未設定でも真になりうる（そのときは record API も引けないので、参照系は全部スキップ）。
    """
    return os.environ.get(ONLY_ENV, "").strip().lower() not in ("", "0", "false", "no")


# ID 単位の問い合わせ 1 回あたりの件数（URL 長を抑える）
_CHUNK = 100


def _chunks(ids):
    ids = sorted(ids)
    for i in range(0, len(ids), _CHUNK):
        yield ids[i:i + _CHUNK]


def _results_by_id(path_fn, ids, params=None, label="id"):
    """ID 群を _CHUNK 件ずつ問い合わせ、{大文字 ID: 結果 dict} を返す。1 回でも失敗したら None。"""
    url = base_url()
    if not url:
        return None
    out = {}
    try:
        for chunk in _chunks(ids):
            r = requests.get(f"{url}{path_fn(chunk)}", params=params(chunk) if callable(params) else params,
                             timeout=_TIMEOUT)
            r.raise_for_status()
            results = r.json().get("results")
            if not isinstance(results, list):
                raise ValueError("results が list ではない")
            for x in results:
                if isinstance(x, dict) and x.get("id"):
                    out[str(x["id"]).strip().upper()] = x
    except Exception as e:
        logger.warning("record-api %s の取得に失敗しました（このルールはスキップします）: %s", label, e)
        return None
    return out


def _judged(res):
    """record API がその ID の形式を知っていて、実在を判定できたか。

    `id_type` が null の ID（ADF の `A-GEAD-…` など、record API が形式を知らないもの）は
    「判定できない」。これを「存在しない」と読むと誤検知になる。
    """
    return bool(res) and res.get("id_type") is not None


def resolve_refs(account, ids):
    """参照 ID 群の (実在集合, 引用可能集合) を返す（どちらも大文字）。取れなければ (None, None)。

    - account があれば `/api/account/{account}/citable/check?ids=`（実在と引用可否を 1 回で。
      PSUB も受ける。アカウントの規模に依らない）、無ければ `/api/id/{ids}`（実在のみ、
      引用可能集合は None）
    - **record API が判定できなかった ID（形式を知らない・結果に無い）は両方の集合に入れる**。
      集合に無い ID をルールが「存在しない」「引用できない」と報告するので、判定できないものを
      外すと誤検知になる（スキップと同じ扱いにする）
    """
    ids = {str(i).strip().upper() for i in ids if i and str(i).strip()}
    if not ids:
        return set(), (set() if account else None)
    if account:
        res = _results_by_id(lambda c: f"/api/account/{account}/citable/check", ids,
                             params=lambda c: {"ids": ",".join(c)}, label="citable/check")
    else:
        res = _results_by_id(lambda c: "/api/id/" + ",".join(c), ids, label="id")
    if res is None:
        return None, None
    existing, citable = set(), set()
    for i in ids:
        x = res.get(i)
        if not _judged(x):
            existing.add(i)
            citable.add(i)
            continue
        if x.get("exists"):
            existing.add(i)
        if x.get("citable"):
            citable.add(i)
    return existing, (citable if account else None)


def fetch_account(id_):
    """submission / accession の登録 account（submitter_id）。取れなければ None。

    `/api/id/{id}/submitter` の `account`。GEA の ESUB / E-GEAD から account を導くのに使う
    （直接 SQL の `fetch_submitter_by_accession` の代わり）。
    """
    if not id_:
        return None
    res = _results_by_id(lambda c: f"/api/id/{c[0]}/submitter", {str(id_).strip()}, label="submitter")
    if not res:
        return None
    x = next(iter(res.values()))
    return (x.get("account") or None) if x.get("exists") else None


def fetch_citable(account, id_type):
    """account が引用できる ID の集合（大文字）を返す。判定できなければ None。

    `id_type` は API の path 名（`bioproject` / `biosample` / `dra_run` / `gea`）。

    **None を返すのは「引用不可と断定できない」場合**で、呼び出し側はルールごとスキップする:
      - API が未設定 / 応答しない / 想定外の形
      - **一覧が上限で切れた（`truncated`）** … 部分的な一覧で「引用不可」と言うと
        誤検知になる。account が巨大なケース（実例: `ngdc` は SAMD 846,545 件）で起きる
    """
    url = base_url()
    if not url or not account:
        return None
    try:
        r = requests.get(f"{url}/api/account/{account}/{id_type}",
                         params={"scope": "citable", "limit": _LIMIT}, timeout=_TIMEOUT)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.warning("record-api %s の取得に失敗しました（このルールはスキップします）: %s", id_type, e)
        return None
    if data.get("truncated"):
        logger.warning("record-api %s の一覧が上限で切れました（account=%s, %s）。"
                       "部分的な一覧で引用不可と判定すると誤検知になるためスキップします。",
                       id_type, account, "; ".join(data.get("warnings") or []))
        return None
    results = data.get("results")
    if not isinstance(results, list):
        logger.warning("record-api %s の応答が想定外の形です（このルールはスキップします）", id_type)
        return None
    return {str(x.get("id")).strip().upper() for x in results if x.get("id")}
