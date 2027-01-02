"""write_autofix_to_file: 提案が多くても遅くならず、当てる順番は提案の並びのまま。"""
import time

from apps.ddbj.autofix.writer import write_autofix_to_file


def _run(tmp_path, lines, updates):
    out = tmp_path / "out.ann"
    changed = write_autofix_to_file(lines, updates, out)
    return changed, out.read_text(encoding="utf-8").splitlines()


def _qual(entry, qualifier, old, new):
    return {"action": "update_qualifier", "entry": entry, "qualifier": qualifier, "old_value": old, "new_value": new}


def _loc(entry, ftype, old, new):
    return {"action": "update_location", "entry": entry, "feature_type": ftype, "old_value": old, "new_value": new}


def test_updates_are_applied_in_the_given_order(tmp_path):
    lines = ["e1\tCDS\t1..9\tnote\ta"]
    # a → b の後ろにある b → c は当たる。前にある b → x は当たらない
    updates = [_qual("e1", "note", "b", "x"), _qual("e1", "note", "a", "b"), _qual("e1", "note", "b", "c")]
    assert _run(tmp_path, lines, updates) == (True, ["e1\tCDS\t1..9\tnote\tc"])


def test_entry_of_the_update(tmp_path):
    lines = ["COMMON\tsource\t1..E\tnote\ta", "e1\tsource\t1..9\tnote\ta", "e2\tsource\t1..9\tnote\ta", "\t\t\tnote\tz"]
    # COMMON の行には、どの entry の提案も当たる
    assert _run(tmp_path, lines, [_qual("e2", "note", "a", "b")])[1] == [
        "COMMON\tsource\t1..E\tnote\tb", "e1\tsource\t1..9\tnote\ta", "e2\tsource\t1..9\tnote\tb", "\t\t\tnote\tz"]
    assert [line[-1] for line in _run(tmp_path, lines, [_qual("ALL_ENTRIES", "note", "a", "b")])[1]] == list("bbbz")
    assert _run(tmp_path, lines, [_qual("e3", "note", "z", "b")]) == (False, lines)


def test_location_and_feature_line(tmp_path):
    lines = ["e1\tCDS\tjoin(1..3, 5..9)\tcodon_start\t1", "\tCDS\t11..19\tcodon_start\t1", "\t\t\tproduct\tp"]
    updates = [
        _loc("e1", "CDS", "join(1..3,5..9)", "join(1..3,4..9)"),
        {"action": "update_qualifier_in_feature", "entry": "e1", "feature_line": 2,
         "qualifier": "codon_start", "old_value": "1", "new_value": "2"},
        {"action": "add_qualifier", "entry": "e1", "feature_line": 2, "qualifier": "note", "new_value": "n"},
        {"action": "add_qualifier", "entry": "e1", "feature_line": 2, "qualifier": "note", "new_value": "n"},
    ]
    assert _run(tmp_path, lines, updates)[1] == [
        "e1\tCDS\tjoin(1..3,4..9)\tcodon_start\t1", "\tCDS\t11..19\tcodon_start\t2", "\t\t\tnote\tn", "\t\t\tproduct\tp"]


def test_many_updates_are_fast(tmp_path):
    # 行ごとに全提案を見ると 4 億回の照合になり、1 分ほどかかる
    n = 20000
    lines = [f"e{i}\tCDS\t1..9\tlocus_tag\tA{i}" for i in range(n)]
    updates = [_qual(f"e{i}", "locus_tag", f"A{i}", f"A_{i}") for i in range(n)]
    start = time.process_time()
    _, out = _run(tmp_path, lines, updates)
    assert time.process_time() - start < 10
    assert out == [f"e{i}\tCDS\t1..9\tlocus_tag\tA_{i}" for i in range(n)]
