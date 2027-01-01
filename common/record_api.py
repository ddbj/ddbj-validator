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
import re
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


def _chunks(ids, size=_CHUNK):
    ids = sorted(ids)
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _results_by_id(path_fn, ids, params=None, label="id", chunk_size=None):
    """ID 群を _CHUNK 件（chunk_size があればその件数）ずつ問い合わせ、{大文字 ID: 結果 dict} を返す。
    1 回でも失敗したら None。"""
    url = base_url()
    if not url:
        return None
    out = {}
    try:
        for chunk in _chunks(ids, chunk_size or _CHUNK):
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


# citable/check の reason のうち「権限が無い」を表すもの（record-api `core/account.py` の文面。
# 「文面は現行と同じに保つ（呼ぶ側が reason を読む）」と record-api 側で約束されている）。
# これ以外の citable: false（umbrella・引用できない status・削除済み・未採番）は
# 権限の問題ではないので、権限の判定（authorized）では「権限あり」に数える。
_UNAUTHORIZED_REASON = "neither registered by this account nor permitted"


class RefCheck:
    """参照 ID 群の照会結果（集合はどれも大文字）。

    - existing   … 実在する（record API が判定できなかった ID も含む）
    - citable    … account がデータに紐づけて引用できる（own / permitted で、umbrella・
                   引用できない status・削除済み・未採番でない）。account 無しなら None
    - authorized … account が登録した、または外部参照を許可された（umbrella や status は問わない）。
                   ddbj ANN0463 や biosample R0006 の「権限が無い」はこれで判定する。account 無しなら None
    - results    … {ID: citable/check または /api/id の結果 dict}
    """

    def __init__(self, existing, citable, authorized, results):
        self.existing = existing
        self.citable = citable
        self.authorized = authorized
        self.results = results


def _is_authorized(x):
    if x.get("citable") or x.get("scope") in ("own", "permitted"):
        return True
    return _UNAUTHORIZED_REASON not in str(x.get("reason") or "").lower()


def check_refs(account, ids):
    """参照 ID 群を record API で照会する。取れなければ None（呼び出し側は SQL へ戻すかスキップ）。

    - account があれば `/api/account/{account}/citable/check?ids=`（実在・引用可否・権限を 1 回で。
      PSUB も受ける。アカウントの規模に依らない）、無ければ `/api/id/{ids}`（実在のみ）
    - **record API が判定できなかった ID（形式を知らない・結果に無い）は全部の集合に入れる**。
      集合に無い ID をルールが「存在しない」「引用できない」と報告するので、判定できないものを
      外すと誤検知になる（スキップと同じ扱いにする）
    - 実在しない ID は authorized にも入れない（呼び出し側が「存在しない」と別に報告する）
    """
    ids = {str(i).strip().upper() for i in ids if i and str(i).strip()}
    if not ids:
        return RefCheck(set(), set() if account else None, set() if account else None, {})
    if account:
        res = _results_by_id(lambda c: f"/api/account/{account}/citable/check", ids,
                             params=lambda c: {"ids": ",".join(c)}, label="citable/check")
    else:
        res = _results_by_id(lambda c: "/api/id/" + ",".join(c), ids, label="id")
    if res is None:
        return None
    existing, citable, authorized = set(), set(), set()
    for i in ids:
        x = res.get(i)
        if not _judged(x):
            existing.add(i)
            citable.add(i)
            authorized.add(i)
            continue
        if not x.get("exists"):
            continue
        existing.add(i)
        if x.get("citable"):
            citable.add(i)
        if _is_authorized(x):
            authorized.add(i)
    if not account:
        return RefCheck(existing, None, None, res)
    _refine_unjudged(account, ids, res, citable, authorized)
    _refine_umbrella(account, ids, res, authorized)
    return RefCheck(existing, citable, authorized, res)


def _refine_umbrella(account, ids, res, authorized):
    """umbrella の BioProject の権限を、account の umbrella 一覧（own ∪ permitted）で判定し直す。

    citable/check は umbrella の判定を所有の確認より先にするので、他人の umbrella でも自分の
    umbrella でも同じ reason（umbrella）が返り、所有が分からない（2026-12-29、ddbj E2E の
    ANN0422_6 で発覚）。`/api/account/{a}/bioproject?scope=umbrella` は「親に選べる umbrella」
    ＝ own ∪ permitted を返すので、それに入っていなければ権限が無い。一覧が取れなければ
    権限ありのまま（誤検知にしない）。
    """
    umb = [i for i in ids if "umbrella" in str((res.get(i) or {}).get("reason") or "").lower()]
    if not umb:
        return
    lst = fetch_citable(account, "bioproject", scope="umbrella")
    if lst is None:
        return
    for i in umb:
        sub = str((res.get(i) or {}).get("submission_id") or "").upper()
        if i not in lst and sub not in lst:
            authorized.discard(i)


# citable/check が判定できない ID（id_type null）のうち、一覧（`?scope=citable`）で補えるもの。
# 一覧には ext_permit に書かれた他極の ID（PRJNA / PRJEB / SAMN / SAME …）も permitted で入る。
_UNJUDGED_LIST = (("PRJ", "bioproject"), ("SAM", "biosample"))


def _refine_unjudged(account, ids, res, citable, authorized):
    """判定できなかった他極の BioProject / BioSample を、account の引用可能一覧で判定し直す。

    citable/check は PRJDB / PSUB / SAMD / DRR（record API によっては PRJDA）しか判定しない。
    判定できない ID を「引用可」のまま通すと、外部参照の許可が無い他極の ID を見逃す
    （一覧を使っていた 2026-12 までの DRA / MetaboBank は見ていた）。一覧が取れない
    （失敗・上限で切れた）ときは、判定できないまま（引用可）にする。
    """
    unjudged = [i for i in ids if not _judged(res.get(i))]
    for prefix, id_type in _UNJUDGED_LIST:
        targets = [i for i in unjudged if i.startswith(prefix)]
        if not targets:
            continue
        lst = fetch_citable(account, id_type)
        if lst is None:
            continue
        for i in targets:
            if i not in lst:
                citable.discard(i)
                authorized.discard(i)


def resolve_refs(account, ids):
    """参照 ID 群の (実在集合, 引用可能集合) を返す（どちらも大文字）。取れなければ (None, None)。

    `check_refs` の薄いラッパ（account 無しなら引用可能集合は None）。
    """
    r = check_refs(account, ids)
    if r is None:
        return None, None
    return r.existing, r.citable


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


def fetch_citable(account, id_type, scope="citable"):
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
                         params={"scope": scope, "limit": _LIMIT}, timeout=_TIMEOUT)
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


# ---------------------------------------------------------------------------
# BioProject（`/api/bioproject/{ids}`。PRJDB と PSUB のどちらでも引ける）
# ---------------------------------------------------------------------------

def fetch_bioprojects(ids):
    """{大文字 ID: `/api/bioproject` の結果 dict}。取れなければ None。

    結果には submission_id / accession / project_type / is_umbrella / status_id / submitter_id /
    title が入る。実在しない ID も `exists: false` で入る。
    """
    ids = {str(i).strip().upper() for i in ids if i and str(i).strip()}
    if not ids:
        return {}
    return _results_by_id(lambda c: "/api/bioproject/" + ",".join(c), ids, label="bioproject")


def array_designs_allowed(account, accessions):
    """参照してよい ADF（大文字）の集合。取れなければ None（GEA_REF0005 をスキップ）。

    `/api/array_design/{ids}?account=` の答えで「その account の登録 ∪ 公開 ∪ 外部」を許す。
    直接 SQL の `apps/gea/db_meta.fetch_array_designs` と同じ判定:

    - `scope == "own"` … この account が登録した A-GEAD（非公開も可）
    - `public` … object status が Public の A-GEAD（record API 2026-12-30 から。前は is_hold で誤っていた）
    - `is_external` … ArrayExpress のミラー（現行 GEA）／GEO・ArrayExpress の日次ミラー（新 GEA）

    他人の非公開 A-GEAD と、どこにも無い番号は入らない。
    """
    ids = {str(i).strip().upper() for i in accessions if i and str(i).strip()}
    if not ids:
        return set()
    res = _results_by_id(lambda c: "/api/array_design/" + ",".join(c), ids,
                         params={"account": account} if account else None, label="array_design")
    if res is None:
        return None
    return {i for i, x in res.items()
            if x.get("exists") and (x.get("scope") == "own" or x.get("public") or x.get("is_external"))}


def bp_psubs(project_list):
    """直接 SQL の `fetch_bp_psubs` と同じ形: {PRJDB（入力の表記）: {submission_id, project_type, status_id}}。

    実在する PRJDB だけが入る（入らなければ ANN0420 等が「存在しない」と報告する）。取れなければ None。
    """
    prjdbs = [p for p in project_list if str(p).upper().startswith("PRJDB")]
    res = fetch_bioprojects(prjdbs)
    if res is None:
        return None
    out = {}
    for p in prjdbs:
        x = res.get(str(p).strip().upper())
        if x and x.get("exists"):
            out[p] = {"submission_id": x.get("submission_id"),
                      "project_type": x.get("project_type"),
                      "status_id": x.get("status_id")}
    return out


def prjdb_by_psub(psub_list):
    """直接 SQL の `fetch_prjdb_by_psub` と同じ形: {PSUB: {accession, status_id}}。

    accession が未採番の PSUB は accession を None にする（SQL は "PRJDBNone" を返していた）。
    取れなければ None。
    """
    psubs = [p for p in psub_list if str(p).upper().startswith("PSUB")]
    res = fetch_bioprojects(psubs)
    if res is None:
        return None
    out = {}
    for p in psubs:
        x = res.get(str(p).strip().upper())
        if x and x.get("exists"):
            out[p] = {"accession": x.get("accession"), "status_id": x.get("status_id")}
    return out


# BioProject / BioSample で「取り下げ・キャンセル」の status（直接 SQL が除いていたもの）
_DEAD_STATUS = (5600, 5700)


def umbrella_accessions(accessions):
    """参照 PRJDB / PSUB のうち umbrella project のもの（入力の表記のまま）。取れなければ None。

    直接 SQL の `fetch_umbrella_accessions`（BP_R0016）の代わり。取り下げ・キャンセル済みは除く。
    """
    accs = [a for a in accessions if a and str(a).strip().upper().startswith(("PRJDB", "PSUB"))]
    res = fetch_bioprojects(accs)
    if res is None:
        return None
    out = set()
    for a in accs:
        x = res.get(str(a).strip().upper())
        if x and x.get("exists") and x.get("is_umbrella") and x.get("status_id") not in _DEAD_STATUS:
            out.add(a)
    return out


# /api/id/{ids}/ltag_prefix の 1 回あたりの上限（record-api core/ltag.py MAX_IDS）
_LTAG_CHUNK = 30


def biosample_ltag_prefixes(samds):
    """{SAMD（入力の表記）: {locus_tag_prefix, ...}}。prefix が無い SAMD は入らない。取れなければ None。

    直接 SQL の `fetch_biosample_locus_prefix`（BP_R0021）の代わり。
    record API は取り下げ・キャンセル済みのサンプルも返す（SQL は除いていた）。
    """
    samds = [s for s in samds if s and str(s).strip().upper().startswith("SAMD")]
    if not samds:
        return {}
    res = _results_by_id(lambda c: "/api/id/" + ",".join(c) + "/ltag_prefix", samds,
                         label="ltag_prefix", chunk_size=_LTAG_CHUNK)
    if res is None:
        return None
    out = {}
    for sm in samds:
        x = res.get(str(sm).strip().upper())
        pf = {str(p).strip() for p in (x or {}).get("ltag_prefixes") or [] if p and str(p).strip()}
        if pf:
            out[sm] = pf
    return out


# ---------------------------------------------------------------------------
# ddbj（.ann の DBLINK）の BioSample / DRA（2026-12-30。直接 SQL の代わり）
# ---------------------------------------------------------------------------

# /api/id/{ids}/submitter の 1 回あたりの上限（record-api core/submitter.py MAX_IDS）
_SUBMITTER_CHUNK = 30


def biosample_samples(samds):
    """直接 SQL の `fetch_biosample_data` と同じ形: {SAMD（入力の表記）: {"status_id": n, 属性名: 値, ...}}。

    `/api/biosample/samples?ids=`。実在する SAMD だけが入る。取れなければ None。
    """
    samds = [s for s in samds if s and str(s).strip().upper().startswith("SAMD")]
    if not samds:
        return {}
    res = _results_by_id(lambda c: "/api/biosample/samples", samds,
                         params=lambda c: {"ids": ",".join(c)}, label="biosample samples")
    if res is None:
        return None
    out = {}
    for sm in samds:
        x = res.get(str(sm).strip().upper())
        if not x or not x.get("exists"):
            continue
        d = {"status_id": x.get("status_id")}
        for k, v in (x.get("attributes") or {}).items():
            d[str(k)] = v
        out[sm] = d
    return out


def biosample_submitters(samds):
    """直接 SQL の `fetch_biosample_submitters` と同じ形: {SAMD: [{"email", "first", "last"}, ...]}。

    BioSample の提出の連絡先（`source: biosample:contact`）だけを使う。取れなければ None。
    """
    samds = [s for s in samds if s and str(s).strip().upper().startswith("SAMD")]
    if not samds:
        return {}
    res = _results_by_id(lambda c: "/api/id/" + ",".join(c) + "/submitter", samds,
                         label="biosample submitter", chunk_size=_SUBMITTER_CHUNK)
    if res is None:
        return None
    out = {}
    for sm in samds:
        x = res.get(str(sm).strip().upper()) or {}
        subs = [s for s in x.get("submitters") or []
                if isinstance(s, dict) and str(s.get("source", "")).startswith("biosample")]
        if subs:
            out[sm] = [{"email": str(s.get("email") or "").strip(),
                        "first": str(s.get("first_name") or "").strip(),
                        "last": str(s.get("last_name") or "").strip()} for s in subs]
    return out


def dra_runs(drrs):
    """{DRR（入力の表記）: `/api/dra/run` の結果 dict}。実在しない DRR は入らない。取れなければ None。

    結果には experiment / bioproject / bioproject_submission / biosample / library_* / instrument_model が入る
    （`in_table: false` の run は中身が null）。
    """
    drrs = [d for d in drrs if d and str(d).strip().upper().startswith("DRR")]
    if not drrs:
        return {}
    res = _results_by_id(lambda c: "/api/dra/run", drrs,
                         params=lambda c: {"ids": ",".join(c)}, label="dra run")
    if res is None:
        return None
    return {d: res[str(d).strip().upper()] for d in drrs
            if res.get(str(d).strip().upper(), {}).get("exists")}


# 新 DRA は status_id を返さない（slug の表示名だけ）。現行の submission status の番号に寄せる
_DRA_STATUS_BY_NAME = {"Canceled": 1000, "Permanently Suppressed": 1100, "Withdrawn": 1200}


def drr_statuses(drrs):
    """直接 SQL の `fetch_drr_status` と同じ形: {DRR: status 番号}。取れなければ None。

    現行は submission status（1000 / 1100 / 1200 はそのまま）。800（Public）でも run が
    `was_public and is_delete` なら 1100（permanently suppressed）にする（SQL と同じ）。
    新 DRA は表示名から番号に寄せ、寄せられないものは表示名のまま入れる。
    """
    drrs = [d for d in drrs if d and str(d).strip().upper().startswith("DRR")]
    if not drrs:
        return {}
    res = _results_by_id(lambda c: "/api/id/" + ",".join(c) + "/status", drrs, label="drr status")
    if res is None:
        return None
    out = {}
    for d in drrs:
        x = res.get(str(d).strip().upper())
        if not x or not x.get("exists"):
            continue
        det = x.get("detail") or {}
        code = det.get("submission_status_id")
        if code is None:
            name = det.get("submission_status") or x.get("status")
            code = _DRA_STATUS_BY_NAME.get(name, name)
        elif code == 800 and det.get("was_public") and det.get("is_delete"):
            code = 1100
        out[d] = code
    return out


# ---------------------------------------------------------------------------
# account の所属・DRA object 名・GEA の submission type（2026-12-30。直接 SQL の代わり）
# ---------------------------------------------------------------------------

_MISSING = object()


def _get_json(path, params=None, label="record-api"):
    """1 回の GET。取れなければ _MISSING。"""
    url = base_url()
    if not url:
        return _MISSING
    try:
        r = requests.get(f"{url}{path}", params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        logger.warning("record-api %s の取得に失敗しました（直接 SQL に戻すかスキップします）: %s", label, e)
        return _MISSING


def account_organization(account):
    """(取れたか, organization)。直接 SQL の `fetch_submitter_center_name`（DRA_R0004）の代わり。

    account が無い・組織が空なら (True, None)。API に届かなければ (False, None)。
    """
    if not account:
        return True, None
    d = _get_json(f"/api/account/{account}/submitter", label="account submitter")
    if d is _MISSING:
        return False, None
    org = (d.get("organization") or "").strip() if d.get("exists") else ""
    return True, (org or None)


_DRA_OBJECT_KINDS = ("submission", "experiment", "run", "analysis")


def account_dra_object_names(account):
    """account の DRA object 名（alias ∪ accession）の集合。取れなければ _MISSING。

    直接 SQL の `fetch_account_object_names`（DRA_R0009）の代わり。空なら None（SQL と同じ）。
    """
    if not account:
        return None
    d = _get_json(f"/api/account/{account}/dra_object", params={"limit": _LIMIT}, label="dra_object")
    if d is _MISSING:
        return _MISSING
    if d.get("truncated"):
        logger.warning("record-api dra_object が上限で切れました（DRA_R0009 はスキップします）")
        return _MISSING
    names = set()
    for x in d.get("results") or []:
        if x.get("kind") not in _DRA_OBJECT_KINDS:
            continue
        for v in (x.get("alias"), x.get("id") if x.get("issued") else None):
            if v and str(v).strip():
                names.add(str(v).strip())
    return names or None


def gea_submission_type(esub_or_egead):
    """GEA の submission type の番号（1 / 2 / 3 …）。無ければ None、取れなければ _MISSING。

    直接 SQL の `apps/gea/db_meta.fetch_submission_type` の代わり（`/status` の `detail.submission_type_id`）。
    """
    key = (esub_or_egead or "").strip().upper()
    if not key:
        return None
    res = _results_by_id(lambda c: "/api/id/" + ",".join(c) + "/status", [key], label="gea status")
    if res is None:
        return _MISSING
    x = res.get(key) or {}
    return (x.get("detail") or {}).get("submission_type_id") if x.get("exists") else None


# ---------------------------------------------------------------------------
# BioSample の locus_tag_prefix と cancel 済み sample（2026-12-31。BS_R0091 / R0102 の直接 SQL の代わり）
# ---------------------------------------------------------------------------

# record API の一括照会が受ける prefix の形（これ以外が 1 つでも混ざると 400 でまとめて断られる）。
# 形式外の値は BS_R0099 が error にするので、R0091 で見なくても漏れない。
_LTAG_FORM = None
_LTAG_BATCH = 1000          # /api/biosample/ltag_prefix の 1 回の上限
_SAMPLES_LIMIT = 20000      # /api/biosample/submission/{ssub}/samples の上限（最大の SSUB は 19,084）
_CANCELLED_STATUSES = "withdrawn,canceled"   # 直接 SQL の CANCELLED_STATUS_IDS（5600 / 5700）


def _ltag_form():
    global _LTAG_FORM
    if _LTAG_FORM is None:
        import re
        _LTAG_FORM = re.compile(r"^[A-Za-z0-9]{1,32}$")
    return _LTAG_FORM


def biosample_ltag_prefix_usage(prefixes):
    """{prefix: {SSUB, ...}}（biosample DB でその prefix を使っている submission。Withdrawn / Canceled の
    sample は除く）。使われていない prefix は入らない。取れなければ None。

    直接 SQL の `apps/biosample/db_meta.fetch_registered_locus_tag_prefixes`（DB の全 prefix を毎回引く）の代わり。
    **検証中の submission の prefix だけ**を `POST /api/biosample/ltag_prefix` で 1,000 個ずつ照会する。
    結果は DB 全体と突き合わせたものなので、R0091（DB 単位の重複）の判定は変わらない
    （本番 DB の 1,000 個で SQL と不一致 0。2026-12-31）。
    """
    form = _ltag_form()
    wanted = sorted({str(p).strip() for p in prefixes if p and form.match(str(p).strip())})
    if not wanted:
        return {}
    url = base_url()
    if not url:
        return None
    out = {}
    try:
        for i in range(0, len(wanted), _LTAG_BATCH):
            chunk = wanted[i:i + _LTAG_BATCH]
            r = requests.post(f"{url}/api/biosample/ltag_prefix", json={"prefixes": chunk}, timeout=_TIMEOUT)
            r.raise_for_status()
            results = r.json().get("results")
            if not isinstance(results, list):
                raise ValueError("results が list ではない")
            for x in results:
                if isinstance(x, dict) and x.get("used") and x.get("prefix"):
                    out[str(x["prefix"]).strip()] = {str(s).strip() for s in x.get("submission_ids") or [] if s}
    except Exception as e:
        logger.warning("record-api ltag_prefix の取得に失敗しました（直接 SQL に戻すかスキップします）: %s", e)
        return None
    return out


def biosample_cancelled_samples(submission_id):
    """検証中 submission の cancel 済み（Withdrawn / Canceled）sample の sample_name と SAMD の集合。
    submission が DB に無ければ空集合、取れなければ None。

    直接 SQL の `apps/biosample/db_meta.fetch_cancelled_samples` の代わり
    （`/api/biosample/submission/{ssub}/samples?status=withdrawn,canceled`）。
    """
    sub = (submission_id or "").strip()
    if not sub:
        return set()
    d = _get_json(f"/api/biosample/submission/{sub}/samples",
                  params={"status": _CANCELLED_STATUSES, "limit": _SAMPLES_LIMIT}, label="submission samples")
    if d is _MISSING:
        return None
    if d.get("truncated"):
        logger.warning("record-api submission samples が上限で切れました（直接 SQL に戻すかスキップします）")
        return None
    keys = set()
    for x in d.get("results") or []:
        for k in (x.get("sample_name"), x.get("id")):
            if k and str(k).strip():
                keys.add(str(k).strip())
    return keys


# ---------------------------------------------------------------------------
# account の BioProject の title / description（2026-12-31。BP_R0004 の直接 SQL の代わり）
# ---------------------------------------------------------------------------

_BP_EXCLUDE = "withdrawn,canceled"   # 直接 SQL の status_id NOT IN (5600, 5700)


def account_project_names(account):
    """account が登録した accession 付き BioProject の [(title, description, accession, PSUB), ...]。
    取れなければ None。

    直接 SQL の `apps/bioproject/db_meta.fetch_account_project_names` の代わり。
    `/api/account/{a}/bioproject?include_description=true` は umbrella を返さないので、
    `scope=umbrella`（親に選べる umbrella。他人の permitted も含む）を別に引いて `scope=own` の行だけ足す。
    status は SQL と同じく Withdrawn / Canceled だけを落とす（`status=all&exclude_status=…`）。
    """
    acct = (account or "").strip()
    if not acct:
        return []
    out = []
    seen = set()
    for scope in ("own", "umbrella"):
        d = _get_json(f"/api/account/{acct}/bioproject",
                      params={"scope": scope, "include_description": "true", "status": "all",
                              "exclude_status": _BP_EXCLUDE, "limit": _LIMIT},
                      label=f"bioproject {scope}")
        if d is _MISSING:
            return None
        if d.get("truncated"):
            logger.warning("record-api bioproject %s が上限で切れました（直接 SQL に戻すかスキップします）", scope)
            return None
        for x in d.get("results") or []:
            if x.get("scope") != "own" or not x.get("id"):
                continue
            acc = str(x["id"]).strip()
            if acc in seen:
                continue
            seen.add(acc)
            out.append(((x.get("title") or "").strip(),
                        ((x.get("detail") or {}).get("description") or "").strip(),
                        acc, (x.get("submission_id") or "").strip()))
    return out


# ---------------------------------------------------------------------------
# GEA と DRA の連携（段 2-4。直接 SQL の apps/gea/db_meta.fetch_dra_* の代わり）
# ---------------------------------------------------------------------------

_DRA_SUB_CHUNK = 50          # /api/dra/{DRA,DRA,...}/run に 1 回で渡す登録の数
_LIBRARY_KEYS = ("library_source", "library_selection", "library_strategy",
                 "library_layout", "instrument_model")


def dra_experiment_library(drxs):
    """{DRX: {library_source, library_selection, library_strategy, library_layout, instrument_model}}。
    取れなければ None。直接 SQL の `fetch_dra_experiment_library`（GEA_LC0004）の代わり。

    `/api/dra/experiment?ids=` を使う。表に載らない DRX（削除済み・run が無い）は入れない
    （SQL も削除済みは返さない。run の無い DRX は SDRF の DRR と組にならないので突合の外）。
    """
    # 形式の崩れた DRX（桁不足など）は 400 で同じ問い合わせを巻き込むので外す
    drxs = sorted({d for d in (str(x).strip().upper() for x in drxs or ())
                   if re.match(r"^DRX(\d{6}|[1-9]\d{6,})$", d)})
    if not drxs:
        return {}
    res = _results_by_id(lambda c: "/api/dra/experiment", drxs,
                         params=lambda c: {"ids": ",".join(c)}, label="dra experiment")
    if res is None:
        return None
    return {d: {k: (x.get(k) or "").strip() for k in _LIBRARY_KEYS}
            for d, x in res.items() if x.get("in_table")}


def dra_submission_run_rows(dra_accessions):
    """DRA 登録の run 行（`/api/dra/{DRA,...}/run`）を全部返す。取れない・上限で切れたら None。"""
    subs = sorted({str(a).strip().upper() for a in dra_accessions or () if a})
    if not subs:
        return []
    rows = []
    for chunk in _chunks(subs, _DRA_SUB_CHUNK):
        d = _get_json(f"/api/dra/{','.join(chunk)}/run", params={"limit": _LIMIT}, label="dra submission run")
        if d is _MISSING:
            return None
        if d.get("truncated"):
            logger.warning("record-api dra submission run が上限で切れました（直接 SQL に戻すかスキップします）")
            return None
        rows.extend(x for x in d.get("results") or [] if isinstance(x, dict))
    return rows



# ---------------------------------------------------------------------------
# SSUB 単位の全サンプル＋属性（段 2-5。直接 SQL の apps/ddbj/db_meta_biosample.fetch_biosample_ssub の代わり）
# ---------------------------------------------------------------------------

def biosample_ssub(samds):
    """入力 SAMD が属する SSUB の全サンプル＋属性。`(ssub_map, found_samds)`、取れなければ None。

    形は直接 SQL の `fetch_biosample_ssub` と同じ（`-b` の SSUB TSV と GEA / MB の sdrf2bs が使う）:
      ssub_map: {SSUB: {"samples": [{"smp_id", "sample_name", "accession_id", "status_id",
                                      "package", "package_group", "env_package", "attributes": {名: 値}}]}}
    - SAMD → SSUB は `/api/biosample/samples?ids=` の `submission_id`
    - SSUB の全サンプル（accession 未発行も含む）は `/api/biosample/submission/{ssub}/samples`
      （`smp_id` 順、属性は `seq_no` 順。SQL と同じ並び）。上限で切れたら None
    - `smp_id` は record API が返さないので None（TSV の生成では使わない）
    """
    samds = sorted({str(s).strip().upper() for s in samds or () if str(s).strip().upper().startswith("SAMD")})
    if not samds:
        return {}, set()
    res = _results_by_id(lambda c: "/api/biosample/samples", samds,
                         params=lambda c: {"ids": ",".join(c)}, label="biosample samples (ssub)")
    if res is None:
        return None
    found = {s for s in samds if (res.get(s) or {}).get("exists")}
    ssubs = sorted({str(res[s]["submission_id"]).strip() for s in found if res[s].get("submission_id")})
    ssub_map = {}
    for sid in ssubs:
        d = _get_json(f"/api/biosample/submission/{sid}/samples",
                      params={"limit": _SAMPLES_LIMIT}, label="submission samples (ssub)")
        if d is _MISSING:
            return None
        if d.get("truncated"):
            logger.warning("record-api submission samples が上限で切れました（直接 SQL に戻すかスキップします）")
            return None
        samples = []
        for x in d.get("results") or []:
            attrs = {}
            for a in x.get("attributes") or []:
                if isinstance(a, dict) and a.get("name") is not None:
                    attrs[str(a["name"])] = a.get("value")
            samples.append({"smp_id": None, "sample_name": x.get("sample_name"),
                            "accession_id": x.get("id"), "status_id": x.get("status_id"),
                            "package": x.get("package"), "package_group": x.get("package_group"),
                            "env_package": x.get("env_package"), "attributes": attrs})
        if samples:
            ssub_map[sid] = {"samples": samples}
    return ssub_map, found
