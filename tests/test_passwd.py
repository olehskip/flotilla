"""flotilla passwd (D21)."""

import base64

from flotilla.safety.auth import check_basic


def test_passwd_without_terminal_refused(flotilla):
    """D21: flotilla passwd with stdin not a terminal is refused, exit 2, passwd unchanged."""
    flotilla.state.mkdir(mode=0o700)
    p = flotilla.state / "passwd"
    p.write_text("old line\n")
    r = flotilla.cli("passwd")
    assert (r.returncode, r.stderr.strip()) == (2, "refused: flotilla passwd needs a terminal")
    assert p.read_text() == "old line\n"


def test_passwd_equal_entries_set_password(flotilla):
    """D21: two equal entries in a pty print 'password set', exit 0, and the stored hash checks."""
    rc, out = flotilla.cli_pty(["passwd"], ["s3cret", "s3cret"])
    lines = [l for l in out.splitlines() if l.strip()]
    assert (rc, lines[-1].strip() if lines else "") == (0, "password set"), out
    stored = (flotilla.state / "passwd").read_text().strip()
    assert check_basic("Basic " + base64.b64encode(b"flotilla:s3cret").decode(), stored) is True


def test_passwd_different_entries(flotilla):
    """D21: two different entries print 'passwords differ' and exit 1."""
    rc, out = flotilla.cli_pty(["passwd"], ["one", "two"])
    lines = [l for l in out.splitlines() if l.strip()]
    assert (rc, lines[-1].strip() if lines else "") == (1, "passwords differ"), out


def test_passwd_empty_entry(flotilla):
    """D21: an empty entry prints 'empty password' and exits 1."""
    rc, out = flotilla.cli_pty(["passwd"], ["", ""])
    lines = [l for l in out.splitlines() if l.strip()]
    assert (rc, lines[-1].strip() if lines else "") == (1, "empty password"), out
