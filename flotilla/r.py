"""The project registry R: settings, the flotilla server (event log, poller), the Telegram bot and their lifecycle."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from flotilla.infra.deploy import code_revision
from flotilla.infra.host import git_revision
from flotilla.safety.auth import AuthConfig
from flotilla.safety.telegram import Telegram
from flotilla.server import REPO, SOCKET_LIMIT, Config, Server


class ProjectRegistry:
    """Wires flotilla's services for the HTTP app and owns their start and stop."""

    def __init__(self):
        """Start empty; init_sync sets the settings and lifespan starts the services."""
        self.settings: Config | None = None
        self.auth: AuthConfig | None = None
        self.flotilla: Server | None = None
        self.poll_task: asyncio.Task | None = None
        self.sample_task: asyncio.Task | None = None
        self.remote_task: asyncio.Task | None = None
        self.watch_task: asyncio.Task | None = None
        self.retro_task: asyncio.Task | None = None
        self.telegram: Telegram | None = None
        self.telegram_task: asyncio.Task | None = None

    def init_sync(self, settings: Config, *, auth: AuthConfig | None = None) -> None:
        """Take the settings and optional auth config."""
        self.settings = settings
        self.auth = auth

    @property
    def log(self):
        """Return the event log of the running server."""
        return self.flotilla.log

    @asynccontextmanager
    async def lifespan(self, app: object) -> AsyncIterator[None]:
        """Open the log, answer the CLI on the unix socket, poll and sample the host's processes, and run the Telegram bot if enabled, until the app stops."""
        self.flotilla = Server(self.settings)
        revision = await git_revision(REPO)
        code_commit = await code_revision(REPO, revision)
        self.flotilla.log.append(
            {"type": "serve_revision", "commit": revision, "code_commit": code_commit}
        )
        self.telegram = Telegram(self.flotilla)
        self.flotilla.retro.telegram = self.telegram
        socket_path = self.settings.state / "flotilla.sock"
        # Listen under another name first: a client that finds flotilla.sock is never refused between bind and listen.
        listening = socket_path.with_name("flotilla.sock.new")
        unix = await asyncio.start_unix_server(
            self.flotilla.handle_client, path=listening, limit=SOCKET_LIMIT
        )
        try:
            listening.chmod(0o600)
            listening.replace(socket_path)
            from flotilla.lifecycle.snapshots import recover_pending_switches

            await recover_pending_switches(self.flotilla)
            self.poll_task = asyncio.create_task(self.flotilla.run_polls())
            self.sample_task = asyncio.create_task(self.flotilla.processes.run())
            self.remote_task = asyncio.create_task(self.flotilla.remote.run())
            self.watch_task = asyncio.create_task(self.flotilla.watchers.run())
            self.retro_task = asyncio.create_task(self.flotilla.retro.schedule())
            if self.telegram.enabled:
                self.telegram_task = asyncio.create_task(self.telegram.run())
            app_auth = getattr(getattr(app, "state", None), "auth", None)
            effective_auth = app_auth if app_auth is not None else self.auth
            self.flotilla.start_startup_doctor(
                auth_mode=effective_auth.mode if effective_auth is not None else None
            )
            yield
        finally:
            if self.retro_task is not None:
                self.retro_task.cancel()
                await asyncio.wait([self.retro_task])
            if self.watch_task is not None:
                self.watch_task.cancel()
                await asyncio.wait([self.watch_task])
            if self.telegram_task is not None:
                self.telegram_task.cancel()
                await asyncio.wait([self.telegram_task])
            if self.poll_task is not None:
                self.poll_task.cancel()
                await asyncio.wait([self.poll_task])
            await self.flotilla.stop_transcript_reads()
            if self.sample_task is not None:
                self.sample_task.cancel()
                await asyncio.wait([self.sample_task])
            if self.remote_task is not None:
                self.remote_task.cancel()
                await asyncio.wait([self.remote_task])
            if self.flotilla is not None and self.flotilla.reaper_tasks:
                reapers = list(self.flotilla.reaper_tasks)
                for task in reapers:
                    task.cancel()
                await asyncio.gather(*reapers, return_exceptions=True)
            unix.close()
            socket_path.unlink(missing_ok=True)
