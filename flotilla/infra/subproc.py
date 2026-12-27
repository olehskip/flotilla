"""Run finite commands with caller-specific interruption and reaping policies."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from subprocess import DEVNULL, PIPE


def first_line(text: str, fallback: str) -> str:
    """Return the first nonempty diagnostic or the fallback."""
    return next((line.strip() for line in text.splitlines() if line.strip()), fallback)


async def spawn(argv, stdin=DEVNULL, stdout=PIPE, stderr=PIPE, **options):
    """Start a child separately so callers can distinguish launch and pipe errors."""
    return await asyncio.create_subprocess_exec(
        *argv, stdin=stdin, stdout=stdout, stderr=stderr, **options
    )


async def communicate(process, timeout, *, cleanup=None, reap_on_cancel=True):
    """Return both streams or None on timeout, propagating cleanup failures."""
    interrupts = (
        (TimeoutError, asyncio.CancelledError) if reap_on_cancel else TimeoutError
    )
    try:
        return await asyncio.wait_for(process.communicate(), timeout)
    except interrupts as error:
        if cleanup is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        else:
            await cleanup(process)
        if isinstance(error, asyncio.CancelledError):
            raise
        return None


@asynccontextmanager
async def probe(argv, **options):
    """Close inherited probe pipes and bound the wait after any interruption."""
    process = await spawn(argv, **options)
    try:
        yield process
    except BaseException:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        # wait() also waits for the pipes to close, which a child of the process may keep open; closing the
        # transport drops them (asyncio has no public call for this).
        transport = getattr(process, "_transport", None)
        if transport is not None:
            transport.close()
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), 2)
        except TimeoutError:
            logging.getLogger(__name__).warning(
                "pid %s did not end within 2 s of SIGKILL", process.pid
            )
        raise


async def _kill(process):
    """Preserve host commands' strict handling of a missing child on timeout."""
    process.kill()
    await process.wait()


async def capture_command(
    *args, timeout=None, terminate=None, track_proc=None, **options
):
    """Return failed status on launch error or timeout. A terminator also owns cancellation."""
    options.setdefault("stderr", DEVNULL)
    try:
        process = await spawn(args, **options)
    except OSError:
        return -1, b"", b""
    if track_proc is not None:
        track_proc(process)
    try:
        result = await communicate(
            process,
            timeout,
            cleanup=terminate or _kill,
            reap_on_cancel=terminate is not None,
        )
    finally:
        if track_proc is not None:
            track_proc(None)
    return (-1, b"", b"") if result is None else (process.returncode, *result)
