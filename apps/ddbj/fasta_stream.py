"""FASTA を全文メモリに載せずに読む（issue #28 の続き。2027-01-02）。

以前は前処理が FASTA の全文を 1 つの str に読み、パース後も検証の終わりまで持っていた
（配列の bytes と合わせて FASTA の 2 倍。長い染色体では fixed/ の下書きでさらに 3 倍になった）。

- FastaFile は全文の代わりにファイルの場所を持ち、`iter_fasta_blocks(全文)` と同じブロックを
  少しずつ読んで返す。テキストモード（utf-8・errors='replace'・改行の変換）で読むので、
  ブロックの中身は全文を読んだときと同じ。
- 全文を見るルール（FASTA_FORMAT / ENTRY_CONSISTENCY）には skeleton を渡す。配列の行を 'x' 1 文字に
  縮めた全文で、行の数・改行文字・定義行・空行・'//' の行・空白で始まる行はそのまま残す。
  両ルールが見るのは定義行の位置と中身、空白だけの行、'//' の行、改行文字だけなので結果は同じ。
"""
import os
import re

# 1 回に読む文字数。大きくしても速くはならず、ブロックの継ぎ目の写しが増える
_CHUNK = 1 << 24
# 配列を bytes に詰めるときの 1 回分の文字数
_SEQ_CHUNK = 1 << 23
# パーサの SEQ_CLEANUP_PATTERN に当たりうる文字（ASCII のもの。'//' は '/' で代える）
_CLEANUP_ASCII = (' ', '\t', '\f', '\v', '-', '/')
# ASCII の空白のうち '\n' 以外（str.isspace が真になるもの）
_ASCII_SPACE_NOT_NL = (' ', '\t', '\r', '\v', '\f', '\x1c', '\x1d', '\x1e', '\x1f')


class FastaFile:
    """前処理が返す FASTA。全文の str の代わりに parse_ddbj_submission と fixed/ の書き出しに渡す。"""

    def __init__(self, path):
        self.path = str(path)
        # パース（parse_ddbj_submission）のときに作る。まだなら build_skeleton() で作る
        self.skeleton = None

    def __bool__(self):
        # 全文の str が "" かどうかと同じ（空のファイルだけが偽）
        return os.path.getsize(self.path) > 0

    def _open(self):
        return open(self.path, 'r', encoding='utf-8', errors='replace')

    def starts_with_gt(self):
        with self._open() as f:
            return f.read(1) == '>'

    def blocks(self):
        """iter_fasta_blocks(全文) と同じブロックを順に返す（空のファイルでは何も返さない）。"""
        with self._open() as f:
            buf = f.read(_CHUNK)
            if not buf:
                return
            pos = 1 if buf.startswith('>') else 0
            pieces = []
            while True:
                end = buf.find('\n>', pos)
                if end >= 0:
                    pieces.append(buf[pos:end])
                    pos = end + 2
                    # 断片と繋いだブロックを同時に持たないよう、渡す前に断片を手放す。
                    # out.pop() で渡すのは、このフレームにブロックへの参照を残さないため
                    out = [_join(pieces)]
                    pieces = []
                    yield out.pop()
                    continue
                nxt = f.read(_CHUNK)
                if not nxt:
                    pieces.append(buf[pos:])
                    out = [_join(pieces)]
                    pieces = []
                    del buf
                    yield out.pop()
                    return
                if buf.endswith('\n'):
                    # '\n' と次の読み込みの先頭の '>' で区切りになるかもしれないので '\n' を持ち越す
                    pieces.append(buf[pos:-1])
                    buf = '\n' + nxt
                else:
                    pieces.append(buf[pos:])
                    buf = nxt
                pos = 0

    def build_skeleton(self):
        if self.skeleton is None:
            sk = SkeletonBuilder(self.starts_with_gt())
            for block in self.blocks():
                sk.add(block)
            self.skeleton = sk.result()
        return self.skeleton


def _join(pieces):
    return pieces[0] if len(pieces) == 1 else ''.join(pieces)


def fasta_blocks(fasta):
    """str（全文）でも FastaFile でも、同じ並びのブロックを返す。"""
    if isinstance(fasta, FastaFile):
        return fasta.blocks()
    from apps.ddbj.parser import iter_fasta_blocks
    return iter_fasta_blocks(fasta)


# ---------------------------------------------------------------------------
# skeleton
# ---------------------------------------------------------------------------
class SkeletonBuilder:
    def __init__(self, starts_with_gt):
        self._lead = '>' if starts_with_gt else ''
        self._parts = []

    def add(self, block):
        self._parts.append(skeleton_of_block(block))

    def result(self):
        return self._lead + '\n>'.join(self._parts)


def _reducible(line):
    """'x' に縮めても両ルールの結果が変わらない行か（空でなく、空白・'/'・'>' で始まらない）。"""
    return bool(line) and not line[0].isspace() and line[0] not in '/>'


def skeleton_of_block(block):
    """ブロックの 1 行目（定義行）はそのまま、残りの縮められる行を 'x' にしたもの。"""
    idx = block.find('\n')
    if idx < 0:
        return block
    return block[:idx + 1] + _skeleton_rest(block, idx + 1)


def _skeleton_rest(b, s):
    n = len(b)
    # 末尾の空白と '//' の行はそのまま残す
    j = n
    while j > s and b[j - 1].isspace():
        j -= 1
    if j - s >= 2 and b[j - 2] == '/' and b[j - 1] == '/' and (j - 2 == s or b[j - 3] == '\n'):
        body_end = j - 2
    else:
        body_end = j
    if body_end <= s:
        return b[s:]
    if b.isascii() and b[s] not in '/>\n' and not _has_any(b, _ASCII_SPACE_NOT_NL, s, body_end) \
            and b.find('\n/', s, body_end) < 0 and b.find('\n\n', s, body_end) < 0:
        # 速い道: 本体の行はどれも空でなく、空白・'/'・'>' で始まらない（'\n>' はブロックの区切りなので中に無い）
        nl = b.count('\n', s, body_end)
        body = 'x\n' * nl if b[body_end - 1] == '\n' else 'x\n' * nl + 'x'
        return body + b[body_end:]
    # 遅い道: 行に分けて（splitlines と同じ改行文字で）縮められる行だけ縮める
    pieces = _LINE_SPLIT.split(b[s:])
    out = []
    for k, p in enumerate(pieces):
        # 偶数番目が行、奇数番目が改行文字
        out.append('x' if k % 2 == 0 and _reducible(p) else p)
    return ''.join(out)


def _has_any(b, chars, s, e):
    return any(b.find(c, s, e) >= 0 for c in chars)


_LINE_SPLIT = re.compile('(\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029])')


# ---------------------------------------------------------------------------
# 配列
# ---------------------------------------------------------------------------
def seq_bytes_fast(block, idx):
    """ブロック（1 行目の改行が idx）の配列を、パーサの既定の処理と同じ bytes の断片のリストで返す。

    パーサの処理: 小文字化 → 末尾の '//' を外す → 改行を消す → 後始末の文字があれば消して SEQ0085。
    後始末の文字が無い ASCII の配列だけを扱い、それ以外は None（呼ぶ側が今までの処理をする）。
    全長の写し（小文字化・改行の削除・bytes 化でそれぞれ 1 本）を作らず、断片ごとに変換する。
    """
    if not block.isascii():
        return None
    s = idx + 1
    n = len(block)
    j = n
    while j > s and block[j - 1].isspace():
        j -= 1
    end = j - 2 if block.endswith('//', s, j) else n
    if _has_any(block, _CLEANUP_ASCII, s, end):
        return None
    parts = []
    for a in range(s, end, _SEQ_CHUNK):
        piece = block[a:min(a + _SEQ_CHUNK, end)]
        parts.append(piece.lower().replace('\n', '').replace('\r', '').encode('ascii'))
    return parts


def fixed_seq_write_fast(block, idx, write):
    """fast_copy_and_fix_fasta の配列の書き出しを、全長の写しを作らずに行う。扱えなければ False。

    元の処理: raw = block[idx+1:].lower(); clean = strip_terminator(raw)（後始末の文字があれば消す）;
    clean があれば clean.rstrip('\\r\\n') + '\\n' を書く。後始末の文字が無い ASCII の配列だけを扱う。
    """
    if not block.isascii():
        return False
    s = idx + 1
    n = len(block)
    j = n
    while j > s and block[j - 1].isspace():
        j -= 1
    end = j - 2 if block.endswith('//', s, j) else n
    if _has_any(block, _CLEANUP_ASCII, s, end):
        return False
    if end <= s:
        return True
    k = end
    while k > s and block[k - 1] in '\r\n':
        k -= 1
    for a in range(s, k, _SEQ_CHUNK):
        write(block[a:min(a + _SEQ_CHUNK, k)].lower())
    write('\n')
    return True
