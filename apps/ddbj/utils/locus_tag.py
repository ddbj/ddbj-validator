"""locus_tag を prefix と ID に分ける（2026-12-03）。

locus_tag は `PREFIX_ID`（最初の `_` が区切り）。`_` が無い tag は prefix の切れ目が分からないので、
prefix を **None（不明）** として返す。以前は tag 全体を prefix とみなしていたため、
BioSample の locus_tag_prefix との同期（ANN1130）が `TAOKI000000100` を「prefix の不一致」と判定し、
ID を捨てて `TAOKI` に書き換えていた（NSUB004280）。prefix を取り出す処理はすべてここを通す。
"""


def split_locus_tag(tag):
    """(prefix, id) を返す。`_` が無ければ (None, tag)。"""
    s = str(tag).strip()
    if "_" not in s:
        return None, s
    prefix, ident = s.split("_", 1)
    return prefix, ident


def locus_tag_prefix(tag):
    """prefix だけを返す。`_` が無ければ None。"""
    return split_locus_tag(tag)[0]


def add_locus_tag_separator(tag, prefix):
    """`_` の無い tag が prefix で始まり、残りが英数字なら `PREFIX_ID` を返す。それ以外は None。

    例: ('TAOKI000000100', 'TAOKI') → 'TAOKI_000000100'。ID は変えない。
    prefix で始まらない tag は切れ目が分からないので直さない。
    """
    s = str(tag).strip()
    if not prefix or "_" in s or not s.startswith(prefix):
        return None
    ident = s[len(prefix):]
    if not ident or not ident.isalnum():
        return None
    return f"{prefix}_{ident}"
