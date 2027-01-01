"""Roles, effort levels and CLI argv helpers for flotilla sessions."""

from itertools import pairwise

ROLES = ("worker", "verifier", "manager")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The argv options that give a session's model and effort.
SETTING_OPTIONS = {"--model": "model", "--effort": "effort"}


def session_role(name: str, role: str | None) -> str:
    """Return the role of a new session: manager for the session named manager, else the given role or worker."""
    return "manager" if name == "manager" else role or "worker"


def argv_settings(argv: list[str]) -> dict:
    """Return {"model", "effort"} given in an agent's argv by --model and --effort; None for each not given."""
    found = {"model": None, "effort": None}
    for option, value in pairwise(argv):
        if option in SETTING_OPTIONS and not value.startswith("-"):
            found[SETTING_OPTIONS[option]] = value
    return found
