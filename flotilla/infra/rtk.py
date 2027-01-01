"""Optional RTK (Rust Token Killer) command output filter settings."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flotilla.server import Server


def effective_rtk(board: dict, session: dict) -> bool:
    """Return whether RTK command output filtering is enabled for this session."""
    override = session.get("rtk_filter")
    if override is not None:
        return bool(override)
    return bool(board["settings"].get("rtk_filter", False))


def set_override(server: Server, session: dict, rtk_filter: bool | None) -> dict:
    """Log session_rtk_settings for session and return {"rtk_filter": rtk_filter}."""
    server.log.append(
        {
            "type": "session_rtk_settings",
            "session": session["id"],
            "rtk_filter": rtk_filter,
        }
    )
    return {"rtk_filter": rtk_filter}
