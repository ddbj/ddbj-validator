"""DDBJ Record（v3 JSON）の Trad（塩基配列）を、.ann と FASTA に書き出す。

ddbj の検証は、前処理・パース・ルール・autofix・レポートのすべてが .ann と FASTA の
ファイルを前提にしている。Record はそこへ入る手前で同じ内容の .ann / FASTA にして、
あとは何も変えずに通す。書き出した行が Record のどこだったかを控えておき（`write` の返す地図）、
結果には行番号と並べて Record の JSON Pointer（`record_path`）を載せる。

書き出すのは検証のための一時ファイルで、人が編集して登録に使うものではない。

Record → .ann の対応（record-level は COMMON、entry-level はその entry の下）:

    sequences.entries[].alias                 -> entry 名、FASTA の >名前
    sequences.entries[].sequence              -> FASTA
    sequences.entries[].topology == circular  -> TOPOLOGY / circular（全 entry がそうなら COMMON）
    sequences.entries[].division              -> DIVISION / division（全 entry で同じときだけ。COMMON）
    sequences.entries[].source_features[]     -> source。organism / mol_type / ff_definition は
                                                 qualifier に戻す。主たる source（/focus か
                                                 /transgenic、無ければ先頭）には common_source を
                                                 qualifier 名ごとに重ねる
    features[]（sequence_id が alias）        -> その entry の feature。書かれた順
    submission.submitters[]                   -> SUBMITTER（entries[].submitters[] は entry の下）
    sequences.publications[]                  -> REFERENCE（entries[].publications[] は entry の下）
    submission.comments[]                     -> COMMENT（改行ごとに line。entries[].comments[] も）
    sequences.structured_comments[]           -> ST_COMMENT（entries[].structured_comments[] も）
    sequences.keywords[]                      -> KEYWORD（entries[].keywords[] は entry の下）
    relations[]（source 無し / entry）        -> DBLINK（bioproject / biosample / sra）
    submission.hold_date                      -> DATE / hold_date（YYYYMMDD）
    keywords と provenance.submission_category -> DATATYPE / type（Record に datatype は無い）

.ann に書けないものは書かない（taxonomy_id、accession、CON の contig、GFF 由来の項目、
構造化コメントの位置 `after` など。ルールもそれらを見ない）。.ann の約束に収まらない
ものは、収めずにそのまま書く: 何が合わないかを言うのはルールの仕事で、ここで黙って
直すと検証したものと Record が別物になる。例外は .ann の 1 行に入らない改行とタブだけで、
コメントは行ごとの `line` に（空の行は書けないので落とす）、ほかは空白 1 つに置き換える。

.ann にすると意味の変わるものは書かずに、reader の結果（RCD…）として報告する:

    RCD0010 error    features[] の sequence_id がどの entry の alias でもない、または type が無い
                     （その feature は検証されない）
    RCD0020 error    entry に sequence が無い、または書くものが何も無い（その entry は検証されない）
    RCD0030 warning  contig の entry（CON）は .ann に書けない（その entry は検証されない）
    RCD0040 warning  record と entry の両方に keywords / structured_comments がある。.ann は
                     どちらか片方にしか書けない（ANN0610）ので、entry の側は検証されない
    RCD0050 warning  そのほか、書けずに検証されないもの: entry ごとに違う division（DIVISION は COMMON に
                     1 つ）、どの entry も指さない relation、形の違う qualifier や source_features の要素

ignore できるかの印（internal_ignore、JSON レポートの `external`）は level で決める: error は
検証されなかったものがあるという報告で、そのまま通すと見ていないものが公開されるので ignore 不可、
warning は ignore 可。

autofix はしない。前処理が .ann に対してする掃除（前後の空白や `"` を落とす、など）は Record には
及ばないので、その結果は warning に上げ、Record は変わっていないと添える。

形が Record でないもの（entry が object でない、alias が文字列でない・空・重複する）は検証を始めずに断る（RecordError）。
"""
import json
import re
from pathlib import Path

COMMON = "COMMON"

# Record の status -> .ann の status
_STATUS = {
    "unpublished":     "Unpublished",
    "in-press":        "In Press",
    "in-press-online": "In Press with E-pub",
    "online-only":     "Pure E-pub",
    "published":       "Published",
    "database-only":   "Published Only in Database",
}

# DBLINK に書く relation の db -> qualifier。SRA は仕様の fixture が insdc.sra、repository が sra
_LINKS = {
    "bioproject": "project",
    "biosample":  "biosample",
    "sra":        "sequence read archive",
    "insdc.sra":  "sequence read archive",
}

_SET_KINDS = ("WGS", "TSA", "TLS")

# .ann の 1 行を割ってしまう文字（前処理は str.splitlines で行に分ける）と、列を割るタブ
_BREAKS = re.compile("[\t\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]+")
_LINE_IN_MESSAGE = re.compile(r"\(Line (\d+)\)|^Line (\d+):")
# 前処理が各列の前後から落とす文字（apps/ddbj/preprocessor.py の STRIP_CHARS）。結果の entry 名はこれを落としたもの
_STRIPPED = ' \t\r\n"\u3000'
_UNKNOWN = "UNKNOWN"


class RecordError(ValueError):
    """Record として読めない（JSON でない、Trad の形でない）。"""


class _Writer:
    """.ann の行と、行ごとの来どころ、reader 自身の結果を溜める。

    来どころは `features`（feature ごとの Pointer）と `rows`（行ごとの [feature の番号, qualifier 名, 値の Pointer]）。
    feature の 1 行目には最初の qualifier が同居する。値の Pointer は feature の Pointer に続くものなら
    "." で始まる残りだけを持つ（大きな record で地図が .ann の何倍にもならないように）。
    """

    def __init__(self, file_name):
        self.file_name = file_name
        self.lines = []
        self.features = []
        self.rows = []
        self.findings = []
        self._entry = None    # 次の行の 1 列目に書く entry 名（1 回だけ）
        self._feature = None  # 次の qualifier 行の 2・3 列目に書く feature（1 回だけ）

    def entry(self, name):
        self.close()
        self._entry = name

    def feature(self, key, location, path):
        """feature を始める。最初の qualifier が同じ行に乗る。qualifier が無ければ `close` が単独で書く。"""
        self.close()
        self._feature = (key, location)
        self.features.append(path)

    def qualifier(self, name, value, path):
        """value が None なら値なし（4 列）。"""
        key, location = self._feature or ("", "")
        self._feature = None
        cols = [self._entry or "", key, location, name]
        if value is not None:
            cols.append(value)
        self._line(cols, name, path)

    def close(self):
        if self._feature:
            key, location = self._feature
            self._feature = None
            self._line([self._entry or "", key, location], None, None)

    def finding(self, rule, level, message, entry, path):
        self.findings.append({
            "rule": rule, "level": level, "message": message, "entry": entry, "target": "record",
            "file": self.file_name, "category": "record", "record_path": path,
            "internal_ignore": level != "error",
        })

    def map(self, entries):
        return {"features": self.features, "rows": self.rows, "entries": entries, "findings": self.findings}

    def _line(self, cols, name, path):
        self._entry = None
        self.lines.append("\t".join(_cell(c) for c in cols))
        base = self.features[-1]
        if path is not None and isinstance(base, str) and path.startswith(base):
            path = "." + path[len(base):]
        self.rows.append([len(self.features) - 1, _cell(name) if name else None, path])


def _name(alias):
    """結果に載る entry 名（.ann に書かれ、前処理を通ったあとの alias）。"""
    return _cell(alias).strip(_STRIPPED)


def _cell(value):
    """.ann の 1 列。行や列を割る文字は空白 1 つにする（それ以外は直さない）。"""
    return _BREAKS.sub(" ", "" if value is None else str(value))


def _ptr(*parts):
    """JSON Pointer（RFC 6901）。"""
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _list(value):
    return value if isinstance(value, list) else []


def _dict(value):
    return value if isinstance(value, dict) else {}


def _str(value):
    return value if isinstance(value, str) and value else None


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError) as e:
        raise RecordError(f"DDBJ Record として読めません: {e}") from e
    if not isinstance(record, dict) or not _list(_dict(record.get("sequences")).get("entries")):
        raise RecordError("Trad の DDBJ Record ではありません（sequences.entries がありません）")
    return record


def _check_shape(entries):
    """entry が object で、alias が空でない文字列で、重複しないこと。違えば RecordError。"""
    problems = []
    seen = {}
    for i, entry in enumerate(entries):
        here = _ptr("sequences", "entries", i)
        if not isinstance(entry, dict):
            problems.append(f"{here}: entry が object ではありません")
        elif not _str(entry.get("alias")) or not _name(entry["alias"]):
            problems.append(f"{here}/alias: alias が空でない文字列ではありません")
        elif _name(entry["alias"]) in seen:
            problems.append(f"{here}/alias: {seen[_name(entry['alias'])]}/alias と同じです（{entry['alias']!r}）")
        else:
            seen[_name(entry["alias"])] = here
    if problems:
        # 1 行で言う: web api が呼び出し側に返せるのは、出力の最後の 1 行だけ（runner._failure_message）
        more = f"（ほか {len(problems) - 20} 件）" if len(problems) > 20 else ""
        raise RecordError("DDBJ Record の sequences.entries を読めません: " + "; ".join(problems[:20]) + more)


def write(record, out_dir, stem):
    """Record を `<out_dir>/<stem>.ann` と `.fasta` に書き、(ann_path, fasta_path, map) を返す。

    map は .ann の行が Record のどこから来たか（_Writer.map）と、reader 自身の結果。
    同じものを `<stem>.ann.record.json` にも書く（検証ワーカーが結果に `record_path` を付けるのに読む）。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ann_path = out_dir / f"{stem}.ann"
    fasta_path = out_dir / f"{stem}.fasta"

    sequences = _dict(record.get("sequences"))
    entries = _list(sequences.get("entries"))
    _check_shape(entries)

    w = _Writer(ann_path.name)
    aliases = {entry["alias"] for entry in entries}
    features = {}
    for i, feature in enumerate(_list(record.get("features"))):
        sequence_id = _dict(feature).get("sequence_id")
        if not isinstance(sequence_id, str) or sequence_id not in aliases:
            w.finding("RCD0010", "error", f"The sequence_id of the feature is the alias of no entry. (Found: {sequence_id!r}) "
                      "The feature was not checked.", _UNKNOWN, _ptr("features", i))
        elif not _str(feature.get("type")):
            w.finding("RCD0010", "error", "The feature has no type. The feature was not checked.",
                      _name(sequence_id), _ptr("features", i))
        else:
            features.setdefault(sequence_id, []).append((i, feature))

    candidates = []  # (index, entry): sequence のある entry
    for i, entry in enumerate(entries):
        here = _ptr("sequences", "entries", i)
        left = len(features.get(entry["alias"], []))
        also = f" Nor were its {left} features." if left else ""
        if _str(entry.get("sequence")):
            candidates.append((i, entry))
        elif entry.get("contig"):
            w.finding("RCD0030", "warning", "An entry put together from others (contig) cannot be validated "
                      f"from a DDBJ Record yet. The entry was not checked.{also}", _name(entry["alias"]), here)
        else:
            w.finding("RCD0020", "error", f"The entry has no sequence. The entry was not checked.{also}",
                      _name(entry["alias"]), f"{here}/sequence")

    _common(w, record, sequences, candidates)
    links = _entry_links(w, record, entries)
    all_circular = _all_circular([e for _, e in candidates])
    written = []  # .ann に 1 行でも書いた entry。FASTA の entry はこれと同じ並びでなければならない（AXS0060）
    for i, entry in candidates:
        before = len(w.lines)
        _entry(w, record, sequences, entry, i, features.get(entry["alias"], []), links.get(i, []), all_circular)
        if len(w.lines) > before:
            written.append((i, entry))
        else:
            w.finding("RCD0020", "error", "The entry has no source feature, feature or anything else to check. "
                      "The entry was not checked.", _name(entry["alias"]), _ptr("sequences", "entries", i))

    with open(ann_path, "w", encoding="utf-8", errors="replace") as f:
        f.writelines(line + "\n" for line in w.lines)
    with open(fasta_path, "w", encoding="utf-8", errors="replace") as f:
        for _, entry in written:
            f.write(f">{_cell(entry['alias'])}\n{''.join(entry['sequence'].split())}\n//\n")
    record_map = w.map({_name(entry["alias"]): i for i, entry in written})
    map_path(ann_path).write_text(json.dumps(record_map, ensure_ascii=True), encoding="utf-8")
    return ann_path, fasta_path, record_map


def map_path(ann_path):
    return Path(f"{ann_path}.record.json")


def read_map(ann_path):
    """`write` が .ann の隣に置いた地図。Record 由来でなければ None。"""
    p = map_path(ann_path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def annotate(results, record_map):
    """結果に `record_path`（Record の JSON Pointer）を付け、reader 自身の結果を足して返す。

    ルールが返す行番号はたいてい feature の 1 行目で、どの qualifier かは名前で言う。その feature の
    行のうち同じ名前の最初の qualifier があればその値を、無ければ feature を指す。行番号の無い結果は
    メッセージの行（前処理の結果は `(Line N)` と書く）、それも無ければ entry を指す。配列の結果
    （行番号は FASTA のもの）は entry を指す。

    前処理の掃除（is_cleanup）は書き出した .ann にしか及ばない。Record では直っていないので、
    warning として数える。autofix の付く結果も同じで、-r では直さないと添える（メッセージは
    「足される」と言うものがある）。
    """
    features, rows, entries = record_map["features"], record_map["rows"], record_map["entries"]
    for res in results:
        if res.get("is_cleanup"):
            del res["is_cleanup"]
            res["level"] = "warning"
            res["message"] = f"{res.get('message', '')} (Only in the copy that was validated: the DDBJ Record was not changed.)"
        elif res.get("autofix"):
            res["message"] = f"{res.get('message', '')} (No autofix with a DDBJ Record: nothing was changed.)"
        path = None
        line = res.get("line_number")
        by_message = False
        if line is None:
            found = _LINE_IN_MESSAGE.search(str(res.get("message", "")))
            if found:
                line, by_message = int(found.group(1) or found.group(2)), True
        sequence = res.get("feature_type") == "sequence" or str(res.get("rule", "")).startswith("SEQ")
        if isinstance(line, int) and 1 <= line <= len(rows) and not sequence:
            feature, name, value = rows[line - 1]
            path = features[feature]
            wanted = res.get("qualifier")
            if by_message:
                wanted, at = name, line - 1
            elif wanted:
                at = next((j for j in _rows_of(rows, line - 1, feature) if rows[j][1] == wanted), None)
            if wanted and at is not None and rows[at][2] is not None:
                value = rows[at][2]
                path = path + value[1:] if value.startswith(".") else value
        if path is None and res.get("entry") in entries:
            path = _ptr("sequences", "entries", entries[res["entry"]])
        if path:
            res["record_path"] = path
    results.extend(record_map["findings"])
    return results


def _rows_of(rows, start, feature):
    """start から、同じ feature の行の番号を順に。"""
    j = start
    while j < len(rows) and rows[j][0] == feature:
        yield j
        j += 1


# --------------------------------------------------------------------------
# COMMON
# --------------------------------------------------------------------------
def _common(w, record, sequences, candidates):
    entries = [e for _, e in candidates]
    first = candidates[0][0] if candidates else 0
    submission = _dict(record.get("submission"))
    w.entry(COMMON)

    _submitter(w, _list(submission.get("submitters")), _ptr("submission", "submitters"))
    for i, pub in enumerate(_list(sequences.get("publications"))):
        _reference(w, pub, _ptr("sequences", "publications", i))
    for i, comment in enumerate(_list(submission.get("comments"))):
        _comment(w, comment, _ptr("submission", "comments", i))
    for i, block in enumerate(_list(sequences.get("structured_comments"))):
        _st_comment(w, block, _ptr("sequences", "structured_comments", i))

    hold_date = submission.get("hold_date")
    if hold_date:
        w.feature("DATE", "", _ptr("submission", "hold_date"))
        w.qualifier("hold_date", str(hold_date).replace("-", ""), _ptr("submission", "hold_date"))

    keywords = _list(sequences.get("keywords"))
    category = _dict(record.get("provenance")).get("submission_category")
    names = [k for k in keywords if isinstance(k, str)]
    by_keywords = any(k in names for k in _SET_KINDS) or _tpa(names) or "MGA" in names
    said = _ptr("sequences", "keywords") if by_keywords else _ptr("provenance", "submission_category")
    datatype = _datatype(names, category)
    if datatype:
        w.feature("DATATYPE", "", said)
        w.qualifier("type", datatype, said)
    if keywords:
        w.feature("KEYWORD", "", _ptr("sequences", "keywords"))
        for i, keyword in enumerate(keywords):
            w.qualifier("keyword", keyword, _ptr("sequences", "keywords", i))

    # DIVISION は COMMON にしか書けない。全 entry で同じときだけ書く。TSA は、言わない entry があっても
    # keywords / category から TSA（ルールは TSA かどうかを DIVISION で見る）
    divisions = {e.get("division") if isinstance(e.get("division"), str) else None for e in entries}
    if len(divisions) == 1 and None not in divisions:
        w.feature("DIVISION", "", _ptr("sequences", "entries", first, "division"))
        w.qualifier("division", divisions.pop(), _ptr("sequences", "entries", first, "division"))
    elif divisions <= {None, "TSA"} and _kind(names, category) == "TSA":
        w.feature("DIVISION", "", said)
        w.qualifier("division", "TSA", said)
    elif len(divisions - {None}) > 1:
        w.finding("RCD0050", "warning", "The entries are of more than one division "
                  f"({', '.join(sorted(divisions - {None}))}). The division was not checked.", "ALL", _ptr("sequences", "entries"))

    if _all_circular(entries):
        w.feature("TOPOLOGY", "", _ptr("sequences", "entries", first, "topology"))
        w.qualifier("circular", None, _ptr("sequences", "entries", first, "topology"))

    _dblink(w, [(i, r) for i, r in enumerate(_list(record.get("relations")))
                if isinstance(r, dict) and not r.get("source")])
    w.close()


def _all_circular(entries):
    return bool(entries) and all(e.get("topology") == "circular" for e in entries)


def _tpa(keywords):
    return any(k == "TPA" or k.startswith("TPA:") for k in keywords)


def _kind(keywords, category):
    """セットの種類（WGS / TSA / TLS）。keywords が言えばそれ、無ければ submission_category。"""
    kind = next((k for k in _SET_KINDS if k in keywords), None)
    return kind or (category if isinstance(category, str) and category in _SET_KINDS else None)


def _datatype(keywords, category):
    """keywords（無ければ submission_category）から .ann の DATATYPE。該当が無ければ None。

    TSA は DATATYPE ではなく DIVISION（第三者のものだけ TPA-TSA）。完全長ゲノム（GNM）に DATATYPE は無い。
    """
    kind = _kind(keywords, category)
    if _tpa(keywords):
        return f"TPA-{kind}" if kind else "TPA"
    if kind in ("WGS", "TLS"):
        return kind
    return "MGA" if "MGA" in keywords else None


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------
def _entry(w, record, sequences, entry, index, features, links, all_circular):
    base = ("sequences", "entries", index)
    alias = _name(entry["alias"])
    w.entry(entry["alias"])

    if entry.get("submitters"):
        _submitter(w, _list(entry.get("submitters")), _ptr(*base, "submitters"))
    for i, pub in enumerate(_list(entry.get("publications"))):
        _reference(w, pub, _ptr(*base, "publications", i))
    for i, comment in enumerate(_list(entry.get("comments"))):
        _comment(w, comment, _ptr(*base, "comments", i))

    # KEYWORD と ST_COMMENT は COMMON と entry の両方には書けない（ANN0610 fatal）。Record では両方に
    # 書けるので、record が持つときは entry の側を書かずに、見ていないと報告する
    for key, of_record, name in (("structured_comments", sequences.get("structured_comments"), "structured comments"),
                                 ("keywords", sequences.get("keywords"), "keywords")):
        if entry.get(key) and of_record:
            w.finding("RCD0040", "warning", f"The record and the entry both have {name}. Those of the entry were not checked.",
                      alias, _ptr(*base, key))
        elif key == "structured_comments":
            for i, block in enumerate(_list(entry.get(key))):
                _st_comment(w, block, _ptr(*base, key, i))
        elif _list(entry.get(key)):
            w.feature("KEYWORD", "", _ptr(*base, key))
            for i, keyword in enumerate(entry[key]):
                w.qualifier("keyword", keyword, _ptr(*base, key, i))

    if entry.get("topology") == "circular" and not all_circular:
        w.feature("TOPOLOGY", "", _ptr(*base, "topology"))
        w.qualifier("circular", None, _ptr(*base, "topology"))

    _dblink(w, links)

    sources = [(i, s) for i, s in enumerate(_list(entry.get("source_features"))) if isinstance(s, dict)]
    for i, feature in enumerate(_list(entry.get("source_features"))):
        if not isinstance(feature, dict):
            w.finding("RCD0050", "warning", "The source feature is not an object. It was not checked.",
                      alias, _ptr(*base, "source_features", i))
    main = _main_source([s for _, s in sources], len("".join(_str(entry.get("sequence")).split())))
    common = _dict(sequences.get("common_source"))
    for i, feature in sources:
        _source(w, feature, common if feature is main else {}, _ptr(*base, "source_features", i),
                _ptr("sequences", "common_source"), alias)

    for i, feature in features:
        w.feature(feature.get("type"), feature.get("location"), _ptr("features", i))
        qualifiers = _dict(feature.get("qualifiers"))
        if "locus_tag" not in qualifiers and feature.get("locus_tag_id"):
            prefix = _locus_tag_prefix(record)
            if prefix:
                w.qualifier("locus_tag", f"{prefix}_{feature['locus_tag_id']}", _ptr("features", i, "locus_tag_id"))
        _qualifiers(w, qualifiers, _ptr("features", i, "qualifiers"), alias)
    w.close()


def _main_source(sources, length):
    """common_source を重ねる source。ルールが main source とするもの（common.features.get_main_source）と
    同じ順で決める: /focus か /transgenic のあるもの、配列の全長（1..長さ）のもの、最初のもの。"""
    for feature in sources:
        q = _dict(_dict(feature.get("source")).get("qualifiers"))
        if "focus" in q or "transgenic" in q:
            return feature
    for feature in sources:
        if length and "".join(_str(feature.get("location")).split()) == f"1..{length}":
            return feature
    return sources[0] if sources else None


def _source(w, feature, common, path, common_path, alias):
    own = _dict(feature.get("source"))
    w.feature("source", feature.get("location"), path)

    def first(key, getter):
        if getter(own) is not None:
            return getter(own), f"{path}/source/{key}"
        if getter(common) is not None:
            return getter(common), f"{common_path}/{key}"
        return None, None

    organism, organism_path = first("organism/name", lambda s: _dict(s.get("organism")).get("name"))
    if organism is not None:
        w.qualifier("organism", organism, organism_path)
    mol_type, mol_type_path = first("mol_type", lambda s: s.get("mol_type"))
    if mol_type is not None:
        w.qualifier("mol_type", mol_type, mol_type_path)

    own_q = _dict(own.get("qualifiers"))
    for name, values in _dict(common.get("qualifiers")).items():
        if name not in own_q:
            _qualifier_values(w, name, values, f"{common_path}/qualifiers{_ptr(name)}", alias)
    _qualifiers(w, own_q, f"{path}/source/qualifiers", alias)

    definition = _list(feature.get("definition"))
    if definition:
        w.qualifier("ff_definition", definition[0], f"{path}/definition/0")


def _qualifiers(w, qualifiers, path, alias):
    for name, values in qualifiers.items():
        _qualifier_values(w, name, values, path + _ptr(name), alias)


def _qualifier_values(w, name, values, path, alias):
    """qualifier の値は object の list（値なしは {}）。そうでないものは書かずに報告する。"""
    if not isinstance(values, list):
        w.finding("RCD0050", "warning", f"The values of the qualifier '{_cell(name)}' are not a list. They were not checked.",
                  alias, path)
        return
    for i, q in enumerate(values):
        if isinstance(q, dict):
            w.qualifier(name, q.get("value"), f"{path}/{i}")
        else:
            w.finding("RCD0050", "warning", f"The value of the qualifier '{_cell(name)}' is not an object. It was not checked.",
                      alias, f"{path}/{i}")


def _locus_tag_prefix(record):
    prefixes = [p.get("prefix") for project in _list(record.get("projects")) if isinstance(project, dict)
                for p in _list(project.get("locus_tag_prefix")) if isinstance(p, dict) and p.get("prefix")]
    return prefixes[0] if len(prefixes) == 1 else None


# --------------------------------------------------------------------------
# メタデータ
# --------------------------------------------------------------------------
def _submitter(w, people, path):
    people = [(i, p) for i, p in enumerate(people) if isinstance(p, dict)]
    if not people:
        return
    w.feature("SUBMITTER", "", path)

    # 連絡先の人が著者でもあるときは、abbreviation を持つ（仕様の fixture）。持たなければ著者ではない
    seen = set()
    for i, person in people:
        name = _str(person.get("abbreviation"))
        if name and name not in seen:
            seen.add(name)
            w.qualifier("ab_name", name, f"{path}/{i}/abbreviation")
    for i, person in people:
        for j, org in enumerate(_list(person.get("organizations"))):
            name = _str(_dict(org).get("name"))
            if _dict(org).get("type") == "consortium" and name and name not in seen:
                seen.add(name)
                w.qualifier("consrtm", name, f"{path}/{i}/organizations/{j}/name")

    contact = next(((i, p) for i, p in people if p.get("role") == "contact"), None)
    if not contact:
        return
    i, person = contact
    here = f"{path}/{i}"
    for key, name in (("name", "contact"), ("email", "email"), ("phone", "phone")):
        if person.get(key):
            w.qualifier(name, person[key], f"{here}/{key}")
    home = next(((j, o) for j, o in enumerate(_list(person.get("organizations")))
                 if isinstance(o, dict) and o.get("type") != "consortium"), None)
    if not home:
        return
    j, org = home
    there = f"{here}/organizations/{j}"
    for key, name in (("name", "institute"), ("department", "department"), ("url", "url")):
        if org.get(key):
            w.qualifier(name, org[key], f"{there}/{key}")
    address = _dict(org.get("address"))
    for key, name in (("country", "country"), ("state", "state"), ("city", "city"),
                      ("street", "street"), ("postal_code", "zip")):
        if address.get(key):
            w.qualifier(name, address[key], f"{there}/address/{key}")


def _reference(w, pub, path):
    if not isinstance(pub, dict):
        return
    w.feature("REFERENCE", "", path)
    if pub.get("title"):
        w.qualifier("title", pub["title"], f"{path}/title")
    for i, author in enumerate(_list(pub.get("authors"))):
        if _dict(author).get("abbreviation"):
            w.qualifier("ab_name", author["abbreviation"], f"{path}/authors/{i}/abbreviation")
    for i, name in enumerate(_list(pub.get("consortiums"))):
        if name:
            w.qualifier("consrtm", name, f"{path}/consortiums/{i}")
    if pub.get("status"):
        status = pub["status"]
        w.qualifier("status", _STATUS.get(status, status) if isinstance(status, str) else status, f"{path}/status")
    if pub.get("date"):
        w.qualifier("year", str(pub["date"])[:4], f"{path}/date")
    for key, name in (("journal", "journal"), ("volume", "volume"), ("issue", "issue"),
                      ("pages_from", "start_page"), ("pages_to", "end_page"), ("doi", "doi")):
        if pub.get(key):
            w.qualifier(name, pub[key], f"{path}/{key}")


def _comment(w, comment, path):
    if not isinstance(comment, str):
        return
    w.feature("COMMENT", "", path)
    for line in comment.split("\n"):
        if line.strip():
            w.qualifier("line", line, path)


def _st_comment(w, block, path):
    if not isinstance(block, dict):
        return
    w.feature("ST_COMMENT", "", path)
    w.qualifier("tagset_id", block.get("tagset_id", ""), f"{path}/tagset_id")
    fields = _dict(block.get("fields"))
    order = list(dict.fromkeys(k for k in _list(block.get("field_order")) if isinstance(k, str) and k in fields))
    for name in order + sorted(k for k in fields if k not in order):
        w.qualifier(name, fields[name], f"{path}/fields{_ptr(name)}")


def _entry_links(w, record, entries):
    """entry を source にする relation を、その entry の番号ごとに。alias か accession で名指す（1 つの relation は 1 回）。

    DBLINK に書く相手（bioproject / biosample / sra）なのにどの entry も指さないものは報告する。
    """
    by_name = {}
    for i, entry in enumerate(entries):
        for key in ("alias", "accession"):
            if _str(entry.get(key)):
                by_name.setdefault((key, entry[key]), i)
    links = {}
    for i, relation in enumerate(_list(record.get("relations"))):
        source = _dict(_dict(relation).get("source"))
        if source.get("type") != "entry":
            continue
        at = next((by_name[(key, source[key])] for key in ("alias", "accession")
                   if _str(source.get(key)) and (key, source[key]) in by_name), None)
        if at is not None:
            links.setdefault(at, []).append((i, relation))
        elif isinstance(_dict(relation.get("target")).get("db"), str) and relation["target"]["db"] in _LINKS:
            w.finding("RCD0050", "warning", "The relation names an entry that is not in the record. It was not checked.",
                      "ALL", _ptr("relations", i, "source"))
    return links


def _dblink(w, relations):
    rows = []
    for i, relation in relations:
        target = _dict(relation.get("target"))
        name = _LINKS.get(target.get("db")) if isinstance(target.get("db"), str) else None
        if name and target.get("id"):
            rows.append((name, target["id"], _ptr("relations", i)))
    if not rows:
        return
    w.feature("DBLINK", "", rows[0][2])
    for name in dict.fromkeys(_LINKS.values()):
        for row_name, value, path in rows:
            if row_name == name:
                w.qualifier(name, value, f"{path}/target/id")
