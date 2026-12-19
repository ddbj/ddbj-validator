"""SeqRecord（ddbj パーサ出力）のフィーチャー走査ユーティリティ。

もとは apps/ddbj/utils/features.py と apps/ddbj/db_metadata.py にあったが、
common/db_taxonomy.py（biosample / bioproject も使う）が apps.ddbj を import する逆依存になっていたため
common へ移した。ddbj 側の旧モジュールは互換の再エクスポートだけを残す。
"""
def get_features(record, feature_type=None):
    """
    SeqRecordから指定された型のフィーチャーのリストを安全かつ高速に取得する共通関数。
    """
    if not record:
        return []
        
    if not feature_type:
        return record.features
        
    # Parserで構築した高速な辞書インデックスがあればそれを利用する
    if hasattr(record, 'features_by_type'):
        return record.features_by_type.get(feature_type, [])
        
    # インデックスがない場合のフォールバック（通常のリスト検索）
    return [f for f in record.features if f.type == feature_type]

def is_common_template_feature(feature):
    """COMMON テンプレート（COMMON の source 1..E）から全 entry へ複製された feature か。

    パーサ（apps/ddbj/parser.py）が複製時に from_common を立てる。ファイル上の実体は COMMON ブロックの
    1 箇所だけなので、entry ごとに同じ提案・報告を重ねたくない処理はこれで判定する。
    """
    return bool(getattr(feature, "from_common", False))


def is_pseudogene(feature):
    """pseudogene（/pseudo または /pseudogene 付き）のフィーチャーか。

    pseudogene は翻訳されないため、翻訳に関わる検証・autofix（transl_table の要求や
    アミノ酸翻訳）の対象から除外する。
    """
    return "pseudo" in feature.qualifiers or "pseudogene" in feature.qualifiers

def get_organisms_from_records(records):
    """
    レコード内の source フィーチャーから organism と metagenome_source を抽出する。
    """
    organisms = set()
    for record in records.values():
        for feature in get_features(record, "source"):
            for org in feature.qualifiers.get("organism", []):
                organisms.add(org.strip())
            for org in feature.qualifiers.get("metagenome_source", []):
                organisms.add(org.strip())
    return list(organisms)


# main source を決めるときに「明示の main」とみなす qualifier（値の無い qualifier なので名前があるかで判定）
MAIN_SOURCE_QUALIFIERS = ("focus", "transgenic")


def is_explicit_main_source(feature):
    """/focus か /transgenic を持つ source か。"""
    return any(q in feature.qualifiers for q in MAIN_SOURCE_QUALIFIERS)


def _is_full_length_source(feature, seq_len):
    """source の location が 1..配列長 と一致し、partial（< >）が無いか。"""
    loc = getattr(feature, "location", None)
    if loc is None or seq_len <= 0:
        return False
    orig = str(getattr(feature, "original_location", "") or "")
    if "<" in orig or ">" in orig or "<" in str(loc) or ">" in str(loc):
        return False
    try:
        return int(loc.start) == 0 and int(loc.end) == seq_len and len(loc) == seq_len
    except (TypeError, ValueError):
        return False


def get_main_source(record):
    """entry の main source を決める（現行 TSUNAMI の getMainSource / FFmaker の MakeSrcList と同じ順）。

    1. /focus か /transgenic のある source（複数あれば ann で先のもの。複数自体は ANN1735 等で error）
    2. location が配列の全長（1..長さ、partial なし）と一致する source のうち ann で先のもの
    3. 最初の source
    CON（validator は CONTIG から配列を組まないので record.seq が空）は 2 を飛ばして 3。

    戻り値は (feature, how)。how は "explicit" / "full_length" / "first"。source が無ければ (None, None)。
    """
    sources = get_features(record, "source")
    if not sources:
        return None, None
    for f in sources:
        if is_explicit_main_source(f):
            return f, "explicit"
    try:
        seq_len = len(record.seq) if getattr(record, "seq", None) is not None else 0
    except Exception:
        seq_len = 0
    for f in sources:
        if _is_full_length_source(f, seq_len):
            return f, "full_length"
    return sources[0], "first"


# mitochondrial genetic code を使う /organelle
_MITO_ORGANELLES = ("mitochondrion", "mitochondrion:kinetoplast", "hydrogenosome")
# plastid genetic code を使う /organelle（plastid で始まるものに加えて）。
# nitroplast は FFmaker に合わせて追加。chromatophore は FFmaker 表に無いが plastid 側のまま（2026-12-15 決定）
_PLASTID_ORGANELLES = ("nitroplast", "chromatophore")
# plastid code が Taxonomy に無いときの既定（FFmaker と同じ）
_DEFAULT_PLASTID_CODE = 11


def get_expected_transl_table(record, tax_data):
    """
    main source（get_main_source）の学名とオルガネラから期待される transl_table を返す。
    見つからない場合は 0 を返す。
    """
    feature, _how = get_main_source(record)
    if feature is None:
        return 0

    org = feature.qualifiers.get("organism", [""])[0]
    organelle = feature.qualifiers.get("organelle", [""])[0].strip().lower()

    t_data = tax_data.get(org) if tax_data else None
    if not t_data or t_data.get("status") not in ("valid", "fixable"):
        return 0

    if organelle in _MITO_ORGANELLES:
        return t_data.get("mi_code", 0)
    if organelle.startswith("plastid") or organelle in _PLASTID_ORGANELLES:
        return t_data.get("pl_code", 0) or _DEFAULT_PLASTID_CODE
    # nucleomorph・/organelle なし・その他は核の genetic code
    return t_data.get("gen_code", 0)
