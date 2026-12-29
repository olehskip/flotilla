"""The registered drivers, by name: the agent systems flotilla can run a session with."""

from flotilla.drivers.antigravity import AcpDelegateClient, AntigravityDriver
from flotilla.drivers.base import Driver
from flotilla.drivers.claude import ClaudeDelegateClient, ClaudeDriver
from flotilla.drivers.codex import CodexDelegateClient, CodexDriver
from flotilla.drivers.opencode import OpenCodeDriver

DEFAULT_DRIVER = "claude"
DRIVERS: dict[str, type[Driver]] = {
    cls.name: cls
    for cls in (ClaudeDriver, AntigravityDriver, CodexDriver, OpenCodeDriver)
}
DELEGATE_DRIVERS = tuple(
    name for name, cls in DRIVERS.items() if cls.DELEGATE_SUPPORTED
)
RATE_LIMIT_PREFIXES = {
    cls.RATE_LIMIT_PREFIX: name
    for name, cls in DRIVERS.items()
    if cls.RATE_LIMIT_PREFIX
}
type DelegateClient = (
    AcpDelegateClient | ClaudeDelegateClient | CodexDelegateClient | OpenCodeDriver
)
