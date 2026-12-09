"""MAGE-TAB の空白 cleanup の報告で、直した箇所が分かること（2026-12-08、MTBKS21）。

以前は前後の値を 80 文字で切って並べていたので、変わったのが 80 文字より後ろだと
`'A...' -> 'A...'` と同じに見えた。message は箇所の数、details の location に全箇所の抜粋を出す。
"""
from common.magetab.charnorm import whitespace_location, whitespace_warning_message


LONG = ("10 mg/ml extraction medium (CHCl3:MeOH:H2O 2:6:2 v/v/v); Extraction time: 3 min,"
        "  Centrifugation 10 min.")


def test_message_counts_places_instead_of_truncated_values():
    msg = whitespace_warning_message("Protocol Description #2 (Protocol Name: Extraction)", LONG, None)
    assert msg.endswith("(Protocol Description #2 (Protocol Name: Extraction): 1 place)")
    assert "->" not in msg


def test_location_shows_the_change_after_80_characters():
    assert whitespace_location({"original": LONG}) == '"...raction time: 3 min,[··]Centrifugation 10 mi..."'


def test_location_lists_every_place_without_limit():
    text = "x" + "".join(f"  w{i}" for i in range(15)) + " "
    loc = whitespace_location({"original": text})
    assert loc.count("[··]") == 15 and loc.endswith('w14[·]"')   # 末尾の空白も 1 箇所
    assert "more" not in loc
    assert whitespace_warning_message("f", text, None).endswith("(f: 16 places)")


def test_leading_newline_and_tab():
    assert whitespace_location({"original": " abc"}) == '"[·]abc"'
    assert whitespace_location({"original": "a  \n  b\tc"}) == '"a[··\\n··]b\\tc", "a  \\n  b[\\t]c"'


def test_space_like_characters_are_counted_with_the_run():
    # NBSP は空白に正規化されてから畳み込まれる。1 つの連なりとして 1 箇所
    assert whitespace_location({"original": "a  b"}) == '"a[··]b"'


def test_no_change_gives_empty_location():
    assert whitespace_location({"original": "a b"}) == ""
