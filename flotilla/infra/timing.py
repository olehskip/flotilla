"""The waits and intervals of flotilla, each read once from its FLOTILLA_*_SECONDS variable, so tests can run fast."""

import math
import os


def format_duration(seconds: float) -> str:
    """Format seconds with unit rollover: 42 s, 2 min 05 s, 1 h 30 min, 1 d 6 h."""
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or seconds <= 0
    ):
        return "0 s"
    whole = int(seconds)
    if whole < 60:
        return f"{whole} s"
    minutes, sec = divmod(whole, 60)
    if whole < 3600:
        return f"{minutes} min" if sec == 0 else f"{minutes} min {sec:02d} s"
    hours, minute = divmod(minutes, 60)
    if whole < 86400:
        return f"{hours} h" if minute == 0 else f"{hours} h {minute:02d} min"
    days, hour = divmod(hours, 24)
    return f"{days} d {hour} h"


def seconds(name: str, default: float) -> float:
    """Return the environment variable name as a number of seconds, or default when it is unset.

    Raises:
        ValueError: If the variable is set to anything but a positive number.
    """
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError:
        number = 0
    if not number > 0:
        raise ValueError(f"{name} must be a positive number of seconds, not {value!r}")
    return number
