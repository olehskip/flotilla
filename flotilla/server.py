"""The flotilla serve process: polls the host, owns the log, answers the socket."""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from itertools import batched
from pathlib import Path
from typing import Literal
from weakref import WeakValueDictionary

from flotilla.coordination import draft_wait
from flotilla.coordination.alert_types import is_driver_prompt
from flotilla.coordination.alerts import cancel_prompt, check_alerts, open_alerts
from flotilla.coordination.board_alerts import (
    deliver_alerts,
    graph_alerts,
    overdue_alerts,
    session_alerts,
)
from flotilla.coordination.graph import (
    add_speaks_to,
    is_pair,
    load_edges,
    manager_start_pairs,
    save_edges,
)
from flotilla.coordination.messages import attention, message_states, socket_pid
from flotilla.coordination.say import (
    SOCKET_OPS,
    deliver_peers,
    deliver_redeliveries,
    delivery_blocked,
)
from flotilla.coordination.sends import deliver
from flotilla.coordination.tool_results import configured_output_cap
from flotilla.infra import doctor, rtk
from flotilla.infra.deploy import code_revision
from flotilla.infra.files import FileSampler, deliver_file_pings
from flotilla.infra.host import (
    Processes,
    agent_commands,
    live_runner_pid,
    live_runners,
    proc_start_ticks,
    process_cwd,
    read_registry,
)
from flotilla.infra.local_env import load_local_env
from flotilla.infra.persistence import atomic_write
from flotilla.infra.timing import seconds
from flotilla.lifecycle import auto_hibernate, auto_reload, codebase_memory, worktrees
from flotilla.lifecycle.agents import argv_settings, session_role
from flotilla.lifecycle.auto_continue import continue_plan, schedule_continue
from flotilla.lifecycle.auto_hibernate import (
    restore_failed_wake,
    schedule_auto_hibernate,
)
from flotilla.lifecycle.auto_reload import schedule_auto_reload
from flotilla.lifecycle.chat import activity as chat_activity
from flotilla.lifecycle.context_links import ContextLinks
from flotilla.lifecycle.doing import claude_context, phase_activity, running_subagents
from flotilla.lifecycle.git_work import GitLab, observed_git, read_pass, tool_key
from flotilla.lifecycle.harness import harness_fingerprint, harness_status
from flotilla.lifecycle.lifecycle_policy import pending_action
from flotilla.lifecycle.transcripts import (
    DELEGATE_READ,
    DelegateReaders,
    SessionTranscripts,
    conversation_view,
)
from flotilla.log import (
    UNKNOWN_HARNESS,
    BoardView,
    EventLog,
    SessionView,
    _optional,
    driver_capabilities,
    expires_prompts,
    flotilla_code,
    message_key,
    now_ts,
)
from flotilla.safety import native_spawn
from flotilla.sdk import (
    RunnerLink,
    check_subagent_sends,
    deliver_reloaded_subagent_sends,
    has_transcript_source,
    is_sdk,
    runner_call,
    schedule_task,
    write_frame,
)
from flotilla.sdk import session_name as _session_name
from flotilla.telemetry.retro_service import RetroService
from flotilla.telemetry.oom_alerts import OomMonitor
from flotilla.telemetry.processes import Sampler, deliver_process_stops
from flotilla.telemetry.remote_processes import RemotePoller, deliver_process_pings
from flotilla.telemetry.resource_alerts import ResourceMonitor
from flotilla.telemetry.runs import (
    LogTail,
    active_runs,
    pid_alive,
    poll_runs,
    session_runs,
)
from flotilla.telemetry.watchers import WatchEngine
from flotilla.usage import cold_cache
from flotilla.usage.activity_stats import mcp_call_sort_key
from flotilla.usage.usage import UsageCounter, combine, merged, session_result

logger = logging.getLogger(__name__)

NAME_MAX = 48
NAME = re.compile(rf"[a-z0-9][a-z0-9_-]{{0,{NAME_MAX - 1}}}")
NAME_RULE = f"name must be 1-{NAME_MAX} lowercase letters, digits, - or _, starting with a letter or digit"
POLL_SECONDS = seconds("FLOTILLA_POLL_SECONDS", 2)
FOLLOW_SECONDS = seconds("FLOTILLA_FOLLOW_SECONDS", 0.5)
SOCKET_LIMIT = 16 * 2**20
REPO = Path(__file__).resolve().parent.parent
TranscriptScope = Literal["all", "current", "history", "visible"]
USAGE_SUMMARY = ("busy_s", "model_s", "tools_s", "wall_s", "tokens", "cost_usd")

# Ordered positional fields for the CLI's socket requests. The server also
# accepts requests from clients that don't go through the command parser.
CLI_FIELDS = {
    "deploy-notice": (),
    "rename": ("old", "new"),
    "reload": ("name",),
    "resume": ("name",),
    "import": ("path",),
    "clear": ("name",),
    "switch-agent": ("name",),
    "snapshots": ("name",),
    "handoff": ("name", "version"),
    "restore": ("name", "version"),
    "forget": ("name",),
    "send": ("name", "text"),
    "chat": ("name",),
    "questions": (),
    "workspaces": (),
    "retro": (),
    "answer": ("id", "answer"),
}
CLI_OPS = (
    *CLI_FIELDS,
    "waiting",
    "answer_permission",
    "artifacts",
)


@dataclass(frozen=True)
class Config:
    """Where flotilla keeps its files and what it watches, from the FLOTILLA_* variables."""

    home: Path
    claude_home: Path
    harness: Path | None
    port: int
    bind: str
    frontend_dist: Path
    agy_home: Path = field(
        default_factory=lambda: Path("~/.gemini/antigravity-cli").expanduser()
    )
    claude_config_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
        )
    )
    forwarded_allow_ips: str | None = None
    public_url: str | None = None
    harness_tree: bool | None = None

    @classmethod
    def from_env(cls, *, load_local: bool = True) -> "Config":
        if load_local:
            load_local_env(repo=REPO)
        env = os.environ.get
        raw_harness = env("FLOTILLA_HARNESS", "").strip()
        raw_tree = env("FLOTILLA_HARNESS_TREE", "").strip().lower()
        tree_modes = {"1": True, "true": True, "0": False, "false": False}
        frontend = env("FLOTILLA_FRONTEND_DIST", REPO / "frontend" / "dist")
        claude_config = env("CLAUDE_CONFIG_DIR")
        claude_home = env("FLOTILLA_CLAUDE_HOME") or claude_config or "~/.claude"
        agy_home = env("FLOTILLA_AGY_HOME", "~/.gemini/antigravity-cli")
        return cls(
            home=Path(env("FLOTILLA_HOME", "~/flotilla")).expanduser().absolute(),
            claude_home=Path(claude_home).expanduser(),
            harness=Path(raw_harness).expanduser() if raw_harness else None,
            port=int(env("FLOTILLA_PORT", "8005")),
            bind=env("FLOTILLA_BIND", "127.0.0.1"),
            frontend_dist=Path(frontend).expanduser().absolute(),
            claude_config_dir=Path(claude_config or Path.home() / ".claude"),
            agy_home=Path(agy_home).expanduser(),
            forwarded_allow_ips=env("FLOTILLA_FORWARDED_ALLOW_IPS", "").strip() or None,
            public_url=env("FLOTILLA_PUBLIC_URL", "").strip().rstrip("/") or None,
            harness_tree=tree_modes.get(raw_tree),
        )

    def _storage_dir(self, key, sibling, local):
        if override := os.environ.get(key):
            return Path(override).expanduser().resolve()
        return (
            Path.home() / sibling
            if self.home == Path.home() / "flotilla"
            else self.home / local
        )

    @property
    def worktrees_dir(self) -> Path:
        return self._storage_dir("FLOTILLA_WORKTREES_DIR", "flotilla-wt", "worktrees")

    @property
    def repos_dir(self) -> Path:
        return self._storage_dir("FLOTILLA_REPOS_DIR", "flotilla-repos", "repos")

    @property
    def state(self) -> Path:
        return self.home / "state"

    @property
    def db(self) -> Path:
        return self.state / "flotilla.db"


def default_efforts(
    claude_config_dir: Path, codex_home: Path | None = None
) -> dict[str, str]:
    from flotilla.drivers import DRIVERS

    return {
        name: effort
        for name, cls in DRIVERS.items()
        if (effort := cls.default_effort(claude_config_dir, codex_home)) is not None
    }


def make_state(config: Config) -> Path:
    config.state.mkdir(parents=True, exist_ok=True)
    config.state.chmod(0o700)
    return config.state


def observe_transcript_git(
    owner: str, directory: Path, candidates: list[tuple], known: dict
) -> list[dict]:
    """Resolve newly completed tools, retaining the replayed Git evidence and its order."""
    candidates.sort(key=lambda row: row[2][0]["result_ts"] or "")
    events = []
    prior = [record for rows in known.values() for record in rows]
    with read_pass():
        for conversation, agent, candidate in candidates:
            key = tool_key(conversation, agent, candidate[0]["id"])
            if key in known:
                continue
            records = observed_git(candidate, directory, conversation, agent, prior)
            if records:
                events.append(
                    {
                        "type": "git_activity",
                        "session": owner,
                        "tool": key,
                        "records": records,
                    }
                )
                known[key] = records
                prior.extend(records)
    return events


@dataclass
class _MergedSubagent:
    """Keep the ordered published counters that produced one subagent's totals."""

    sources: list[UsageCounter]
    counter: UsageCounter
    result: dict


@dataclass
class _HostSample:
    """Collect host observations without consulting the mutable board in the worker."""

    runners: dict
    known_pids: dict
    states: dict
    entries: dict
    pid_names: dict
    registry_names: dict
    argvs: dict
    fingerprint: tuple | None

    @classmethod
    def read(cls, config, targets, known_pids):
        """Read the process trees, native registry and harness in one worker pass."""
        sdk_sids = {
            name: sid for name, (_, _, sid) in targets.items() if sid is not None
        }
        runners = live_runners(config, sdk_sids, known_pids=known_pids)
        pids = {}
        for sid, pid in runners.items():
            previous = known_pids.get(sid)
            if previous and previous[0] == pid:
                pids[sid] = previous
            elif (start := proc_start_ticks(pid)) is not None:
                pids[sid] = (pid, start)
        states = {}
        processes = Processes()
        registry = read_registry(config.claude_home)
        fingerprint = None
        harness_path = config.harness
        if harness_path is not None:
            try:
                fingerprint = harness_fingerprint(
                    harness_path, tree=config.harness_tree
                )
            except (OSError, UnicodeError) as error:
                logger.debug("could not read harness fingerprint: %s", error)
        entries = {}
        pid_names, registry_names, argvs = {}, {}, {}
        from flotilla.drivers import DRIVERS

        for name, (_, agent_name, sid) in targets.items():
            runner_pid = runners.get(sid) if sid is not None else None
            found = (
                processes.find_agent(runner_pid, agent_commands(agent_name))
                if runner_pid is not None
                else None
            )
            agent = found[0] if found else None
            driver = DRIVERS.get(agent_name)
            entry = (
                driver.registry_entry(processes, agent, registry)
                if agent and driver
                else None
            )
            if agent:
                pid_names[agent] = name
                argvs[name] = processes.argv(agent)
            if entry:
                entries[name] = entry
                pid_names[entry["pid"]] = name
                if entry.get("name"):
                    registry_names[entry["name"]] = name
            states[name] = {
                "running": agent is not None,
                "status": entry["status"] if entry else "unknown",
                "session_id": entry["sessionId"] if entry else sid,
                "cwd": process_cwd(agent) if agent else None,
                "claude_name": entry.get("name") if entry else None,
            }
        return cls(
            runners,
            pids,
            states,
            entries,
            pid_names,
            registry_names,
            argvs,
            fingerprint,
        )


class Server:
    """The log, the host polling that feeds it, the transcripts it reads, the runners it links to, and the requests from the CLI."""

    def __init__(self, config: Config):
        from flotilla.telemetry.provider_incidents import configure

        self.config = config
        self.boot_id = uuid.uuid4().hex
        self.provider_scopes, self.provider_incident_stagger = configure()
        self.tool_output_cap = configured_output_cap()
        make_state(config)
        self.log = EventLog(config.db)
        self.message_snapshot_lock = asyncio.Lock()
        self.lock = asyncio.Lock()
        self.send_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.pending_delegate_worktrees: dict[str, dict] = {}
        self.removing_worktree_paths: set[str] = set()
        self.launching_runner_paths: dict[str, int] = {}
        self.transcripts: dict[str, SessionTranscripts] = {}
        self.delegate_readers: dict[str, DelegateReaders] = {}
        self.transcript_sources: dict[tuple[str, str], SessionTranscripts] = {}
        self.transcript_reads: dict[tuple[str, str], asyncio.Task] = {}
        self.transcript_owners: dict[str, str] = {}
        self.transcript_sweep: asyncio.Task | None = None
        self.transcript_history: asyncio.Task | None = None
        self.startup_doctor_task: asyncio.Task | None = None
        self.transcript_reads_closed = False
        self.transcript_git_pending: dict[str, list[tuple]] = {}
        self.transcript_git_tasks: dict[str, tuple[asyncio.Task, set[str]]] = {}
        self.gitlab = GitLab()
        self.pid_names: dict[int, str] = {}
        self.registry_names: dict[str, str] = {}
        self.argvs: dict[str, list[str]] = {}
        self.busy: dict[str, str] = {}
        self.reloading: set[str] = set()
        # subagent send ids held on an old runner when reload stopped it, waiting for the replacement
        self.reloaded_subagent_sends: set[str] = set()
        # send ids currently in flight to runner_call and any delivered before subagent_send logged them
        self.pending_subagent_sends: set[str] = set()
        self.early_delivered_subagent_sends: set[str] = set()
        self.early_forwarded_subagent_sends: set[str] = set()
        # stable session id -> (conversation, limit) of its last failed automatic compact
        self.compact_failures: dict[str, tuple[str, int]] = {}
        self.compact_pending: set[str] = set()
        self.switch_recovery_pending: set[str] = set()
        self.continue_pending: set[str] = set()
        self.auto_reload_task: asyncio.Task | None = None
        self.last_auto_reload: float | None = None
        self.auto_reload_done: dict[str, str | None] = {}
        self.auto_reload_failures: dict[
            str, tuple[str | None, str | None, str | None]
        ] = {}
        self.auto_reload_config_done: dict[
            str,
            tuple[
                tuple[str | None, bool, bool],
                tuple[str | None, bool | None, bool | None],
            ],
        ] = {}
        self.auto_reload_config_failures: dict[str, tuple] = {}
        self.auto_reload_refusals: dict[str, float] = {}
        self.auto_hibernate_task: asyncio.Task | None = None
        self.last_auto_hibernate: float | None = None
        self.auto_hibernate_backoff: dict[str, float] = {}
        self.wake_tasks: dict[str, asyncio.Task] = {}
        self.explicit_wakes: set[asyncio.Task] = set()
        self.wake_failures: dict[str, tuple[float, str]] = {}
        # Stable session ID -> launch directories to restore once a failed wake exits.
        self.wake_restore: dict[str, list[str] | None] = {}
        # The poll releases each hold once its agent stopped and any failed wake runner exited.
        self.stop_holds: dict[str, ExitStack] = {}
        # (stable session id, driver or None) -> source results, merged counters, and their usage view.
        self.usage_cache: dict[
            tuple[str, str | None],
            tuple[tuple[dict, ...], UsageCounter, dict[str, _MergedSubagent], dict],
        ] = {}
        self._combined_usage_cache: dict[
            str, tuple[dict, tuple[tuple[str, dict], ...], dict]
        ] = {}
        self._chat_segment_cache: dict[tuple[str, str | None], tuple[tuple, list[dict], dict[int, int]]] = {}
        self._board_cache: dict | None = None
        self.tasks: set[asyncio.Task] = set()
        # async child-runner reaper tasks cancelled cleanly on serve shutdown without signaling runners
        self.reaper_tasks: set[asyncio.Task] = set()
        self.manager_action_tasks: dict[str, asyncio.Task] = {}
        self.pending_delegate_launches: set[str] = set()
        self.delegate_waiters: dict[str, asyncio.Event] = {}
        self.delegate_turn_seqs: dict[str, int] = {}
        self.delegate_stale_deltas: dict[str, dict] = {}
        # (delegate id, turns) pairs that already emitted a user-stop lifecycle alert for that turn
        self.delegate_stop_notified: set[tuple[str, int]] = set()
        # orders runner revision reports, which find their code commit with git; made in the event loop
        self.revision_lock: asyncio.Lock | None = None
        # alerts not yet delivered: {"to": stable session id, "kind", "text", "ids": overdue message ids it reminds of,
        self.pending_alerts: list[dict] = []  # "since": monotonic time}
        self.alerts_sent: dict[str, float] = {}
        self.flushing_wakeups: set[str] = set()
        self.graph_edges: list[list] | None = None
        self.graph_session_isolation: dict[str, bool] | None = None
        # session_id -> (pid, start_ticks) of live runners remembered across polls (including .pid-less cutover runners)
        self.runner_pids: dict[str, tuple[int, int]] = {}
        self.runners: dict[str, RunnerLink] = {}
        self.live: dict[str, set[asyncio.Queue[dict | None]]] = {}
        self.queue_reasons: dict[str, str] = {}
        self.rate_limit_checked: dict[str, str] = {}
        self.pending_redeliveries: dict[str, dict] = {}
        self.interrupt_guards: dict[str, tuple[float, bool]] = {}
        # error ids already suppressed by an interrupt guard, so re-subscribing does not re-raise them
        self.suppressed_error_ids: set[str] = set()
        # (stable session id, driver question id) -> {"chat_id", "message_id"} while a Telegram permission answer is in flight
        self.pending_permission_origins: dict[tuple[str, str], dict[str, int]] = {}
        # (stable session id, driver question id) -> in-flight approval routing keys
        self.routing_approvals: set[tuple[str, str]] = set()
        # (stable session id, driver question id) -> actor metadata while answer_question awaits runner_call
        self.pending_permission_actors: dict[tuple[str, str], dict] = {}
        self.run_tails: dict[str, LogTail] = {}
        self.runs_from_before_restart: set[str] = set()
        self.run_live: dict[str, dict] = {}
        self.last_run_check: float | None = None
        self.files = FileSampler(self)
        self.context_links = ContextLinks()
        self.resources = ResourceMonitor(self)
        self.oom = OomMonitor(self)
        self.watchers = WatchEngine(self)
        self.retro = RetroService(self)
        self.processes = Sampler(self)
        hosts = config.state / "ssh-hosts"
        hosts.mkdir(mode=0o700, parents=True, exist_ok=True)
        hosts.chmod(0o700)
        self.remote = RemotePoller(self)
        self.held_stops: set[str] = set()
        for run in active_runs(self.log.board):
            self.run_tails[run["id"]] = LogTail(Path(run["log"]), from_end=True)
            self.runs_from_before_restart.add(run["id"])

    async def run_polls(self) -> None:
        """Poll every POLL_SECONDS until cancelled; a failed poll is logged once per distinct error and polling goes on."""
        from flotilla.lifecycle.snapshots import schedule_switch_recovery

        last_error = None
        try:
            while True:
                try:
                    schedule_switch_recovery(self)
                    await self.poll(background=True)
                except Exception as error:
                    if repr(error) != last_error:
                        logger.exception("poll failed; polling goes on")
                    last_error = repr(error)
                else:
                    if last_error is not None:
                        logger.warning("poll works again")
                    last_error = None
                await asyncio.sleep(POLL_SECONDS)
        finally:
            await self.stop_transcript_reads()

    @property
    def board_view(self) -> BoardView:
        """Resolve names against the current fold, including after a rebuild."""
        return BoardView(self.log.board)

    def sdk_session_ids(self) -> dict[str, str]:
        return {
            name: sid
            for name, session in self.log.board["sessions"].items()
            if is_sdk(session) and (sid := self.log.session_ids.get(name)) is not None
        }

    def remember_runner_pid(self, session_id: str, pid: int) -> None:
        start = proc_start_ticks(pid)
        if start is not None:
            self.runner_pids[session_id] = (pid, start)

    @staticmethod
    def _running_delegates(board, owner):
        """Select delegate IDs for the same owner in a poll or board snapshot."""
        return (
            key
            for key, row in board["delegates"].items()
            if row["session"] == owner and row["status"] == "running"
        )

    def _poll_targets(self):
        """Capture each name's stable owner, agent and runner identity."""
        return {
            name: (
                row["id"],
                row["agent"],
                self.log.session_ids.get(name) if is_sdk(row) else None,
            )
            for name, row in self.log.board["sessions"].items()
        }

    async def poll(self, *, background: bool = False) -> None:
        """Sample outside the background poll lock. Lifecycle callers already hold it."""
        while True:
            targets = self._poll_targets()
            prior = self.runner_pids
            known = prior.copy()
            sample = await asyncio.to_thread(
                _HostSample.read, self.config, targets, known
            )
            async with self.lock if background else nullcontext():
                if (
                    prior is not self.runner_pids
                    or known != self.runner_pids
                    or targets != self._poll_targets()
                ):
                    if background:
                        return
                    continue
                await self._apply_poll(sample)
                return

    async def _apply_poll(self, sample: _HostSample) -> None:
        """Publish a complete current sample and advance ordered lifecycle actions."""
        self.runner_pids = sample.known_pids
        self.processes.runners = sample.runners
        board = self.log.board
        fingerprint = sample.fingerprint
        if fingerprint is not None:
            sha, instructions = fingerprint
            if sha != board["harness_sha"]:
                event = {"type": "harness_file", "sha1": sha}
                if sha != instructions:
                    event["instructions_sha1"] = instructions
                self.log.append(event)
        for name, session in board["sessions"].items():
            state = sample.states[name]
            runner_pid = sample.runners.get(self.log.session_ids.get(name))
            before = self.log.last_state.get(name)
            if state != before:
                # A session's agent starting the first time (its runner may come up before Claude) is not "running again".
                first_run = state["running"] and name not in self.log.ran
                was_hibernated = bool(session.get("hibernated"))
                # Notify consumers before the replay fold implicitly closes these prompts.
                if expires_prompts(session, state):
                    for alert in open_alerts(self, "question", session["id"]):
                        if is_driver_prompt(alert):
                            cancel_prompt(self, alert)
                self.log.append({"type": "session_state", "name": name, **state})
                if not first_run:
                    session_alerts(
                        self, name, before, state, was_hibernated=was_hibernated
                    )
                if not state["running"] and before and before.get("running"):
                    from flotilla.sdk import take_delegate_end

                    sid = self.log.session_ids.get(name) or ""
                    for d_id in list(self._running_delegates(board, session["id"])):
                        take_delegate_end(self, sid, {"id": d_id, "status": "stopped"})
            stable_id = session["id"]
            if (
                not state["running"]
                and runner_pid is None
                and stable_id in self.wake_restore
            ):
                if not session["hibernated"]:
                    restore_failed_wake(self, stable_id, self.wake_restore[stable_id])
                del self.wake_restore[stable_id]
        for name in list(self.stop_holds):
            session = board["sessions"].get(name)
            if session is None or (
                not session["running"] and session["id"] not in self.wake_restore
            ):
                self.stop_holds.pop(name).close()
        self.pid_names, self.registry_names = sample.pid_names, sample.registry_names
        self.argvs = sample.argvs
        self.update_links(sample.runners)
        self.schedule_transcript_reads()
        for name, session in board["sessions"].items():
            harness = dict(UNKNOWN_HARNESS)
            entry = sample.entries.get(name)
            if self.config.harness is not None and entry and board["harness_sha"]:
                if self.transcript_owners.get(entry["sessionId"]) != session["id"]:
                    continue
                transcripts = self.transcripts.get(entry["sessionId"])
                loads = transcripts.loads() if transcripts else []
                harness = harness_status(
                    loads,
                    board["harness_sha"],
                    self.log.versions,
                    self.log.harness_instructions,
                )
                if (
                    harness["state"] == "stale"
                    and self.log.reloaded.get(name, "") > self.log.versions[-1][0]
                ):
                    harness["state"] = "pending"
            if harness != session["harness"]:
                self.log.append({"type": "harness", "name": name, **harness})
        await self._poll_actions(board)

    async def _poll_actions(self, board):
        """Keep scheduling and delivery ordered under the poll lock."""
        from flotilla.lifecycle.snapshots import schedule_compact
        from flotilla.telemetry.provider_incidents import (
            advance as advance_provider_incidents,
        )

        if board["open_provider_incidents"]:
            advance_provider_incidents(self, time.time())
        from flotilla.usage.usage_pause import advance as advance_usage_pause

        advance_usage_pause(self)
        if self.files.polled:
            for schedule in (
                schedule_compact,
                schedule_continue,
                schedule_auto_reload,
                schedule_auto_hibernate,
            ):
                schedule(self)
        self.push_auto_background()
        self.push_guardrails()
        self.push_native_spawn()
        for send in (
            deliver_reloaded_subagent_sends,
            deliver,
            draft_wait.deliver,
            deliver_peers,
            deliver_redeliveries,
        ):
            await send(self)
        check_subagent_sends(self)
        graph_alerts(self)
        overdue_alerts(self)
        if any(
            run["pid"] is not None and not pid_alive(run["pid"])
            for run in active_runs(board)
        ):
            await self.oom.probe_local()
        poll_runs(self)
        await deliver_alerts(self)
        if board["manager_actions"]:
            from flotilla.coordination.manager_actions import advance

            await advance(self)
        await deliver_process_stops(self)
        await deliver_process_pings(self)
        self.resources.schedule_delivery()
        self.oom.schedule_delivery()
        await deliver_file_pings(self)
        from flotilla.coordination.approvals import check_routed_approvals
        from flotilla.coordination.questions import check_routed_questions

        check_routed_questions(self)
        check_routed_approvals(self)
        check_alerts(self)

    def update_links(self, runners: Mapping[str, int]) -> None:
        """Keep one runner subscription for each SDK session with a live runner, and end the others."""
        wanted = {
            sid: runners[sid]
            for sid in self.sdk_session_ids().values()
            if sid in runners
        }
        for session_id, link in list(self.runners.items()):
            if wanted.get(session_id) != link.runner_pid:
                self.discard_link(session_id)
        for session_id in wanted.keys() - self.runners.keys():
            self.runners[session_id] = RunnerLink(self, session_id, wanted[session_id])

    def discard_link(self, session_id: str) -> None:
        link = self.runners.pop(session_id, None)
        if link is not None:
            link.stop()

    def record_runner_revision(
        self, session_id: str, commit: str | None
    ) -> asyncio.Task:
        """Resolve revisions in arrival order, off the event loop."""
        return schedule_task(self, self.record_runner_revision_now(session_id, commit))

    async def record_runner_revision_now(
        self, session_id: str, commit: str | None
    ) -> None:
        if self.revision_lock is None:
            self.revision_lock = asyncio.Lock()
        async with self.revision_lock:
            code_commit = await code_revision(REPO, commit)
            self.append_runner_revision(session_id, commit, code_commit)

    def _runner_owner(self, session_id):
        """Resolve a conversation to its current stable owner after any rename."""
        name = _session_name(self, session_id)
        return self.board_view.session(name).id if name is not None else None

    def append_runner_revision(
        self, session_id: str, commit: str | None, code_commit: str | None
    ) -> None:
        stable_id = self._runner_owner(session_id)
        if stable_id is None:
            return
        revisions = self.log.board["runner_revisions"]
        code_revisions = self.log.board["runner_code_revisions"]
        same_commit = stable_id in revisions and revisions[stable_id] == commit
        if same_commit and (
            code_commit is None or code_revisions.get(stable_id) == code_commit
        ):
            return  # Keep a previously resolved revision if Git failed this time.
        self._runner_event(
            "runner_revision", stable_id, commit=commit, code_commit=code_commit
        )

    def _runner_event(self, kind, stable_id, **data):
        self.log.append({"type": kind, "session": stable_id, **data})

    def record_runner_config(self, session_id: str, config: dict) -> None:
        stable_id = self._runner_owner(session_id)
        if stable_id is None:
            return
        schema = {"role": str, "codebase_memory": bool, "rtk_filter": bool}
        normalized = {
            k: config[k] if isinstance(config.get(k), t) else None
            for k, t in schema.items()
        }
        live_tuple = tuple(normalized.values())
        servers = config.get("mcp_servers")
        normalized["mcp_servers"] = (
            [s for s in servers if isinstance(s, str) and s]
            if isinstance(servers, list)
            else []
        )
        if self.log.board["runner_configs"].get(stable_id) != normalized:
            self._runner_event("runner_config", stable_id, **normalized)
        done = self.auto_reload_config_done.get(stable_id)
        if done is not None and done[1] != live_tuple:
            self.auto_reload_config_done.pop(stable_id, None)

    def mcp_activity(self, name: str, session: dict, *, limit: int = 10) -> dict:
        board = self.log.board
        sid = session["id"]
        live_cfg = board["runner_configs"].get(sid)
        attached = (
            list(live_cfg["mcp_servers"])
            if session.get("running") and isinstance(live_cfg, dict)
            else []
        )
        counts: Counter[str] = Counter()
        calls: list[dict] = []
        transcripts = self._current_transcripts(name)
        if transcripts is not None:
            for part in (transcripts.main, *transcripts.subagents.values()):
                if part is not None:
                    counts.update(part.chat.mcp_counts)
                    calls.extend(map(dict, reversed(part.chat.mcp_calls)))
        calls.sort(key=mcp_call_sort_key, reverse=True)
        return {
            "attached": attached,
            "counts": dict(sorted(counts.items())),
            "recent": calls[: max(0, limit)],
        }

    def session_add_dirs(self, name: str, session: dict) -> list[str]:
        """Return the session's configured --add-dir directories."""
        from flotilla.control import argv_add_dirs

        dirs: list[str] = []
        link = self.link(name)
        if link is not None and link.add_dirs:
            dirs.extend(link.add_dirs)
        if hibernated := session.get("hibernated_add_dirs"):
            dirs.extend(hibernated)
        dirs.extend(argv_add_dirs(self.argvs.get(name, [])))
        return list(dict.fromkeys(dirs))

    @staticmethod
    def _subagents(transcripts):
        """Snapshot subagent watches and native metadata for chat and activity views."""
        if transcripts is None:
            return [], {}
        agents = list(transcripts.subagents.items())
        tails = [(key, sub.tail.path, sub.watch) for key, sub in agents]
        return tails, {
            key: sub.meta
            for key, sub in agents
            if getattr(sub, "meta", None) is not None
        }

    def _running(self, session, transcripts, runner_ids):
        tails, metas = self._subagents(transcripts)
        excluded = (
            self.log.board["delegates"]
            if uses_recent_subagents(session)
            else transcripts.subagents
        )
        return running_subagents(
            tails, time.time(), runner_ids, exclude_recent=excluded.keys(), metas=metas
        )

    def board_session_running_subagents(
        self, name: str, session: dict, delegates: tuple[str, ...] = ()
    ) -> list[dict[str, str | bool]]:
        """Label running agents and distinguish recent transcripts from live runner work."""
        if not session.get("running"):
            return []
        runner_ids = dict.fromkeys(
            [*self.board_running_subagents(name, session), *delegates]
        )
        transcripts = self._current_transcripts(name)
        running = []
        if transcripts is not None and has_transcript_source(session):
            running = self._running(session, transcripts, runner_ids)
        seen = {item["id"] for item in running}
        result = []
        running.extend({"id": key} for key in runner_ids if key not in seen)
        for item in running:
            key = item["id"]
            delegate = self.log.board["delegates"].get(key)
            if delegate is None or delegate.get("session") != session["id"]:
                delegate = {}
            label = (
                delegate.get("description")
                or item.get("description")
                or delegate.get("agent")
                or key
            )
            entry: dict[str, str | bool] = {"id": key, "name": label}
            if delegate:
                entry["kind"] = "delegate"
            if key not in runner_ids:
                entry["reported"] = False
            result.append(entry)
        return result

    def _runner(self, name):
        """Look up a runner even while its subscription is reconnecting."""
        sid = self.log.session_ids.get(name)
        return self.runners.get(sid) if sid else None

    def link(self, name: str) -> RunnerLink | None:
        link = self._runner(name)
        return link if link is not None and link.connected else None

    def wake_link(self, name: str) -> None:
        link = self._runner(name)
        if link is not None:
            link.wake()

    def waiting_permission(
        self, name: str, session: dict
    ) -> tuple[str | None, str | None] | None:
        """Return (tool, since) of the oldest open driver permission or question prompt on the session's connected runner, or None."""
        if not SessionView(session).running_sdk:
            return None
        link = self.link(name)
        for question in (getattr(link, "questions", None) or {}).values():
            if question.get("kind") in ("permission", "question"):
                return question.get("tool"), question.get("ts")
        return None

    def _sdk_link(self, name: str, session: dict) -> RunnerLink | None:
        """Use connected runner state only for SDK sessions."""
        return self.link(name) if is_sdk(session) else None

    def board_status(self, name: str, session: dict) -> str:
        link = self._sdk_link(name, session)
        if link is None:
            return SessionView(session).status
        return "busy" if link.busy or getattr(link, "questions", None) else "idle"

    def board_background_tasks(self, name: str, session: dict) -> list[dict]:
        link = self._sdk_link(name, session)
        return list(link.background_tasks) if link is not None else []

    def board_running_subagents(self, name: str, session: dict) -> list[str]:
        link = self._sdk_link(name, session)
        return [
            *getattr(link, "running_subagents", ()),
            *getattr(link, "running_delegates", ()),
        ]

    def can_background(self, name: str | None) -> bool:
        session = self.board_view.get(name)
        return session is not None and SessionView(session).supports("background_tool")

    def board_movable_tools(self, name: str, session: dict) -> list[dict]:
        link = self._sdk_link(name, session)
        if link is None or not self.can_background(name):
            return []
        return list(link.movable_tools)

    def session_capabilities(self, name: str, session: dict) -> dict[str, bool]:
        view = SessionView(session)
        caps = driver_capabilities(view.driver)
        for key in ("fork", "native_auto_compact"):
            if caps.get(key) and not view.is_sdk:
                caps[key] = False
        if caps.get("native_spawn"):
            link = self.link(name)
            caps["native_spawn"] = view.is_sdk and (
                getattr(link, "native_spawn_supported", False)
                if link
                else not view.running
            )
        return caps

    def push_auto_background(self) -> None:
        for link in self.runners.values():
            link.push_auto_background()

    def push_native_spawn(self) -> None:
        for link in self.runners.values():
            link.push_native_spawn()

    def push_guardrails(self) -> None:
        for link in self.runners.values():
            link.push_guardrails()

    def chat_source(self, session: dict, session_id: str) -> SessionTranscripts:
        """Select the reader for the conversation's original driver."""
        state = make_state(self.config)
        if session["driver"] is None:
            return SessionTranscripts(
                self.config.claude_home,
                session_id,
                state=state,
                delegates_id=session["id"],
            )
        from flotilla.drivers import DRIVERS

        source = DRIVERS[session["driver"]].chat_source(
            self.config.claude_home, session_id, state=state
        )
        if hasattr(source, "delegates_id"):
            source.delegates_id = session["id"]
        if hasattr(source, "agy_home") and source.agy_home is None:
            source.agy_home = self.config.agy_home
        if hasattr(source, "cwd") and not source.cwd:
            source.cwd = session.get("dir") or ""
        return source

    def transcript_ids(self, name: str, scope: TranscriptScope) -> list[str]:
        current = self.log.session_ids.get(name)
        if scope == "current":
            return [current] if current else []
        if scope == "visible":
            session = self.board_view.session(name)
            switched = [
                event["previous"]
                for event in self.log.driver_switches.get(session.id, ())
            ]
            return list(dict.fromkeys([*switched, *([current] if current else [])]))
        ids = self.conversation_ids(name)
        return (
            [conversation for conversation in ids if conversation != current]
            if scope == "history"
            else ids
        )

    def schedule_transcript_reads(self) -> None:
        """Keep one current sweep and one bounded startup backfill."""
        if self.transcript_reads_closed:
            return
        sessions = self.log.board["sessions"]
        names = [
            name for name, session in sessions.items() if has_transcript_source(session)
        ]
        if not names:
            self.files.polled = True
            return
        self.transcript_sweep = self._start_once(
            self.transcript_sweep, self.sweep_transcripts, names
        )

    @staticmethod
    def _start_once(task, worker, *args, **kwargs):
        if task is None or task.done():
            return asyncio.get_running_loop().create_task(worker(*args, **kwargs))
        return task

    async def sweep_transcripts(self, names: list[str]) -> None:
        await self.refresh_transcript_batch(names, "current")
        self.files.polled = True
        if not self.transcript_reads_closed:
            self.transcript_history = self._start_once(
                self.transcript_history, self.refresh_transcript_batch, names, "history"
            )

    async def refresh_transcript_batch(
        self, names: list[str], scope: TranscriptScope
    ) -> None:
        for batch in batched(names, 2):
            if self.transcript_reads_closed:
                return
            results = await asyncio.gather(
                *(self.read_transcripts([name], scope=scope) for name in batch),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    logger.error("transcript refresh failed", exc_info=result)

    def start_startup_doctor(self, auth_mode: str | None = None) -> asyncio.Task:
        self.startup_doctor_task = self._start_once(
            self.startup_doctor_task, self._run_startup_doctor, auth_mode=auth_mode
        )
        return self.startup_doctor_task

    async def _run_startup_doctor(self, auth_mode: str | None = None) -> list[dict]:
        try:
            tools = await doctor.cached_tools_async(refresh=False)
            warnings = doctor.evaluate_startup_warnings(
                tools,
                settings=self.log.board["settings"],
                config=self.config,
                auth_mode=auth_mode,
            )
        except Exception as error:
            logger.warning("startup doctor probe failed: %s", error, exc_info=True)
            return []
        for warning in warnings:
            logger.warning(
                "startup doctor [%s]: %s — %s",
                f"{warning['severity']}:{warning['id']}",
                warning["title"],
                f"{warning['detail']} {warning['fix_hint']}",
            )
        return warnings

    async def stop_transcript_reads(self) -> None:
        """Drain in-flight workers before their owner shuts down."""
        self.transcript_reads_closed = True
        if self.startup_doctor_task is not None and not self.startup_doctor_task.done():
            self.startup_doctor_task.cancel()
        workers = (
            self.transcript_sweep,
            self.transcript_history,
            self.startup_doctor_task,
        )
        await asyncio.gather(
            *self.transcript_reads.values(),
            *(task for task, _ in self.transcript_git_tasks.values()),
            *(task for task in workers if task is not None),
            return_exceptions=True,
        )

    async def read_transcripts(
        self, names: list[str], *, scope: TranscriptScope = "all"
    ) -> None:
        sessions = self.log.board["sessions"]
        owners = [sessions[name]["id"] for name in names if name in sessions]
        for owner in owners:
            name = self.log.name_of(owner)
            if name is None or self.transcript_reads_closed:
                continue
            ids = self.transcript_ids(name, scope)
            while name is not None:
                for conversation in ids:
                    if self.transcript_reads_closed:
                        return
                    name = self.log.name_of(owner)
                    if name is None:
                        break
                    if conversation not in self.conversation_ids(name):
                        continue
                    if (
                        scope == "visible"
                        and conversation != self.log.session_ids.get(name)
                        and self.transcript_owners.get(conversation) == owner
                        and (existing := self.transcripts.get(conversation)) is not None
                        and existing.main is not None
                    ):
                        continue
                    session = sessions[name]
                    key = (owner, conversation)
                    task = self.transcript_reads.get(key)
                    if task is None:
                        driver = self.log.conversation_drivers.get(
                            conversation, session["driver"]
                        )
                        task = asyncio.create_task(
                            self.refresh_conversation(
                                key, {**session, "driver": driver}
                            )
                        )
                        self.transcript_reads[key] = task
                        task.add_done_callback(self.finish_transcript_read)
                    await asyncio.shield(task)
                name = self.log.name_of(owner)
                if name is None:
                    break
                needed = self.transcript_ids(name, scope)
                if needed != ids:
                    ids = needed
                    continue
                if len(self.conversation_ids(name)) > 1:
                    self.merge_usage(name, self.conversation_transcripts(name))
                    for driver in self.conversation_providers(name):
                        parts = self.conversation_transcripts(name, driver)
                        self.merge_usage(name, parts, driver)
                visible = set(ids) if scope in ("current", "visible") else None
                await self.flush_transcript_git(owner, visible=visible)
                name = self.log.name_of(owner)
                if name is None or (needed := self.transcript_ids(name, scope)) == ids:
                    break
                ids = needed

    def finish_transcript_read(self, task: asyncio.Task) -> None:
        """Retrieve an abandoned read's error even when its waiter was canceled."""
        if not task.cancelled():
            task.exception()

    async def refresh_conversation(self, key: tuple[str, str], session: dict) -> None:
        """Update a private incremental reader and publish its view against the current owner."""
        from flotilla.lifecycle.compaction_events import record_native

        owner, conversation = key
        try:
            source = self.transcript_sources.get(key)
            if source is None:
                source = self.chat_source(session, conversation)
                self.transcript_sources[key] = source
            previous = (
                self.transcripts.get(conversation)
                if self.transcript_owners.get(conversation) == owner
                else None
            )
            directory = Path(session["dir"] or "/")
            delegates = self.delegate_readers.setdefault(
                owner, DelegateReaders(self.config.state / "delegates" / owner)
            )

            def read():
                token = DELEGATE_READ.set(delegates)
                try:
                    messages = source.update(self.config.harness)
                finally:
                    DELEGATE_READ.reset(token)
                view = conversation_view(source, previous)
                delegate_messages, candidates, tools = delegates.take_effects()
                messages.extend(delegate_messages)
                file_tools = [(owner, directory, each) for each in tools]
                for agent, part in [(None, source.main), *source.subagents.items()]:
                    if part is None or getattr(part, "published", False):
                        continue
                    candidates.extend(
                        (conversation, agent, item) for item in part.chat.git_candidates
                    )
                    part.chat.git_candidates.clear()
                    if part.chat.file_tools:
                        file_tools.append((owner, directory, part.chat.file_tools))
                        part.chat.file_tools = []
                return view, messages, candidates, file_tools

            view, messages, candidates, file_tools = await asyncio.to_thread(read)
            name = self.log.name_of(owner)
            if name is None or conversation not in self.conversation_ids(name):
                self.transcript_sources.pop(key, None)
                return
            self.transcripts[conversation] = view
            self.transcript_owners[conversation] = owner
            self.files.queue_evidence(file_tools)
            if candidates:
                self.transcript_git_pending.setdefault(owner, []).extend(candidates)
            record_native(
                self, name, conversation, view.main.chat.compactions if view.main else []
            )
            for agent, message in messages:
                self.log_message(name, agent, message, set(view.subagents))
        except Exception:
            self.transcript_sources.pop(key, None)
            raise
        finally:
            del self.transcript_reads[key]

    async def flush_transcript_git(
        self, owner: str, *, visible: set[str] | None = None
    ) -> None:
        """Schedule observations and keep historical Git work off the visible chat path."""
        if self.transcript_reads_closed or not self.transcript_git_pending.get(owner):
            return
        while (running := self.transcript_git_tasks.get(owner)) is not None:
            task, observed = running
            if visible is not None and not visible.issuperset(observed):
                return
            await asyncio.shield(task)
        candidates = self.transcript_git_pending.get(owner)
        name = self.log.name_of(owner)
        if not candidates or name is None or self.transcript_reads_closed:
            return
        conversations = self.conversation_ids(name)
        if any(self.transcript_owners.get(part) != owner for part in conversations):
            return
        count = len(candidates)
        resolved = [
            (part, agent, item)
            for conversation, agent, item in candidates
            for part in (
                [conversation]
                if conversation is not None
                else [
                    each
                    for each in conversations
                    if agent in self.transcripts[each].subagents
                ]
            )
        ]
        order = {
            conversation: index for index, conversation in enumerate(conversations)
        }
        resolved.sort(key=lambda row: order.get(row[0], len(order)))
        observed = {part for part, _, _ in resolved}
        task = asyncio.create_task(
            self.observe_conversation_git(owner, candidates, count, resolved)
        )
        self.transcript_git_tasks[owner] = task, observed
        task.add_done_callback(self.finish_transcript_read)
        if visible is None or visible.issuperset(observed):
            await asyncio.shield(task)

    async def observe_conversation_git(
        self, owner: str, candidates: list[tuple], count: int, resolved: list[tuple]
    ) -> None:
        """Publish the scheduled observation batch without taking newer candidates."""
        try:
            name = self.log.name_of(owner)
            if name is None:
                return
            directory = Path(self.log.board["sessions"][name]["dir"] or "/")
            known = dict(self.log.board["git_activity"].get(owner, {}))
            events = await asyncio.to_thread(
                observe_transcript_git, owner, directory, resolved, known
            )
            if events and self.log.name_of(owner) is not None:
                self.log.append_many(events)
            del candidates[:count]
            if not candidates:
                self.transcript_git_pending.pop(owner, None)
        finally:
            del self.transcript_git_tasks[owner]

    def forget_transcript_views(self, owner: str) -> None:
        for conversation, stable_id in list(self.transcript_owners.items()):
            if stable_id == owner:
                del self.transcript_owners[conversation]
                self.transcripts.pop(conversation, None)
        for cache in (self.transcript_sources, self.usage_cache, self._chat_segment_cache):
            for key in list(cache):
                if key[0] == owner:
                    del cache[key]
        self._combined_usage_cache.pop(owner, None)
        self.delegate_readers.pop(owner, None)
        self.transcript_git_pending.pop(owner, None)

    def log_message(
        self, name: str, agent_id: str | None, message: dict, subagents: set[str]
    ) -> None:
        seen_in = name if agent_id is None else f"{name}/{agent_id}"
        if message["direction"] == "in":
            event = {
                "from": self.pid_names.get(message["from_pid"]) or message["from_name"],
                "to": seen_in,
                "kind": "session",
                "summary": None,
            }
        else:
            to = message["to"]
            if message["kind"] == "agent" and to in subagents:
                to = f"{name}/{to}"
            event = {
                "from": seen_in,
                "to": self.registry_names.get(to)
                or self.pid_names.get(socket_pid(to))
                or to,
                "kind": message["kind"],
                "summary": message["summary"],
            }
        event = {
            "type": "message",
            "seen_in": seen_in,
            "direction": message["direction"],
            **event,
            "text": message["text"],
            "sent": message["ts"],
        }
        if message_key(event) not in self.log.message_keys:
            self.log.append(event)

    def _same_session(self, name, stable_id):
        """Revalidate the read's owner after awaiting a transcript refresh."""
        if not self.board_view.matches(name, stable_id):
            from flotilla.control import Unknown

            raise Unknown(f"unknown session {name}")
        return self.log.board["sessions"][name]

    async def usage(self, name: str) -> dict:
        stable_id = self.board_view.session(name).id
        await self.read_transcripts([name])
        self._same_session(name, stable_id)
        result = self.cached_usage(name)
        total = result["total"]
        return {**result, "total": {**total, "cache_hit_rate": total.cache_hit_rate}}

    def conversation_ids(self, name: str) -> list[str]:
        """Return the conversation ids a session's usage counts, the current one last: every one it had after a clear or restore, else the current one."""
        current = self.log.session_ids.get(name)
        if current is None:
            return []
        past = self.log.conversations.get(name, [])
        if len(past) < 2:
            return [current]
        return [each for each in past if each != current] + [current]

    def conversation_providers(self, name: str) -> dict[str, list[str]]:
        session = self.board_view.session(name)
        providers = {}
        if self.log.driver_switches.get(session.id):
            for session_id in self.conversation_ids(name):
                driver = self.log.conversation_drivers.get(session_id) or session.driver
                providers.setdefault(driver, []).append(session_id)
        return providers

    def conversation_transcripts(
        self, name: str, driver: str | None = None
    ) -> list[SessionTranscripts]:
        ids = (
            self.conversation_ids(name)
            if driver is None
            else self.conversation_providers(name).get(driver, [])
        )
        return [
            part
            for part in map(self.transcripts.get, ids)
            if part is not None and (part.main is not None or part.subagents)
        ]

    def usage_counters(
        self, name: str, driver: str | None = None
    ) -> tuple[UsageCounter, dict[str, UsageCounter]] | None:
        """Counters belong to completed reader views."""
        parts = self.conversation_transcripts(name, driver)
        if not parts:
            return None
        key = (self.board_view.session(name).id, driver)
        if key in self.usage_cache and (driver is not None or len(parts) > 1):
            _, main, subagents, _ = self.usage_cache[key]
            return main, {agent: sub.counter for agent, sub in subagents.items()}
        last = parts[-1]
        main = last.main.usage if last.main is not None else UsageCounter()
        return main, {key: sub.usage for key, sub in last.subagents.items()}

    def merge_usage(
        self, name: str, parts: list[SessionTranscripts], driver: str | None = None
    ) -> None:
        """Deduplicate restored conversations by message and tool ID when publishing a reader view."""
        parts = [part for part in parts if part.main is not None or part.subagents]
        key = tuple(part.usage for part in parts)
        stable_id = self.board_view.session(name).id
        cache_key = (stable_id, driver)
        cached = self.usage_cache.get(cache_key)
        if (driver is None and len(parts) < 2) or (
            cached is not None
            and len(cached[0]) == len(key)
            and all(old is new for old, new in zip(cached[0], key))
        ):
            return
        subagent_counters: dict[str, list[UsageCounter]] = {}
        for part in parts:
            for agent_id, sub in part.subagents.items():
                if driver is not None and (
                    delegate := self.log.board["delegates"].get(agent_id)
                ):
                    switches = self.log.driver_switches[stable_id]
                    owner = next(
                        (
                            event["driver"]
                            for event in reversed(switches)
                            if event["ts"] <= delegate["started"]
                        ),
                        switches[0]["from_driver"],
                    )
                    if owner != driver:
                        continue
                counters = subagent_counters.setdefault(agent_id, [])
                if not any(counter is sub.usage for counter in counters):
                    counters.append(sub.usage)
        main = merged(
            [part.main.usage for part in parts if part.main is not None]
            or [UsageCounter()]
        )
        previous = cached[2] if cached is not None else {}
        subagents = {}
        for agent_id, counters in subagent_counters.items():
            subagent = previous.get(agent_id)
            if subagent is None or subagent.sources != counters:
                counter = merged(counters)
                subagent = _MergedSubagent(counters, counter, counter.result())
            subagents[agent_id] = subagent
        result = session_result(
            main.result(),
            [
                (agent_id, sub.counter.description(), sub.counter.first_ms, sub.result)
                for agent_id, sub in subagents.items()
            ],
        )
        self.usage_cache[cache_key] = (key, main, subagents, result)

    def cached_usage(self, name: str) -> dict:
        """Read usage without touching disk."""
        parts = self.conversation_transcripts(name)
        if not parts:
            return session_result(UsageCounter().result(), [])
        key = (self.board_view.session(name).id, None)
        result = (
            parts[-1].usage
            if len(parts) == 1 or key not in self.usage_cache
            else self.usage_cache[key][3]
        )
        by_driver = self.cached_driver_usage(name)
        if not by_driver:
            return result
        stable_id = key[0]
        driver_parts = tuple(by_driver.items())
        cached = self._combined_usage_cache.get(stable_id)
        if (
            cached is not None
            and cached[0] is result
            and len(cached[1]) == len(driver_parts)
            and all(
                d1 == d2 and p1 is p2
                for (d1, p1), (d2, p2) in zip(cached[1], driver_parts)
            )
        ):
            return cached[2]
        combined = {
            **result,
            "session": combine([part["session"] for part in by_driver.values()]),
            "total": combine([part["total"] for part in by_driver.values()]),
            "by_driver": {driver: part["total"] for driver, part in by_driver.items()},
        }
        self._combined_usage_cache[stable_id] = (result, driver_parts, combined)
        return combined

    def cached_driver_usage(self, name: str) -> dict[str, dict]:
        stable_id = self.board_view.session(name).id
        return {
            driver: self.usage_cache[stable_id, driver][3]
            for driver in self.conversation_providers(name)
            if (stable_id, driver) in self.usage_cache
        }

    def activity(self, name: str, session: dict) -> dict | None:
        if not has_transcript_source(session):
            return None
        waiting = self.waiting_permission(name, session)
        link = self.link(name) if SessionView(session).running_sdk else None
        phase = getattr(link, "phase", None)
        phase_detail = getattr(link, "phase_detail", None)
        phase_since = getattr(link, "phase_since", None)
        thinking_detail = getattr(link, "thinking_detail", None)
        transcripts = self._current_transcripts(name)
        if transcripts is None or transcripts.main is None:
            if waiting is not None or (
                phase == "preparing" and link is not None and link.busy
            ):
                tool, since = waiting or (phase_detail, phase_since)
                return {
                    "kind": "idle",
                    "tool": tool,
                    "input": None,
                    "since": since,
                    "names": [],
                    "phase": "waiting_input" if waiting is not None else "preparing",
                }
            if phase == "typing" and link is not None and link.busy:
                return {
                    **chat_activity({}, None, None, False),
                    "names": [],
                    "phase": "typing",
                    "since": phase_since,
                }
            return None
        if not session["running"]:
            # A stopped session does nothing, whatever its last turn left open (a call, a prompt not answered).
            return {
                **chat_activity({}, None, transcripts.main.chat.last_ts, False),
                "names": [],
            }
        detail = (phase_detail, phase_since)
        runner_ids = self.board_running_subagents(name, session)
        running_ids = set(runner_ids)
        allow_recent = uses_recent_subagents(session)
        tails, subagent_metas = self._subagents(transcripts)
        return phase_activity(
            transcripts.main.chat,
            transcripts.main.turn,
            [
                tail
                for tail in tails
                if (allow_recent and tail[0] not in self.log.board["delegates"])
                or tail[0] in running_ids
            ],
            self.board_status(name, session),
            self.log.status_since.get(name),
            time.time(),
            retry=detail if phase == "retrying" else None,
            waiting=waiting,
            typing=phase == "typing",
            typing_since=phase_since if phase == "typing" else None,
            preparing=detail if phase == "preparing" else None,
            thinking_detail=thinking_detail if phase == "model" else None,
            runner_subagents=runner_ids,
            subagent_metas=subagent_metas,
        )

    def settings(self, name: str, session: dict, *, allow_argv: bool = True) -> dict:
        session_id = session["session_id"]
        transcripts = self.transcripts.get(session_id) if session_id else None
        main = transcripts.main if transcripts is not None else None
        if (
            has_transcript_source(session)
            and main is not None
            and main.settings is not None
        ):
            settings, since = main.settings, main.settings_ts or ""
        else:
            settings = argv_settings(self.argvs.get(name, [])) if allow_argv else {}
            since = ""
        settings = dict(settings)
        for key in ("model", "effort"):
            switch = session[f"{key}_switch"]
            if switch is not None and switch["ts"] > since:
                settings[key] = switch[key]
        return settings

    def _current_transcripts(self, name):
        sid = self.log.session_ids.get(name)
        return self.transcripts.get(sid) if sid else None

    def compaction_count(self, name: str) -> int:
        transcripts = self._current_transcripts(name)
        if transcripts is None or transcripts.main is None:
            return 0
        return len(transcripts.main.chat.compactions)

    def auto_compact_ready(self, name: str) -> bool | None:
        link = self.link(name)
        return link.stop_for_compact if link is not None else None

    def context(self, name: str) -> dict | None:
        link = self.link(name)
        link_context = getattr(link, "context", None)
        if link_context is not None:
            return link_context
        transcripts = self._current_transcripts(name)
        if transcripts is None or transcripts.main is None:
            return None
        usage = transcripts.main.usage
        return usage.reported_context or claude_context(usage.last_usage)

    def _live_work(self, name, session, board, sid):
        """Project live runner work alongside runs from the caller's board snapshot."""
        return {
            "background_tasks": self.board_background_tasks(name, session),
            "movable_tools": self.board_movable_tools(name, session),
            "runs": session_runs(self, board, sid),
        }

    def _policy_status(self, name, session, mono, epoch):
        args = self, name, session, mono, epoch
        return {
            "auto_reload_status": auto_reload.status(*args),
            "auto_hibernate_status": auto_hibernate.status(*args),
            "cache_warmth": cold_cache.cache_warmth(*args),
            "cold_cache_status": cold_cache.status(*args),
            "mcp_activity": self.mcp_activity(name, session),
        }

    async def doing(self, name: str) -> dict:
        session = self.log.board["sessions"][name]
        activity, tasks, running = None, [], []
        if (
            has_transcript_source(session)
            and self.log.session_ids.get(name) is not None
        ):
            await self.read_transcripts([name], scope="current")
            session = self._same_session(name, session["id"])
            transcripts = self.transcripts[self.log.session_ids.get(name)]
            activity = self.activity(name, session)
            running = self._running(
                session, transcripts, self.board_running_subagents(name, session)
            )
            for item in running:
                row = self.log.board["delegates"].get(item["id"])
                if row is not None and row["session"] == session["id"]:
                    agent = row.get("agent") or "antigravity"
                    model = row.get("model")
                    item.update(
                        type=f"{agent} · {model}" if model else agent,
                        access=row.get("access"),
                        kind="delegate",
                    )
            tasks = await asyncio.to_thread(transcripts.tasks)
        mono, epoch = time.monotonic(), time.time()
        return {
            "activity": activity,
            "tasks": tasks,
            "subagents": running,
            **self._live_work(name, session, self.log.board, session["id"]),
            "watches": self.watchers.list(session["id"]),
            "jobs": self.processes.jobs_of(session["id"]),
            **self._policy_status(name, session, mono, epoch),
        }

    async def push_peer(
        self,
        name: str,
        text: str,
        meta: dict,
        *,
        allow_switch: bool = False,
        initial_delivery: bool = False,
    ) -> bool:
        """Wake a disconnected link and defer delivery until it can stream the whole turn."""
        from flotilla.telemetry.provider_incidents import holding
        from flotilla.usage.usage_pause import pause_of

        session = self.log.board["sessions"][name]
        if holding(self, session) or pause_of(session):
            return False
        if not SessionView(session).running_sdk or delivery_blocked(
            self, name, session["id"], allow_switch=allow_switch
        ):
            return False
        if self.link(name) is None:
            self.wake_link(name)
            return False
        should_flush = (
            session["id"] not in self.flushing_wakeups
            and cold_cache.is_urgent_push_meta(meta)
            and cold_cache.should_hold(self, name, session)
        )
        request = {"op": "peer", "text": text, "meta": meta}
        if initial_delivery:
            request["initial_delivery"] = True
        reply = await runner_call(self, session, request)
        ok = reply is not None and reply["ok"]
        if ok and should_flush:
            await cold_cache.flush_held(self, name)
        return ok

    def _session_view(
        self, name, raw, board, items, refusals, parents, shares, mono, epoch
    ):
        from flotilla.coordination.unread_alerts import unread_reply_count
        from flotilla.telemetry.provider_incidents import holding, session_view

        full = {**raw, "status": self.board_status(name, raw)}
        incident = holding(self, full)
        sid = full["id"]
        hidden = (
            "draft_ts",
            "draft_send_ts",
            "error_limits",
            "hibernated_add_dirs",
            "native_auto_compact_overrides",
            "_prev_last_clear_ts",
        )
        view = {key: value for key, value in full.items() if key not in hidden}
        board_cache = self._board_cache
        resolved_paths = board_cache["resolved_paths"] if board_cache is not None else None
        view.update(
            draft_wait_held=draft_wait.view(board, raw),
            chat_unread_count=unread_reply_count(self, name, full),
            waking=sid in self.wake_tasks,
            parent=parents.get(full["parent"]) if full.get("parent") else None,
            worktree=worktrees.current(
                board, full.get("dir"), resolved_cache=resolved_paths
            ),
            title=full.get("title"),
            isolated=bool(full.get("isolated")),
            notify_parent=bool(full.get("notify_parent")),
            flotilla_code=flotilla_code(board, full),
            reloading=name in self.reloading,
            native_auto_compact=full.get("native_auto_compact_overrides", {}).get(
                full["driver"]
            ),
        )
        switch = self.log.pending_switches.get(sid)
        action = pending_action(self, sid) or self.busy.get(name)
        if action in ("compact", "clear", "reload", "switch-agent"):
            view["lifecycle_action"] = action
        if switch and action == "switch-agent":
            view["switch_progress"] = {
                "phase": switch["phase"],
                "started": switch["started"],
                "reason": switch.get("reason"),
            }
        total = self.cached_usage(name)["total"]
        settings = self.settings(name, full)
        plan = continue_plan(board, {**full, **settings}, epoch)
        live = self.log.board["sessions"][name]
        delegates = tuple(sorted(board_cache["running_delegates"].get(sid, ())))
        return {
            **view,
            **({"provider_incident": session_view(incident)} if incident else {}),
            **settings,
            "continue_plan": plan,
            "workspaces": [
                w["id"] for w in board["workspaces"].values() if sid in w["sessions"]
            ],
            "usage": {
                **{field: total[field] for field in USAGE_SUMMARY},
                "cache_hit_rate": total.cache_hit_rate,
            },
            "attention": attention(
                name,
                view,
                items,
                refusals,
                waiting=self.waiting_permission(name, live) is not None,
            ),
            "activity": self.activity(name, live),
            "context": self.context(name),
            "compactions": self.compaction_count(name),
            **self._live_work(name, live, board, sid),
            "delegates_running": len(delegates),
            "running_subagents": self.board_session_running_subagents(
                name, live, delegates
            ),
            "weekly_share": shares.get(name),
            "auto_compact_ready": self.auto_compact_ready(name),
            **self._policy_status(name, raw, mono, epoch),
            "capabilities": self.session_capabilities(name, view),
        }

    def board(self) -> dict:
        from flotilla.lifecycle.lifecycle_policy import board_policy_index
        from flotilla.usage.usage_left import session_weekly_shares

        board, _, flotilla, _ = self.log.snapshot()
        items_by_to: dict[str, list[dict]] = {}
        refusals_by_from: dict[str, list[dict]] = {}
        for item, state in message_states(flotilla, now_ts(), board["closed_messages"]):
            if state in ("open", "overdue"):
                items_by_to.setdefault(item["to"], []).append(
                    {"to": item["to"], "state": state}
                )
            if item["kind"] == "refuse" and item["id"] not in board["seen"]:
                refusals_by_from.setdefault(item["from"], []).append(item)
        mono, epoch = time.monotonic(), time.time()
        shares = session_weekly_shares(self, board, epoch)
        parents = {row["id"]: name for name, row in board["sessions"].items()}
        self._board_cache = {
            **board_policy_index(board),
            "resolved_paths": {},
        }
        try:
            sessions = {
                name: self._session_view(
                    name,
                    raw,
                    board,
                    items_by_to.get(name, ()),
                    refusals_by_from.get(name, ()),
                    parents,
                    shares,
                    mono,
                    epoch,
                )
                for name, raw in board["sessions"].items()
            }
        finally:
            self._board_cache = None
        settings = board["settings"]
        flags = (
            "new_message_alert",
            "rtk_filter",
            "redirect_questions_to_manager",
            "redirect_approvals_to_manager",
            "cold_cache_guard",
        )
        return {
            "harness_sha": board["harness_sha"],
            "driver_models": board["driver_models"],
            "driver_capabilities": all_driver_capabilities(),
            "settings": dict(settings),
            "default_efforts": default_efforts(self.config.claude_config_dir),
            "native_spawn": settings["native_spawn"],
            **{
                key: bool(settings.get(key, True))
                for key in ("delegate_agy", "codebase_memory")
            },
            "codebase_memory_available": codebase_memory.binary_path() is not None,
            **{key: bool(settings.get(key)) for key in flags},
            "cold_cache_min_tokens": int(
                settings.get("cold_cache_min_tokens", cold_cache.DEFAULT_MIN_TOKENS)
            ),
            "cold_cache_idle_seconds": int(
                settings.get("cold_cache_idle_seconds", cold_cache.DEFAULT_IDLE_SECONDS)
            ),
            "sessions": sessions,
            "cards": list(board["cards"].values()),
            "forgotten_jobs": None
            if self.processes.latest is None
            else self.processes.latest["forgotten"],
        }

    async def name_taken(self, name: str) -> bool:
        session = self.board_view.get(name)
        if session is None:
            return False
        if (
            session.get("running")
            or name in self.busy
            or session["id"] in self.wake_tasks
            or session["id"] in self.log.pending_switches
        ):
            return True
        if is_sdk(session):
            sid = self.log.session_ids.get(name)
            if sid:
                from flotilla.lifecycle.snapshots import runner_alive_or_draining

                if await runner_alive_or_draining(
                    self.config, sid, known_pid=self.runner_pids.get(sid)
                ):
                    return True
        return False

    async def new(
        self,
        name: str,
        dir: str | None,
        prompt: str | None,
        model: str | None = None,
        effort: str | None = None,
        speaks: list[str] | None = None,
        repo: str | None = None,
        role: str | None = None,
        driver: str = "claude",
        resume_conversation: str | None = None,
        add_dirs: list[str] | None = None,
        *,
        summary: str | None = None,
        base: str | None = None,
        parent: str | None = None,
        title: str | None = None,
        isolated: bool = False,
        notify_parent: bool = False,
        forked_from: dict | None = None,
        prepare_fork: Callable[[Path], Awaitable[str]] | None = None,
        started_by: dict | None = None,
        start_request_id: str | None = None,
        workspace: str | None = None,
        imported_from: dict | None = None,
    ) -> tuple[int, str]:
        """Launch a runner and commit its session, worktree and workspace membership together."""
        from flotilla.control import START_SECONDS, Failed, Refused, summary_text
        from flotilla.drivers import DRIVERS

        if driver not in DRIVERS:
            return 2, f"refused: unknown driver {driver}; drivers: {', '.join(DRIVERS)}"
        try:
            summary = summary_text("" if summary is None else summary)
        except Refused as error:
            return 2, f"refused: {error}"
        if await self.name_taken(name):
            return 2, f"refused: the name {name} is taken"
        for other in speaks or []:
            peer_session = self.board_view.get(other)
            if peer_session is None:
                return 2, f"refused: unknown session {other} in speaks-to"
            if peer_session.get("isolated"):
                return 2, f"refused: cannot add graph pair for isolated session {other}"
        if base is not None and not repo:
            return 2, "refused: base requires a Git repository"
        stable_id = uuid.uuid4().hex
        managed = None
        folder = Path(dir) if dir else self.config.home / "sessions" / name
        preserve_dir = bool(repo and dir and folder.is_dir())
        try:
            if repo:
                managed = await worktrees.create(
                    self,
                    name,
                    repo,
                    stable_id,
                    base=base,
                    parent=parent,
                    kind="child" if parent is not None else "session",
                    folder=Path(dir) if dir else None,
                )
                folder = Path(managed["path"])
            else:
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                except OSError as error:
                    return 2, f"refused: cannot create {folder}: {error}"
        except worktrees.WorktreeError as error:
            return 2, f"refused: {error}"
        contract_file = self.config.state / "prompts" / f"{name}.md"
        verify_start = (
            managed is not None or started_by is not None or imported_from is not None
        )
        should_rollback = verify_start or forked_from is not None
        previous_contract = (
            contract_file.read_bytes()
            if should_rollback and contract_file.is_file()
            else None
        )
        rollback_files: list[tuple[Path, bytes | None]] = []
        added_edges: list[list] = []
        previous_creator_pair = None
        updated_creator_pair = None
        launched = False
        try:
            if prepare_fork is not None:
                resume_conversation = await prepare_fork(folder)
            role = session_role(name, role)
            if speaks:
                sessions = {
                    **self.log.board["sessions"],
                    name: {"role": role, "isolated": bool(isolated)},
                }
                previous_edges = (
                    load_edges(self.config.home, write=started_by is None)
                    if should_rollback
                    else []
                )
                if started_by is None:
                    add_speaks_to(self.config.home, name, speaks, sessions)
                    if should_rollback:
                        updated_edges = load_edges(self.config.home)
                else:
                    creator = self.log.name_of(started_by["session_id"])
                    assert creator is not None
                    updated_edges = manager_start_pairs(
                        previous_edges, name, creator, speaks, sessions
                    )
                    save_edges(self.config.home, updated_edges)
                    updated_creator_pair = next(
                        edge for edge in updated_edges if is_pair(edge, creator, name)
                    )
                if should_rollback:
                    previous_pairs = {
                        tuple(sorted(edge[:2])): edge for edge in previous_edges
                    }
                    if updated_creator_pair is not None:
                        previous_creator_pair = previous_pairs.get(
                            tuple(sorted(updated_creator_pair[:2]))
                        )
                    added_edges = [
                        edge
                        for edge in updated_edges
                        if name in edge[:2]
                        and tuple(sorted(edge[:2])) not in previous_pairs
                    ]
            from flotilla.control import launch, runner_command, write_prompt

            write_prompt(self, name, {"role": role, "dir": str(folder)})
            if should_rollback:
                rollback_files.append((contract_file, previous_contract))
            session_id = resume_conversation or str(uuid.uuid4())

            if (
                resume_conversation
                and forked_from is None
                and (payload := DRIVERS[driver].resume_metadata(session_id, model))
                is not None
            ):
                acp_meta = self.config.state / driver / f"{session_id}.json"
                acp_meta.parent.mkdir(parents=True, exist_ok=True)
                previous = acp_meta.read_bytes() if acp_meta.is_file() else None
                atomic_write(acp_meta, json.dumps(payload), strict_cleanup=True)
                if should_rollback or previous is None:
                    rollback_files.append((acp_meta, previous))
            command = runner_command(
                driver,
                session_id,
                resume_conversation is not None,
                model,
                effort,
                contract_file,
                role,
                add_dirs,
            )
            await launch(
                self,
                session_id,
                name,
                {"id": stable_id, "driver": driver, "dir": str(folder)},
                str(folder),
                command,
                prompt,
                managed=managed,
            )
            if verify_start:
                await self.await_worktree_runner(
                    name,
                    session_id,
                    timeout=START_SECONDS if imported_from is not None else 30,
                )
            launched = True
        except Refused as error:
            return 2, f"refused: {error}"
        except Failed as error:
            return 1, str(error)
        except (OSError, worktrees.WorktreeError) as error:
            if not should_rollback and isinstance(error, OSError):
                raise
            return 1, f"could not start {name}: {error}"
        finally:
            if not launched:
                for path, previous in reversed(rollback_files):
                    if previous is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(previous)
                if added_edges or previous_creator_pair is not None:
                    edges = [
                        edge
                        for edge in load_edges(self.config.home)
                        if edge not in added_edges
                    ]
                    if (
                        previous_creator_pair is not None
                        and updated_creator_pair in edges
                    ):
                        edges[edges.index(updated_creator_pair)] = previous_creator_pair
                    save_edges(self.config.home, edges)
                if managed:
                    await worktrees.rollback(managed, preserve_dir=preserve_dir)
        new_event: dict = {
            "type": "session_new",
            "name": name,
            "agent": driver,
            "dir": str(folder),
            "session_id": session_id,
            "id": stable_id,
            "role": role,
            "repo": managed["repo"] if managed else repo,
            "branch": managed["branch"] if managed else None,
            "kind": "sdk",
            "driver": driver,
        }
        if parent is not None or title is not None or isolated or notify_parent:
            new_event.update(
                parent=parent,
                title=title,
                isolated=bool(isolated),
                notify_parent=bool(notify_parent),
            )
        optional = {
            "forked_from": forked_from,
            "imported_from": imported_from,
            "started_by": started_by,
            "start_request_id": start_request_id,
        }
        new_event.update(
            (key, value) for key, value in optional.items() if value is not None
        )
        events = [worktrees.created(managed), new_event] if managed else [new_event]
        if summary:
            events.append(
                {"type": "session_summary", "session": stable_id, "text": summary}
            )
        if workspace is not None:
            members = self.log.board["workspaces"][workspace]["sessions"]
            events.append(
                {
                    "type": "workspace_update",
                    "id": workspace,
                    "sessions": [*members, stable_id],
                }
            )
        self.log.append_many(events)
        return 0, f"started {name} ({driver}, SDK) in {folder}"

    async def await_worktree_runner(
        self, name: str, session_id: str, *, timeout: float = 30
    ) -> None:
        """Wait for driver startup before committing a checked launch."""
        from flotilla.lifecycle.snapshots import stop_runner_process
        from flotilla.sdk import call, socket_path

        path = socket_path(self.config, session_id)
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                rpid = await asyncio.to_thread(
                    live_runner_pid,
                    self.config,
                    session_id,
                    known_pid=self.runner_pids.get(session_id),
                )
                if rpid is None:
                    raise worktrees.WorktreeError(f"runner startup failed for {name}")
                response = await call(path, {"op": "startup_status"}, seconds=0.25)
                ok = response.get("ok") if response is not None else None
                if ok:
                    return
                if ok is False:
                    raise worktrees.WorktreeError(f"runner startup failed for {name}")
                await asyncio.sleep(0.05)
            raise worktrees.WorktreeError(f"runner startup timed out for {name}")
        except (worktrees.WorktreeError, asyncio.CancelledError):
            await stop_runner_process(self, session_id)
            raise

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        line = await reader.readline()
        if not line:
            writer.close()
            return
        try:
            request = json.loads(line)
            op = request["op"]
        except (ValueError, TypeError, KeyError, RecursionError):
            request, op = None, None
        if op == "sdk_tool":
            from flotilla.coordination.tool_ops import (
                call_sdk_tool,
            )  # tool_ops imports this module.

            code, message = await call_sdk_tool(self, request)
        elif op == "guardrail_check":
            from flotilla.safety.guardrails import handle_check

            code, message = await handle_check(self, request)
        elif op == "chat" and request.get("follow"):
            await self.follow_chat(request, reader, writer)
            return
        elif op in CLI_OPS:
            from flotilla.control import cli_request  # control imports this module.

            code, message = await cli_request(self, request)
        elif op == "new" or (isinstance(op, str) and op in SOCKET_OPS):
            async with self.lock:
                if op == "new":
                    code, message = await self.new(
                        request["name"],
                        request["dir"],
                        request["prompt"],
                        speaks=request.get("speaks_to"),
                        **_optional(
                            request, "model effort repo role driver summary base"
                        ),
                    )
                else:
                    code, message = await SOCKET_OPS[op](self, request)
        else:
            code, message = 2, f"unknown request {op!r}" if request else "not a request"
        await _reply(writer, code, message)
        writer.close()

    async def follow_chat(
        self, request: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        from flotilla import control  # control imports this module.

        eof_task: asyncio.Task | None = None
        try:
            try:
                name = request["name"]
                last = control.validate_chat_last(request.get("last", 20))
                _, raw_items, _, _, _ = await control.chat_items(self, name)
            except (KeyError, TypeError):
                await _reply(writer, 2, "refused: invalid chat request")
                return
            except control.Refused as refusal:
                await _reply(writer, 2, f"refused: {refusal}")
                return

            session_id = self.log.session_ids.get(name)
            seen_raw_count = len(raw_items)
            initial = control.displayable_chat_items(self, raw_items, last)
            await _reply(writer, 0, control.format_chat_items(initial))

            eof_task = asyncio.create_task(reader.read(1))
            while True:
                done, _ = await asyncio.wait({eof_task}, timeout=FOLLOW_SECONDS)
                if eof_task in done:
                    if not eof_task.result():
                        break
                    eof_task = asyncio.create_task(reader.read(1))
                    continue

                try:
                    _, raw_items, _, _, _ = await control.chat_items(self, name)
                except control.Unknown as unknown:
                    await _reply(writer, 2, f"refused: {unknown}")
                    break

                current_session_id = self.log.session_ids.get(name)
                switched = current_session_id != session_id
                if switched:
                    session_id = current_session_id
                    seen_raw_count = 0
                new_raw = raw_items[seen_raw_count:]
                seen_raw_count = len(raw_items)
                new_displayable = control.displayable_chat_items(self, new_raw)
                parts = ["--- new conversation ---"] if switched else []
                if new_displayable:
                    parts.append(control.format_chat_items(new_displayable))
                if parts:
                    await _reply(writer, 0, "\n".join(parts))
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            if eof_task is not None and not eof_task.done():
                eof_task.cancel()
            writer.close()


async def _reply(writer, code, message):
    await write_frame(writer, {"code": code, "message": message})


def uses_recent_subagents(session: dict) -> bool:
    view = SessionView(session)
    return view.driver is None or view.supports("recent_subagents")


def all_driver_capabilities() -> dict[str, dict[str, bool]]:
    from flotilla.drivers import DRIVERS

    return {name: cls.capabilities() for name, cls in DRIVERS.items()}


# Serve's own settings, which sessions must not get: its address, port, auth secrets, proxy/public-URL settings, and Telegram token/API.
SERVE_ONLY_ENV = (
    "FLOTILLA_GUARDRAILS",
    "FLOTILLA_NATIVE_SPAWN",
    "FLOTILLA_NATIVE_AUTO_COMPACT",
    codebase_memory.ENV_VAR,
    "FLOTILLA_RTK_FILTER",
    "FLOTILLA_RUNNER_PID",
    "FLOTILLA_RTK_SHIM",
    "FLOTILLA_BIND",
    "FLOTILLA_PORT",
    "FLOTILLA_TELEGRAM_TOKEN",
    "FLOTILLA_TELEGRAM_API",
    "FLOTILLA_TELEGRAM_CHAT_ID",
    "FLOTILLA_PUBLIC_URL",
    "FLOTILLA_FORWARDED_ALLOW_IPS",
    "FLOTILLA_AUTH_MODE",
    "FLOTILLA_AUTH_DISABLED",
    "FLOTILLA_AUTH_METADATA_URL",
    "FLOTILLA_AUTH_CLIENT_ID",
    "FLOTILLA_AUTH_CLIENT_SECRET",
    "FLOTILLA_AUTH_COOKIE_SECRET",
    "FLOTILLA_AUTH_SCOPES",
    "FLOTILLA_AUTH_ALLOWED_USERS",
    "FLOTILLA_AUTH_ALLOWED_GROUPS",
    "FLOTILLA_AUTH_HTTPS_ONLY",
    "FLOTILLA_AUTH_EXPIRES_SEC",
    "FLOTILLA_AUTH_PROXY_USER_HEADER",
    "FLOTILLA_AUTH_PROXY_GROUPS_HEADER",
    "FLOTILLA_AUTH_PROXY_LOGOUT_URL",
)


def runner_env(
    board: dict,
    name: str,
    stable_id: str,
    driver: str,
    session: dict,
    *,
    managed: dict | None = None,
) -> dict[str, str]:
    """Supply the launch-time policy even before serve can subscribe."""
    env = {**session_env(), "FLOTILLA_NAME": name, "FLOTILLA_ID": stable_id}
    env.update(
        worktrees.environment(managed or worktrees.current(board, session.get("dir")))
    )
    current = board["sessions"].get(name, session)
    if current.get("id") != stable_id:
        current = session
    from flotilla.safety import guardrails

    env["FLOTILLA_GUARDRAILS"] = guardrails.effective_mode(board, current)
    if codebase_memory.effective_enabled(board, current):
        env[codebase_memory.ENV_VAR] = "1"
    if rtk.effective_rtk(board, current):
        env["PATH"] = os.pathsep.join([str(REPO / "bin" / "rtk"), env["PATH"]])
        env["FLOTILLA_RTK_FILTER"] = "1"
    capabilities = driver_capabilities(driver)
    if capabilities.get("native_spawn"):
        env["FLOTILLA_NATIVE_SPAWN"] = native_spawn.effective_mode(board, session)
    if capabilities.get("native_auto_compact"):
        policy = current.get("native_auto_compact_overrides", {}).get(driver)
        if policy is None:
            policy = board["native_auto_compact"].get(driver)
        if policy is not None and policy["mode"] != "default":
            env["FLOTILLA_NATIVE_AUTO_COMPACT"] = json.dumps(policy)
    return env


CLAUDE_KEEP_ENV = frozenset(
    {
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    }
)


def session_env() -> dict[str, str]:
    """Drop serve-only settings and the virtualenv, and put the repo's bin first."""
    env = dict(os.environ)
    venv = env.pop("VIRTUAL_ENV", None)
    excluded = {*SERVE_ONLY_ENV, *worktrees.ENV_FIELDS, "FLOTILLA_WORKTREES_DIR"}
    for key in list(env):
        if (
            key in excluded
            or key.startswith(("UV", "FLOTILLA_AUTH_"))
            or (key.startswith("CLAUDE") and key not in CLAUDE_KEEP_ENV)
        ):
            del env[key]
    parts = env.get("PATH", "").split(os.pathsep)
    excluded_paths = {os.path.normpath(REPO / "bin" / "rtk")}
    if venv:
        excluded_paths.add(os.path.normpath(os.path.join(venv, "bin")))
    parts = [part for part in parts if os.path.normpath(part) not in excluded_paths]
    env["PATH"] = os.pathsep.join([str(REPO / "bin"), *parts])
    return env
