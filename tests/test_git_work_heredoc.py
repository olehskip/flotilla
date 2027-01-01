"""Here-document bodies are data, not commands, for the Git tab's command parser; a `<<` that starts none, or one that
never ends, keeps its lines (review of the heredoc fix)."""

import pytest

from flotilla.lifecycle.git_work import commands


def pushes(source):
    """The git push commands the parser reads in the shell source."""
    return [words for words in commands(source) if words[:2] == ["git", "push"]]


@pytest.mark.parametrize(
    "source, expected",
    [
        ("cat > a.sh <<'EOF'\ngit push origin x\nEOF\ngit push origin main", [["git", "push", "origin", "main"]]),
        ('cat <<"EOF" > a.sh\ngit push origin x\nEOF\ngit push origin main', [["git", "push", "origin", "main"]]),
        ("cat <<-END > n\n\tgit push origin x\n\tEND\ngit push origin main", [["git", "push", "origin", "main"]]),
        ("grep '<<EOF' src/\ngit push origin main", [["git", "push", "origin", "main"]]),
        ("echo $((1<<3))\ngit push origin main", [["git", "push", "origin", "main"]]),
        ("cat <<EOF\ngit push origin x\nno end line\ngit push origin main",
         [["git", "push", "origin", "x"], ["git", "push", "origin", "main"]]),
        ("bash -lc 'git push origin main\ncat <<EOF\nx\nEOF'", [["git", "push", "origin", "main"]]),
        ("tr a b <<< 'git push origin x'\ngit push origin main", [["git", "push", "origin", "main"]]),
    ],
)
def test_heredoc_bodies_are_skipped_and_other_lines_kept(source, expected):
    assert pushes(source) == expected
