"""The diff reader (issue #43, review round 1 R7): renames, odd paths, quoted headers, binaries."""

from __future__ import annotations

from tests.evals.diffinfo import parse_diff


def test_a_rename_takes_the_new_path_and_its_lines() -> None:
    diff = (
        "diff --git a/old/name.py b/new/name.py\nsimilarity index 90%\n"
        "rename from old/name.py\nrename to new/name.py\nindex 111..222 100644\n"
        "--- a/old/name.py\n+++ b/new/name.py\n@@ -1,2 +1,2 @@\n x\n-y\n+z\n"
    )
    files = parse_diff(diff)
    assert [f.path for f in files] == ["new/name.py"]
    assert files[0].right == {2} and files[0].left == {2}


def test_a_pure_rename_has_no_lines() -> None:
    diff = (
        "diff --git a/a.py b/b b/c.py\nsimilarity index 100%\n"
        "rename from a.py\nrename to b b/c.py\n"
    )
    assert [f.path for f in parse_diff(diff)] == ["b b/c.py"]


def test_a_path_containing_space_b_slash() -> None:
    diff = (
        "diff --git a/dir b/x.py b/dir b/x.py\nnew file mode 100644\nindex 000..111\n"
        "--- /dev/null\n+++ b/dir b/x.py\t\n@@ -0,0 +1,1 @@\n+hi\n"
    )
    files = parse_diff(diff)
    assert [f.path for f in files] == ["dir b/x.py"]
    assert files[0].status == "added" and files[0].right == {1}


def test_a_quoted_path_is_unquoted() -> None:
    diff = (
        'diff --git "a/sp\\303\\251cial \\"q\\".py" "b/sp\\303\\251cial \\"q\\".py"\n'
        'index 111..222 100644\n--- "a/sp\\303\\251cial \\"q\\".py"\n'
        '+++ "b/sp\\303\\251cial \\"q\\".py"\n@@ -1 +1 @@\n-a\n+b\n'
    )
    files = parse_diff(diff)
    assert [f.path for f in files] == ['spécial "q".py']
    assert files[0].right == {1}


def test_a_binary_file_has_no_line_sets() -> None:
    diff = (
        "diff --git a/img.png b/img.png\nindex 111..222 100644\n"
        "Binary files a/img.png and b/img.png differ\n"
        "diff --git a/t.py b/t.py\nindex 1..2 100644\n--- a/t.py\n+++ b/t.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    files = {f.path: f for f in parse_diff(diff)}
    assert files["img.png"].right == set() and files["img.png"].left == set()
    assert files["t.py"].right == {1}


def test_a_plus_plus_plus_line_inside_a_hunk_is_content() -> None:
    diff = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1 +1,2 @@\n x\n+++ b/evil\n"
    files = parse_diff(diff)
    assert [f.path for f in files] == ["f"] and files[0].right == {2}


def test_context_lines_are_shown_on_both_sides_but_not_changed() -> None:
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n x\n-y\n+z\n w\n"
    info = parse_diff(diff)[0]
    assert info.right_shown == {1, 2, 3} and info.right == {2}
    assert info.left_shown == {1, 2, 3} and info.left == {2}
