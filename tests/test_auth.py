"""flotilla.safety.auth: hash_password and check_basic (D26)."""

import pytest
from _server_fixtures import basic_header

from flotilla.safety.auth import check_basic, hash_password


def test_check_basic_accepts_flotilla_and_right_password():
    """D26: 'Basic ' + b64('flotilla:pw') matches hash_password('pw')."""
    assert check_basic(basic_header(), hash_password("pw")) is True


@pytest.mark.parametrize(
    "header",
    [basic_header(password="px"), basic_header(user="other"), None, "Bearer x", "Basic !!!"],
    ids=["wrong-password", "wrong-user", "no-header", "bearer", "bad-base64"],
)
def test_check_basic_rejects(header):
    """D26: wrong password, wrong user, no header, another scheme and bad base64 are rejected."""
    assert check_basic(header, hash_password("pw")) is False


def test_hash_password_is_salted():
    """D26: two hash_password('pw') calls give different strings."""
    assert hash_password("pw") != hash_password("pw")
