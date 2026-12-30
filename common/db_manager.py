import os
import psycopg2


class DirectSqlDisabled(RuntimeError):
    """`DDBJ_RECORD_API_ONLY` で業務 DB への直接 SQL を止めているときに投げる。

    呼び出し側は既存の「取得失敗 → None（ルールをスキップ）」の経路で吸収する。
    """


def make_placeholders(n):
    """IN 句用のプレースホルダ文字列 `%s, %s, ...`（n 個）を生成する。"""
    return ', '.join(['%s'] * n)


def execute_in_query(conn, sql_template, in_values, params=None):
    """
    IN 句のプレースホルダを件数に応じて生成してクエリを実行し、全行（fetchall の結果）を返す。

    - sql_template 内の `{placeholders}` を、in_values の件数分の `%s, %s, ...` に置換する。
      テンプレートに複数の `{placeholders}` がある場合は、すべて同じ件数で置換される。
    - params が None の場合は in_values をそのままパラメータとして渡す。
      複数の IN 句で同じ値を使い回す場合は params を明示する（例: values * 3）。

    SQL インジェクションはプレースホルダ（パラメータ化クエリ）で防いでおり安全。
    """
    query = sql_template.replace("{placeholders}", make_placeholders(len(in_values)))
    exec_params = tuple(in_values) if params is None else tuple(params)
    with conn.cursor() as cursor:
        cursor.execute(query, exec_params)
        return cursor.fetchall()


class DatabaseManager:
    """
    複数データベースへの接続を一元管理し、必要なタイミングでコネクションを張るクラス。

    **接続はプロセス内で共有する**（`_conns` はクラス属性）。`DatabaseManager()` は
    アプリ内の 15 か所以上から、`DatabaseManager().get_bs_conn()` のような使い捨ての形も含めて
    呼ばれる。インスタンスごとに持つと **呼ばれた回数ぶん接続が増え**、1 プロセスで複数の
    検証を回す E2E ハーネスではロールの接続数上限
    （`FATAL: ロール"…"からの接続が多すぎます`）に当たってルールが黙ってスキップされる。
    共有にすれば 1 プロセスあたり最大 6 本（DB の種類ぶん）で済む。

    `ProcessPoolExecutor` のワーカーは別プロセスなのでクラス属性も別になる（共有されない）。
    """
    _conns = {
        "tax": None,
        "bp": None,
        "bs": None,
        "dra": None,
        "submitter": None,
        "gea": None
    }

    def _get_conn(self, key, db_env_name, is_tax=False):
        # 直接 SQL を使わないモード（B-2）では業務 DB に接続しない。新システムの DB は
        # 現行スキーマ前提の SQL が通らないため、誤って現行 DB を引いて「存在しない」と
        # 言わないよう、接続そのものを止める。taxonomy は新システムと無関係の参照データなので許す。
        if not is_tax:
            from common import record_api
            if record_api.only():
                raise DirectSqlDisabled(f"direct SQL is disabled by {record_api.ONLY_ENV} ({key})")
        if self._conns.get(key) is None:
            if is_tax:
                db_name = os.environ.get("PGDATABASE") or os.environ.get("DDBJ_DB_NAME")
                db_port = os.environ.get("PGPORT") or os.environ.get("DDBJ_DB_PORT")
                # taxonomy（g-actual の utax_*）は**環境に関係なく本番の g-actual**を読む（2026-12-30）。
                # g/e/w-test は毎週土曜に -actual で上書きされる写しで、utax_* は g-actual が毎日更新される。
                # 業務 DB が TEST（stg 系）でも g/e/w だけ本番に向けられるよう、ホストを DDBJ_DB_HOST で分ける
                # （未設定なら従来どおり DB_HOST）。
                self._conns[key] = psycopg2.connect(
                    host=os.environ.get("DDBJ_DB_HOST") or os.environ.get("DB_HOST"),
                    port=db_port,
                    dbname=db_name,
                    user=os.environ.get("DDBJ_DB_USER"),
                    password=os.environ.get("DDBJ_DB_PASS")
                )
            else:
                self._conns[key] = psycopg2.connect(
                    host=os.environ.get("DB_HOST"),
                    port=os.environ.get("DB_PORT"),
                    dbname=os.environ.get(db_env_name),
                    user=os.environ.get("DB_USER"),
                    password=os.environ.get("DB_PASS")
                )
        return self._conns[key]

    def get_tax_conn(self):
        return self._get_conn("tax", "", is_tax=True)

    def get_bp_conn(self):
        return self._get_conn("bp", "BP_DB_NAME")

    def get_bs_conn(self):
        return self._get_conn("bs", "BS_DB_NAME")

    def get_dra_conn(self):
        return self._get_conn("dra", "DRA_DB_NAME")

    def get_submitter_conn(self):
        return self._get_conn("submitter", "SUBMITTER_DB_NAME")

    def get_gea_conn(self):
        return self._get_conn("gea", "GEA_DB_NAME")

    def close_all(self):
        """全接続を閉じ、スロットを None に戻す。

        **None に戻すのが要点**。閉じた接続オブジェクトを残したままだと `_get_conn` の
        `is None` 判定を素通りし、次の取得で**閉じ済みの接続**を返してしまう。
        戻しておけば、閉じたあとに再び必要になっても張り直せる。
        """
        for key, conn in self._conns.items():
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns[key] = None