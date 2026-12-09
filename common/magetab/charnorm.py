"""MAGE-TAB（GEA / MetaboBank）の非 ASCII 文字正規化（強制 autofix）。

`common/resources/definitions.json` の `char_normalization`（hyphen_like / space_like /
symbol / greek / quote / superscript / subscript / fraction）を 1 つの置換表にまとめ、
テキストを ASCII 化する。表に無い non-ASCII は「残存」として報告し、呼び出し側
（MB_IR0024 / MB_SR0030、GEA_G0017 / GEA_SR0016）が error にする。

2026-09-26 に apps/metabobank/charnorm.py から移動。置換表は DB に依らないので
common/resources へ置き、GEA と MetaboBank で同じ表を使う（二重管理の防止）。

正規化対象外: タブ `\t`・改行（列区切り・レコード構造のため）。

2026-10-03 から `apply_to_submission` は空白の auto cleanup（common/cleanup.clean_value。前後の空白除去・
連続空白の畳み込み）も行う。改行は残す（IDF の Protocol Description など、改行に意味がある欄のため。
SDRF セルの改行は従来どおり制御文字として error）。囲みクオートは csv が処理するので触らない。
"""
import functools
import re

from common.cleanup import clean_value
from common.definitions import load_common_definitions as load_definitions


@functools.lru_cache(maxsize=1)
def _table():
    """全カテゴリを結合したフラットな {文字: ASCII 置換文字列} を返す。"""
    cn = (load_definitions() or {}).get("char_normalization", {})
    flat = {}
    for cat in ("hyphen_like", "space_like", "symbol", "greek",
                "quote", "superscript", "subscript", "fraction"):
        flat.update(cn.get(cat, {}))
    return flat


def normalize(text):
    """text を正規化する。

    戻り値 (new_text, mapped, residual):
      new_text : 正規化後の文字列（残存 non-ASCII はそのまま残す）
      mapped   : ASCII 化した元 non-ASCII 文字の set（autofix 報告用）
      residual : 表に無く ASCII 化できなかった non-ASCII 文字の set（error 用）
    """
    if not text:
        return text, set(), set()
    table = _table()
    out = []
    mapped = set()
    residual = set()
    for ch in text:
        if ord(ch) < 128:
            out.append(ch)
        elif ch in table:
            out.append(table[ch])
            mapped.add(ch)
        else:
            out.append(ch)  # error 報告のため残す
            residual.add(ch)
    return "".join(out), mapped, residual


# --- 報告メッセージ（MB_IR0024 / MB_SR0030 / GEA_G0017 / GEA_SR0016 で共通利用） ---
_WARN_MSG = ("Non-ASCII characters were normalized to ASCII "
             "(hyphen-like -> '-', space-like -> ' '; symbols and Greek letters spelled out, "
             "e.g. degree Celsius -> 'degree C', Greek mu -> 'micro', multiplication sign -> 'x').")


def _disp(c):
    """表示用: 印字可能ならそのまま、不可なら U+XXXX。"""
    return c if c.isprintable() else f"U+{ord(c):04X}"


def fix_warning_message(where, mapped):
    """autofix 適用（warning）用メッセージ。where=フィールド名/セル位置。"""
    chars = ", ".join(f"'{_disp(c)}'" for c in sorted(mapped))
    return f"{_WARN_MSG} ({where}: {chars})"


def whitespace_warning_message(where, original, fixed):
    """空白の auto cleanup（前後の空白・連続空白）を適用した報告（warning）用メッセージ。

    値は出さず箇所の数だけにする（2026-12-08）。以前は前後を 80 文字で切って並べていたので、
    変わったのが 80 文字より後ろだと `'A...' -> 'A...'` と同じに見えた（MTBKS21 の Protocol Description）。
    箇所の抜粋は whitespace_location が details に全部出す。
    """
    n = len(_whitespace_spans(original))
    return (f"Leading/trailing or consecutive whitespace was removed. "
            f"({where}: {n} place{'s' if n != 1 else ''})")


_WS_RUN_RE = re.compile(r"\s+")


def _whitespace_spans(original):
    """cleanup で消えた・置き換わった空白の範囲 [(start, end), ...] を返す（normalize 後の文字列上の位置）。

    空白の連なり 1 つを 1 箇所とする（`a   b` → `a b` は 1 箇所）。clean_value(keep_newlines=True) と同じ規則で
    連なりごとに直した後の形を決め、変わるものだけを拾う: 前後の空白は消える、改行を含む連なりは改行だけ
    （`\\r\\n` / `\\r` は `\\n`）、改行を含まない連なりは半角空白 1 つ。
    """
    base = normalize(original)[0] if original else original
    if not base:
        return []
    spans = []
    for m in _WS_RUN_RE.finditer(base):
        run = m.group()
        if m.start() == 0 or m.end() == len(base):
            spans.append(m.span())
            continue
        nl = run.replace("\r\n", "\n").replace("\r", "\n").count("\n")
        if run != ("\n" * nl if nl else " "):
            spans.append(m.span())
    return spans


def _ws_disp(c):
    """消した空白の表示: 半角空白は `·`、タブ・改行は `\\t` `\\n`、そのほかは U+XXXX。"""
    return {" ": "·", "\t": "\\t", "\n": "\\n", "\r": "\\r"}.get(c, f"U+{ord(c):04X}")


def _esc(s):
    """抜粋の前後の文字列で、改行・タブを見える形にする。"""
    return s.replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")


def whitespace_location(fx, ctx=20):
    """空白の cleanup の全箇所の抜粋（details の位置表示用）。件数の上限は付けない。

    消した空白の連なりを `[ ]` で囲み、空白は `·` で見せる: `"...3 min,[··]Centrifugation..."`。
    """
    original = fx.get("original", "")
    spans = _whitespace_spans(original)
    if not spans:
        return ""
    base = normalize(original)[0]
    out = []
    for i1, i2 in spans:
        pre = _esc(base[max(0, i1 - ctx):i1])
        post = _esc(base[i2:i2 + ctx])
        ws = "".join(_ws_disp(c) for c in base[i1:i2])
        out.append('"' + ("..." if i1 > ctx else "") + f"{pre}[{ws}]{post}"
                   + ("..." if i2 + ctx < len(base) else "") + '"')
    return ", ".join(out)


def _clean(text):
    """文字の正規化（normalize）＋空白の cleanup。戻り値 (new, mapped, residual, whitespace_changed)。"""
    new, mapped, residual = normalize(text)
    if not new:
        return new, mapped, residual, False
    cleaned = clean_value(new, keep_newlines=True, unquote=False)
    return cleaned, mapped, residual, cleaned != new


def snippets(text, chars, ctx=20, limit=10):
    """text 中の chars（set）の出現箇所ごとに前後 ctx 文字の抜粋を返す（details の位置表示用）。

    対象文字は `[ ]` で囲み、改行は `\\n`、印字不可は U+XXXX で表示する。最大 limit 箇所で、
    超えた分は `+N more` を付ける。旧 ruby mb_validator の `#NG#` 置換に相当する手がかり。
    """
    if not text or not chars:
        return ""
    hits = [i for i, ch in enumerate(text) if ch in chars]
    out = []
    for i in hits[:limit]:
        pre = text[max(0, i - ctx):i]
        post = text[i + 1:i + 1 + ctx]
        s = "".join((pre, f"[{_disp(text[i])}]", post)).replace("\n", "\\n")
        out.append('"' + ("..." if i > ctx else "") + s + ("..." if i + 1 + ctx < len(text) else "") + '"')
    if len(hits) > limit:
        out.append(f"+{len(hits) - limit} more")
    return ", ".join(out)


def location_text(fx, chars):
    """char_fixes の 1 件から details 用の位置文字列を作る。

    IDF: `<フィールド名> #k (Protocol Name: X): "...[°]..."`（#k は値が複数のときのみ、
    Protocol Name は Protocol 系の欄で同じ列の名前が引けるときのみ）。
    SDRF: セル位置は message に出ているので抜粋だけ。項目名・列名自体（line=None）は名前の抜粋。
    """
    snip = snippets(fx.get("original", ""), chars)
    if not snip:
        return ""
    label = fx.get("label")
    return f"{label}: {snip}" if label else snip


def residual_error_message(where, residual):
    """autofix 後に残った非 ASCII / 制御文字（error）用メッセージ。IDF/SDRF 共通体裁。"""
    chars = ", ".join(f"'{_disp(c)}'" for c in sorted(residual))
    return f"Invalid characters: {chars} ({where})"


def _idf_label(idf, name, i, n):
    """IDF 値の位置ラベル。複数値なら `#k`、Protocol 系の欄なら同じ列の Protocol Name を添える。

    正規化前の Protocol Name を引く（Protocol Name 自体も正規化されうるが、位置の手がかりなので十分）。
    """
    label = f"{name} #{i + 1}" if n > 1 else name
    if name.startswith("Protocol ") and name != "Protocol Name":
        pnames = idf.fields.get("Protocol Name") or []
        if i < len(pnames) and pnames[i]:
            label += f" (Protocol Name: {pnames[i]})"
    return label


def apply_to_submission(sub):
    """IDF フィールド値・SDRF セルの非 ASCII を強制正規化し、空白を auto cleanup する（in-place）。

    正規化した文字と、ASCII 化できず残った文字を `sub.char_fixes` に積む。
    **IDF の項目名・SDRF の列名は書き換えない**（列の同定が変わるため）。非 ASCII があれば
    residual（error）として報告するだけにする（line=None で値のセルと区別する）。
    報告は各 app のルール（MB_IR0024 / MB_SR0030、GEA_G0017 / GEA_SR0016）が行う。
    **値を書き換えるので、報告するルールを必ず登録しておくこと**（黙って直すのを避けるため）。
    """
    fixes = []
    if getattr(sub, "idf", None):
        for name in sub.idf.field_order:   # 項目名そのものの非 ASCII（値ではない）は書き換えず error に
            res = {ch for ch in name if ord(ch) > 0x7F}
            if res:
                fixes.append({"target": "IDF", "where": name, "line": None,
                              "original": name, "fixed": name, "mapped": set(), "residual": res})
        for name in sub.idf.field_order:
            vals = sub.idf.fields.get(name)
            if not vals:
                continue
            for i, v in enumerate(vals):
                new, mapped, residual, ws = _clean(v)
                if mapped or residual or ws:
                    vals[i] = new
                    fixes.append({"target": "IDF", "where": name, "line": None,
                                  "original": v, "fixed": new,
                                  "mapped": mapped, "residual": residual, "whitespace": ws,
                                  "label": _idf_label(sub.idf, name, i, len(vals))})
    if getattr(sub, "sdrf", None):
        header = sub.sdrf.header
        # 列名は書き換えない（列の同定が変わるため）。非 ASCII があれば residual（error）として
        # 報告するだけにする。IDF の項目名も同じ扱い（下の _name_check）。
        for col in header:
            res = {ch for ch in col if ord(ch) > 0x7F}
            if res:
                fixes.append({"target": "SDRF", "where": col, "line": None,
                              "original": col, "fixed": col, "mapped": set(), "residual": res})
        for r, row in enumerate(sub.sdrf.rows):
            for c, cell in enumerate(row):
                new, mapped, residual, ws = _clean(cell)
                if mapped or residual or ws:
                    row[c] = new
                    col = header[c] if c < len(header) else f"col{c + 1}"
                    fixes.append({"target": "SDRF", "where": col, "line": r + 1,
                                  "original": cell, "fixed": new,
                                  "mapped": mapped, "residual": residual, "whitespace": ws})
    sub.char_fixes = fixes
    return fixes
