"""DDBJ Record（v3 JSON）の Trad（塩基配列）を、.ann と FASTA に書き出す。

ddbj の検証は、前処理・パース・ルール・autofix・レポートのすべてが .ann と FASTA の
ファイルを前提にしている。Record はそこへ入る手前で同じ内容の .ann / FASTA にして、
あとは何も変えずに通す。書き出した行が Record のどこだったかを控えておき（`paths`）、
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
直すと検証したものと Record が別物になる。例外は .ann の 1 行に入らない改行だけで、
コメントは行ごとの `line` に、ほかの値は空白 1 つに置き換える。
"""
import json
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


class RecordError(ValueError):
    """Record として読めない（JSON でない、Trad の形でない）。"""


class _Writer:
    """.ann の行と、行ごとの来どころを溜める。

    来どころ（`paths` の要素）は {"feature": その行の feature の Pointer, "qualifier": その行の qualifier 名,
    "value": その値の Pointer}。feature の 1 行目には最初の qualifier が同居する。
    """

    def __init__(self):
        self.lines = []
        self.paths = []
        self._path = None     # 書いている feature の Pointer
        self._entry = None    # 次の行の 1 列目に書く entry 名（1 回だけ）
        self._feature = None  # 次の qualifier 行の 2・3 列目に書く feature（1 回だけ）

    def entry(self, name):
        self._entry = name

    def feature(self, key, location, path):
        """feature を始める。最初の qualifier が同じ行に乗る。qualifier が無ければ `close` が単独で書く。"""
        self.close()
        self._feature = (key, location or "")
        self._path = path

    def qualifier(self, name, value, path):
        """value が None なら値なし（4 列）。"""
        key, location = self._feature or ("", "")
        self._feature = None
        self._line(key, location, name, value, path)

    def close(self):
        if self._feature:
            key, location = self._feature
            self._feature = None
            self._line(key, location, "", None, None)

    def _line(self, key, location, name, value, path):
        cols = [self._entry or "", key, location, name]
        self._entry = None
        if value is not None:
            cols.append(_one_line(value))
        self.lines.append("\t".join(cols) if name else "\t".join(cols).rstrip("\t"))
        self.paths.append({"feature": self._path, **({"qualifier": name, "value": path} if name else {})})


def _one_line(value):
    return " ".join(str(value).splitlines()) if "\n" in str(value) or "\r" in str(value) else str(value)


def _ptr(*parts):
    """JSON Pointer（RFC 6901）。"""
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _list(value):
    return value if isinstance(value, list) else []


def _dict(value):
    return value if isinstance(value, dict) else {}


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError) as e:
        raise RecordError(f"DDBJ Record として読めません: {e}") from e
    if not isinstance(record, dict) or not _list(_dict(record.get("sequences")).get("entries")):
        raise RecordError("Trad の DDBJ Record ではありません（sequences.entries がありません）")
    return record


def write(record, out_dir, stem):
    """Record を `<out_dir>/<stem>.ann` と `.fasta` に書き、(ann_path, fasta_path, paths) を返す。

    paths[i] は .ann の i+1 行目の来どころ（_Writer）。
    同じ並びを `<stem>.ann.record.json` にも書く（検証ワーカーが結果に `record_path` を付けるのに読む）。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    w = _Writer()
    sequences = _dict(record.get("sequences"))
    entries = [e for e in _list(sequences.get("entries")) if isinstance(e, dict)]

    _common(w, record, sequences, entries)

    features = {}
    for i, feature in enumerate(_list(record.get("features"))):
        if isinstance(feature, dict):
            features.setdefault(feature.get("sequence_id"), []).append((i, feature))
    links = _entry_links(record)
    all_circular = _all_circular(entries)

    for i, entry in enumerate(entries):
        _entry(w, record, sequences, entry, i, features.get(entry.get("alias"), []), links, all_circular)
    w.close()

    ann_path = out_dir / f"{stem}.ann"
    fasta_path = out_dir / f"{stem}.fasta"
    ann_path.write_text("".join(line + "\n" for line in w.lines), encoding="utf-8")
    with open(fasta_path, "w", encoding="utf-8") as f:
        for entry in entries:
            f.write(f">{entry.get('alias', '')}\n{entry.get('sequence') or ''}\n//\n")
    map_path(ann_path).write_text(json.dumps(w.paths), encoding="utf-8")
    return ann_path, fasta_path, w.paths


def map_path(ann_path):
    return Path(f"{ann_path}.record.json")


def read_map(ann_path):
    """`write` が .ann の隣に置いた行 → JSON Pointer の並び。Record 由来でなければ None。"""
    p = map_path(ann_path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def annotate(results, paths):
    """行番号のある結果に `record_path`（Record の JSON Pointer）を付ける。

    ルールが返す行番号はたいてい feature の 1 行目で、どの qualifier かは名前で言う。その feature の
    行のうち同じ名前の最初の qualifier があればその値を、無ければ feature を指す。
    """
    for res in results:
        line = res.get("line_number")
        if not isinstance(line, int) or not 1 <= line <= len(paths):
            continue
        here = paths[line - 1]
        path = here.get("feature")
        name = res.get("qualifier")
        if name:
            for row in paths[line - 1:]:
                if row.get("feature") != here.get("feature"):
                    break
                if row.get("qualifier") == name:
                    path = row["value"]
                    break
        if path:
            res["record_path"] = path
    return results


# --------------------------------------------------------------------------
# COMMON
# --------------------------------------------------------------------------
def _common(w, record, sequences, entries):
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

    keywords = [k for k in _list(sequences.get("keywords")) if isinstance(k, str)]
    datatype = _datatype(keywords, _dict(record.get("provenance")).get("submission_category"))
    if datatype:
        w.feature("DATATYPE", "", _ptr("sequences", "keywords"))
        w.qualifier("type", datatype, _ptr("sequences", "keywords"))
    if keywords:
        w.feature("KEYWORD", "", _ptr("sequences", "keywords"))
        for i, keyword in enumerate(keywords):
            w.qualifier("keyword", keyword, _ptr("sequences", "keywords", i))

    divisions = {e.get("division") for e in entries}
    if len(divisions) == 1 and None not in divisions:
        w.feature("DIVISION", "", _ptr("sequences", "entries", 0, "division"))
        w.qualifier("division", divisions.pop(), _ptr("sequences", "entries", 0, "division"))

    if _all_circular(entries):
        w.feature("TOPOLOGY", "", _ptr("sequences", "entries", 0, "topology"))
        w.qualifier("circular", None, _ptr("sequences", "entries", 0, "topology"))

    _dblink(w, [(i, r) for i, r in enumerate(_list(record.get("relations")))
                if isinstance(r, dict) and not r.get("source")])
    w.close()


def _all_circular(entries):
    return bool(entries) and all(e.get("topology") == "circular" for e in entries)


def _datatype(keywords, category):
    """keywords（無ければ submission_category）から .ann の DATATYPE。該当が無ければ None。

    TSA は DATATYPE ではなく DIVISION（第三者のものだけ TPA-TSA）。完全長ゲノム（GNM）に DATATYPE は無い。
    """
    tpa = any(k == "TPA" or k.startswith("TPA:") for k in keywords)
    kind = next((k for k in _SET_KINDS if k in keywords), None)
    if kind is None and category in _SET_KINDS:
        kind = category
    if tpa:
        return f"TPA-{kind}" if kind else "TPA"
    if kind in ("WGS", "TLS"):
        return kind
    return "MGA" if "MGA" in keywords else None


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------
def _entry(w, record, sequences, entry, index, features, links, all_circular):
    base = ("sequences", "entries", index)
    w.entry(entry.get("alias", ""))

    if entry.get("submitters"):
        _submitter(w, _list(entry.get("submitters")), _ptr(*base, "submitters"))
    for i, pub in enumerate(_list(entry.get("publications"))):
        _reference(w, pub, _ptr(*base, "publications", i))
    for i, comment in enumerate(_list(entry.get("comments"))):
        _comment(w, comment, _ptr(*base, "comments", i))
    for i, block in enumerate(_list(entry.get("structured_comments"))):
        _st_comment(w, block, _ptr(*base, "structured_comments", i))

    keywords = [k for k in _list(entry.get("keywords")) if isinstance(k, str)]
    if keywords:
        w.feature("KEYWORD", "", _ptr(*base, "keywords"))
        for i, keyword in enumerate(keywords):
            w.qualifier("keyword", keyword, _ptr(*base, "keywords", i))

    if entry.get("topology") == "circular" and not all_circular:
        w.feature("TOPOLOGY", "", _ptr(*base, "topology"))
        w.qualifier("circular", None, _ptr(*base, "topology"))

    _dblink(w, links.get(entry.get("alias"), []) + (links.get(entry.get("accession"), []) if entry.get("accession") else []))

    sources = [s for s in _list(entry.get("source_features")) if isinstance(s, dict)]
    main = _main_source(sources)
    common = _dict(sequences.get("common_source"))
    for i, feature in enumerate(sources):
        _source(w, feature, common if feature is main else {}, _ptr(*base, "source_features", i),
                _ptr("sequences", "common_source"))

    for i, feature in features:
        path = _ptr("features", i)
        w.feature(feature.get("type", ""), feature.get("location", ""), path)
        qualifiers = _dict(feature.get("qualifiers"))
        if "locus_tag" not in qualifiers and feature.get("locus_tag_id"):
            prefix = _locus_tag_prefix(record)
            if prefix:
                w.qualifier("locus_tag", f"{prefix}_{feature['locus_tag_id']}", _ptr("features", i, "locus_tag_id"))
        _qualifiers(w, qualifiers, _ptr("features", i, "qualifiers"))
    w.close()


def _main_source(sources):
    for feature in sources:
        q = _dict(_dict(feature.get("source")).get("qualifiers"))
        if "focus" in q or "transgenic" in q:
            return feature
    return sources[0] if sources else None


def _source(w, feature, common, path, common_path):
    own = _dict(feature.get("source"))
    w.feature("source", feature.get("location", ""), path)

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
            _qualifier_values(w, name, values, f"{common_path}/qualifiers{_ptr(name)}")
    _qualifiers(w, own_q, f"{path}/source/qualifiers")

    definition = _list(feature.get("definition"))
    if definition:
        w.qualifier("ff_definition", definition[0], f"{path}/definition/0")


def _qualifiers(w, qualifiers, path):
    for name, values in qualifiers.items():
        _qualifier_values(w, name, values, path + _ptr(name))


def _qualifier_values(w, name, values, path):
    for i, q in enumerate(_list(values)):
        w.qualifier(name, _dict(q).get("value"), f"{path}/{i}")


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
        name = person.get("abbreviation")
        if name and name not in seen:
            seen.add(name)
            w.qualifier("ab_name", name, f"{path}/{i}/abbreviation")
    for i, person in people:
        for j, org in enumerate(_list(person.get("organizations"))):
            if _dict(org).get("type") == "consortium" and org.get("name") and org["name"] not in seen:
                seen.add(org["name"])
                w.qualifier("consrtm", org["name"], f"{path}/{i}/organizations/{j}/name")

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
        w.qualifier("status", _STATUS.get(pub["status"], pub["status"]), f"{path}/status")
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
        w.qualifier("line", line, path)


def _st_comment(w, block, path):
    if not isinstance(block, dict):
        return
    w.feature("ST_COMMENT", "", path)
    w.qualifier("tagset_id", block.get("tagset_id", ""), f"{path}/tagset_id")
    fields = _dict(block.get("fields"))
    order = [k for k in _list(block.get("field_order")) if k in fields]
    for name in order + sorted(k for k in fields if k not in order):
        w.qualifier(name, fields[name], f"{path}/fields{_ptr(name)}")


def _entry_links(record):
    """entry を source にする relation を、その entry の alias / accession ごとに。"""
    links = {}
    for i, relation in enumerate(_list(record.get("relations"))):
        source = _dict(_dict(relation).get("source"))
        if source.get("type") == "entry":
            for key in ("alias", "accession"):
                if source.get(key):
                    links.setdefault(source[key], []).append((i, relation))
                    break
    return links


def _dblink(w, relations):
    rows = []
    for i, relation in relations:
        target = _dict(relation.get("target"))
        name = _LINKS.get(target.get("db"))
        if name and target.get("id"):
            rows.append((name, target["id"], _ptr("relations", i)))
    if not rows:
        return
    w.feature("DBLINK", "", rows[0][2])
    for name in dict.fromkeys(_LINKS.values()):
        for row_name, value, path in rows:
            if row_name == name:
                w.qualifier(name, value, f"{path}/target/id")
