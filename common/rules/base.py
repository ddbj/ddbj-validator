def is_fatal(level):
    """level が FATAL か（大文字小文字は問わない）。FATAL の結果は ignore できない。"""
    return str(level or "").lower() == "fatal"


class BaseRule:
    # クラス変数（デフォルト値）
    rule_id = "UNKNOWN"
    alternate_id = "-"
    target = ""
    description = ""
    requires_rdb = False
    requires_network = False
    requires_auth = False
    # エントリ部（または FASTA）が無いと正しく判定できないルール。
    # ddbj の --common-only（COMMON だけを検証）では登録しない（apps/ddbj/validator.py）。
    requires_entries = False
    is_file_level = False
    is_submission_level = False   
    # ignore できる error か（JSON の `external`。TSM は external: false の error で公開を止める）。
    # 印はルールのクラスに持たせる（2026-12-18）。表（rule catalogue）の Internal ignore 列が
    # false のものは、自分の rule_id なら `internal_ignore = False`（そのクラスが出す ID はすべて
    # ignore 不可）、1 クラスで複数の ID を出し一部だけ ignore 不可のときはその ID を
    # `non_ignorable_ids` に書く。既定は ignore 可。
    internal_ignore = True
    non_ignorable_ids = frozenset()
    
    def validate(self, record, context):
        """
        各ルールで必ず上書き（オーバーライド）するメソッド。
        エラーがなければ空のリストを返す。
        """
        raise NotImplementedError("This method must be overridden in subclasses")

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        """
        ファイル単位で一括評価するルールでオーバーライドする
        """
        raise NotImplementedError("This method must be overridden in subclasses for file level rules")

    def validate_submission(self, parsed_files, context):
        """
        全提出ファイル群を横断して評価する
        """
        raise NotImplementedError("This method must be overridden in subclasses for submission level rules")

    # ==============================================================
    # インデックスを利用したフィーチャー取得メソッド
    # ==============================================================
    def get_features(self, record, feature_type=None):
        """
        指定されたタイプのフィーチャーを取得する。
        """
        if feature_type is None:
            return record.features
            
        if hasattr(record, 'features_by_type'):
            return record.features_by_type.get(feature_type, [])
        else:
            # フォールバック (万が一インデックスが無い場合)
            return [f for f in record.features if f.type == feature_type]

    def get_features_by_locus_tag(self, record, locus_tag):
        """
        指定された locus_tag を持つフィーチャーを取得する。
        """
        if hasattr(record, 'features_by_locus_tag'):
            return record.features_by_locus_tag.get(locus_tag, [])
        else:
            return [f for f in record.features if locus_tag in f.qualifiers.get("locus_tag", [])]

    # ==============================================================
    # クロスレコード走査ヘルパー（ルール共通の定型ロジック）
    # ==============================================================
    def iter_unique_qualifier_values(self, records, feature_type, qualifier, strip=False):
        """
        全レコードの指定フィーチャー／クオリファイアを走査し、値の重複を除きながら
        (record, feature, value) を順に yield する。
        strip=True の場合は値を strip() してから重複判定・yield する。
        """
        checked = set()
        for record in records.values():
            for feature in self.get_features(record, feature_type):
                if qualifier in feature.qualifiers:
                    for raw_value in feature.qualifiers[qualifier]:
                        value = raw_value.strip() if strip else raw_value
                        if value not in checked:
                            checked.add(value)
                            yield record, feature, value

    def has_qualifier_anywhere(self, records, feature_type, qualifier):
        """
        records 全体で、指定フィーチャーに当該クオリファイアが1つでも存在すれば True を返す。
        """
        for record in records.values():
            for feature in self.get_features(record, feature_type):
                if qualifier in feature.qualifiers:
                    return True
        return False

    @staticmethod
    def extract_accessions(feature, qualifier, prefix):
        """
        feature の当該クオリファイア値のうち、prefix で始まるものをリストで返す。
        """
        return [v for v in feature.qualifiers.get(qualifier, []) if v.startswith(prefix)]

    # ==============================================================
    # 既存の format_result をラップし、フィーチャーから自動でメタデータを取るメソッド
    # ==============================================================
    def feature_result(self, record, feature, message, level="error", qualifier="", **kwargs):
        """
        フィーチャーオブジェクトを渡すだけで、line_numberやlocationを自動補完して結果を生成する
        """
        return self.format_result(
            entry_id=record.id,
            message=message,
            level=level,
            feature_type=feature.type,
            qualifier=qualifier,
            location=getattr(feature, 'original_location', ""),
            line_number=getattr(feature, 'line_number', None),
            **kwargs  # 受け取った任意の追加引数(autofix等)を下へ流す
        )

    def format_result(self, entry_id, message, level="warning", feature_type="", location="", qualifier="", line_number=None, **kwargs):
        """
        エラー結果のフォーマットを統一するためのヘルパーメソッド
        """
        res = {
            "level": level,
            "rule": self.rule_id,
            "target": self.target,
            "entry": entry_id,
            "feature_type": feature_type,
            "location": location,
            "qualifier": qualifier,
            "line_number": line_number,
            "message": message,
            "internal_ignore": self.internal_ignore
        }
        # ignore できるかはクラスの印だけで決める（呼び出し側からは渡さない）
        kwargs.pop("internal_ignore", None)
        res.update(kwargs)  # 受け取った任意の追加引数(autofix等)を辞書にマージ
        res["internal_ignore"] = self.is_ignorable(res["rule"], res["level"])
        return res

    def is_ignorable(self, rule_id, level=None):
        """この rule_id の結果を ignore できるか。

        FATAL は「DB にロードできない」という位置付けなので常に ignore 不可（2026-12-21。表の Level が FATAL なら Internal ignore は false）。
        クラスの `internal_ignore` が False なら、出す ID はすべて ignore 不可（patent の
        PAT_SEQUENCE のように 1 クラスで複数の ID を出すものを含む）。True なら、
        `non_ignorable_ids` に書いた ID だけ ignore 不可。"""
        if is_fatal(level):
            return False
        return self.internal_ignore and rule_id not in self.non_ignorable_ids