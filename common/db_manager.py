import os
import psycopg2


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
    """taxonomy（g-actual の utax_*）と journal の DB 接続を管理する。

    **直接 SQL で引くのはこれだけ**（2027-01-01）。BioProject / BioSample / DRA / GEA / submitter の
    参照は record API で引く（`common/record_api.py`。業務 DB への接続口は消した）。

    **接続はプロセス内で共有する**（`_conns` はクラス属性）。`DatabaseManager()` は使い捨ての形でも
    呼ばれる。インスタンスごとに持つと呼ばれた回数ぶん接続が増え、1 プロセスで複数の検証を回す
    E2E ハーネスではロールの接続数上限に当たってルールが黙ってスキップされる。

    `ProcessPoolExecutor` のワーカーは別プロセスなのでクラス属性も別になる（共有されない）。
    """
    _conns = {"tax": None}

    def get_tax_conn(self):
        if self._conns.get("tax") is None:
            # taxonomy（g-actual の utax_*）は**環境に関係なく本番の g-actual**を読む（2026-12-30）。
            # g/e/w-test は毎週土曜に -actual で上書きされる写しで、utax_* は g-actual が毎日更新される。
            # ホストは DDBJ_DB_HOST（未設定なら DB_HOST）。
            self._conns["tax"] = psycopg2.connect(
                host=os.environ.get("DDBJ_DB_HOST") or os.environ.get("DB_HOST"),
                port=os.environ.get("PGPORT") or os.environ.get("DDBJ_DB_PORT"),
                dbname=os.environ.get("PGDATABASE") or os.environ.get("DDBJ_DB_NAME"),
                user=os.environ.get("DDBJ_DB_USER"),
                password=os.environ.get("DDBJ_DB_PASS"),
            )
        return self._conns["tax"]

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