"""Run daily board audits and publish their private, durable reports."""

import asyncio
import json
import logging
import re
import secrets
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from flotilla.drivers import DEFAULT_DRIVER, DRIVERS
from flotilla.infra import client_errors
from flotilla.infra.jsonl import file_records, records
from flotilla.infra.persistence import atomic_write
from flotilla.lifecycle.transcripts import delegate_files
from flotilla.telemetry import daily_retro
from flotilla.usage.usage import subagent_files

logger = logging.getLogger(__name__)
REPORT_ID = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{12}-[a-f0-9]{12}")


def _records(config, conversations, owner):
    """Stream each conversation and its subagents through the original driver."""
    paths = []
    for conversation, driver in conversations:
        provider = DRIVERS.get(driver or DEFAULT_DRIVER)
        if provider is None:
            continue
        with suppress(OSError):
            path = provider.main_transcript_path(
                config.claude_home, conversation, config.state
            )
            if path is not None:
                paths.append(path)
                paths.extend(child for _, child in subagent_files(path))
    with suppress(OSError):
        paths.extend(path for _, path in delegate_files(config.state, owner))
    for index, path in enumerate(dict.fromkeys(paths)):
        if index:
            yield {"type": "retro_boundary"}
        with suppress(OSError):
            yield from file_records(path, native=True)


def _collect(state, board, events, transcripts, now, hours):
    """Count in-window UI reports on the same worker as transcript collection."""
    board["client_errors"] = 0
    with suppress(OSError, UnicodeError):
        board["client_errors"] = sum(
            1
            for entry in records(client_errors.lines(state), native=True)
            if (at := daily_retro._timestamp(entry.get("ts"))) is not None
            and now - hours * 3600 <= at <= now
        )
    return daily_retro.collect(board, events, transcripts, now=now, hours=hours)


def _evidence(report):
    """Fit whole ranked observations in the delegate budget, keeping run diagnoses."""
    summary = {k: v for k, v in report["summary"].items() if k != "tools"}
    evidence = {"summary": summary, "sessions": {}, "findings": []}
    sessions = evidence["sessions"]
    for name, row in report["sessions"].items():
        sessions[name] = {
            key: row[key]
            for key in (
                "driver",
                "steps",
                "tokens",
                "uncached_tokens",
                "cache_bust_tokens",
                "cold_wake_tokens",
                "failed_tools",
                "cost_usd",
            )
        }
        if failures := row.get("run_failures"):
            sessions[name]["run_failures"] = failures[:3]
            sessions[name]["omitted_run_failures"] = max(0, len(failures) - 3)
        if len(json.dumps(sessions)) > 2000:
            del sessions[name]
            break
    findings = report["findings"]
    for item in findings:
        facts = item["evidence"]
        evidence["findings"].append(
            {
                **item,
                "evidence": {
                    **facts,
                    "contributors": facts["contributors"][:3],
                    "omitted_contributors": max(0, len(facts["contributors"]) - 3),
                },
            }
        )
        if len(json.dumps(evidence, separators=(",", ":"))) > 7650:
            evidence["findings"].pop()
            break
    evidence["omitted_sessions"] = len(report["sessions"]) - len(sessions)
    evidence["omitted_findings"] = len(findings) - len(evidence["findings"])
    return json.dumps(evidence, separators=(",", ":"))


async def _prioritize(report, settings):
    """Ask one read-only delegate for priorities without a session or board socket."""
    driver = settings["retro_driver"] or DEFAULT_DRIVER
    model = settings["retro_model"] or settings["delegate_models"].get(driver)
    prompt = (
        "Prioritize 3 to 5 concrete actions for tomorrow. Cite measured evidence "
        "for each short Markdown bullet. Use only this audit. "
        "Skip isolated failed tests. Do not use tools, inspect files or include links.\n"
        + _evidence(report)
    )
    with TemporaryDirectory(prefix="retro-") as directory:
        root = Path(directory)
        client = DRIVERS[driver].delegate_client(
            emit=lambda event: None,
            transcript_path=root / "answer.jsonl",
            serve_socket=root / "unconnected.sock",
            run_id="retro",
            role="worker",
            cwd=directory,
            access="read",
            model=model,
            system_prompt="Summarize only the supplied aggregate metrics.",
        )
        async with asyncio.timeout(65):
            result = await client.run_turn(prompt, 60)
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if result["status"] == "done":
            answer = (result.get("answer") or "").strip()
            if 0 < len(answer) <= 2000 and not re.search(
                r"PRIVATE_|\b(?:sk-|ghp_|github_pat_|xox[a-z]-)|bearer\s|://|@|(?:api[_-]?key|token|secret|password|passwd)\s*=|\b(?:\d{1,3}\.){3}\d{1,3}\b|\b(?=[A-Za-z0-9]{32,}\b)(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9]{32,}\b",
                answer,
                re.IGNORECASE,
            ):
                return answer
    return None


class RetroService:
    """Serialize manual and scheduled audits for one serve process."""

    def __init__(self, server):
        """Keep report files and the daily slot local to this board."""
        self.server = server
        self.folder = server.config.state / "retro"
        self.telegram = None
        self.lock = asyncio.Lock()
        self.last_day = None

    def read(self, report_id: str) -> dict | None:
        """Read a completed report, ignoring partial or corrupt entries."""
        if REPORT_ID.fullmatch(report_id):
            path = self.folder / f"{report_id}.json"
            with suppress(OSError, ValueError, TypeError, RecursionError):
                if not path.is_symlink():
                    report = json.loads(path.read_text(encoding="utf-8"))
                    if (
                        isinstance(report, dict)
                        and report.get("id") == report_id
                        and {
                            "hours",
                            "created_at",
                            "scheduled",
                            "summary",
                            "synthesized",
                            "markdown",
                        }
                        <= report.keys()
                    ):
                        datetime.fromisoformat(report["created_at"])
                        return report
        return None

    def history(self, day: str = "") -> list[dict]:
        """Return metadata for all published reports, newest first."""
        entries = [
            {
                key: report[key]
                for key in (
                    "id",
                    "created_at",
                    "hours",
                    "scheduled",
                    "synthesized",
                    "summary",
                )
            }
            for path in self.folder.glob(f"{day}*.json")
            if (report := self.read(path.stem))
        ]

        return sorted(
            entries,
            key=lambda row: datetime.fromisoformat(row["created_at"]).timestamp(),
            reverse=True,
        )

    def _save(self, report):
        """Publish the JSON index entry only after the Markdown is ready."""
        self.folder.mkdir(mode=0o700, exist_ok=True)
        path = self.folder / report["id"]
        atomic_write(path.with_suffix(".md"), report["markdown"], mode=0o600)
        atomic_write(
            path.with_suffix(".json"), json.dumps(report, allow_nan=False), mode=0o600
        )

    def _notify(self, report):
        """Queue only board totals for the linked, unmuted Telegram chat."""
        bot = self.telegram
        if (
            not bot
            or not bot.enabled
            or not (linked := bot.state["linked"])
            or bot.muted_until()
        ):
            return
        summary = report["summary"]
        text = (
            f"Daily retro ({report['hours']}h)\n"
            f"{summary['sessions']} sessions, {len(report['findings'])} findings. "
            f"{summary['command_loops']} command loops, {summary['cold_wakes']} cold wakes, "
            f"{summary['failed_runs']} failed runs. See Other > Retro."
        )
        bot.enqueue("sendMessage", {"chat_id": linked["chat_id"], "text": text})

    async def run(self, hours=None, *, scheduled=False, now=None):
        """Freeze board indexes before streaming transcripts on a worker thread."""
        async with self.lock:
            now = now or datetime.now().astimezone()
            log = self.server.log
            settings = log.board["settings"].copy()
            day = now.date().isoformat()
            if scheduled:
                if (
                    not settings["retro_enabled"]
                    or now.strftime("%H:%M") < settings["retro_time"]
                    or self.last_day == day
                ):
                    return None
                if any(
                    row["scheduled"]
                    for row in await asyncio.to_thread(self.history, day)
                ):
                    self.last_day = day
                    return None
            hours = settings["retro_hours"] if hours is None else hours
            board = {
                key: {name: row.copy() for name, row in log.board[key].items()}
                for key in ("sessions", "runs")
            }
            transcripts = {
                name: _records(
                    self.server.config,
                    [
                        (cid, log.conversation_drivers.get(cid, session["driver"]))
                        for cid in log.conversations.get(name, ())
                    ],
                    session["id"],
                )
                for name, session in board["sessions"].items()
            }
            report = await asyncio.to_thread(
                _collect,
                self.server.config.state,
                board,
                tuple(log.events),
                transcripts,
                now=now.timestamp(),
                hours=hours,
            )
            report.update(
                id=f"{now:%Y-%m-%d-%H%M%S%f}-{secrets.token_hex(6)}",
                created_at=now.isoformat(),
                hours=hours,
                scheduled=scheduled,
                synthesized=False,
            )
            if settings["retro_synthesis"]:
                try:
                    if text := await _prioritize(report, settings):
                        report["markdown"] += f"\n\n## Suggested priorities\n\n{text}\n"
                        report["synthesized"] = True
                except Exception:  # noqa: BLE001 - driver errors must not lose the report
                    logger.warning(
                        "Retro synthesis unavailable, keeping deterministic report"
                    )
            await asyncio.to_thread(self._save, report)
            if scheduled:
                self.last_day = day
            if settings["retro_telegram"]:
                try:
                    self._notify(report)
                except Exception:  # noqa: BLE001 - optional delivery must not fail the run
                    logger.warning("Unable to queue retro summary")
            return report

    async def tick(self, now: datetime):
        """Check today's local slot without queueing work while disabled."""
        if self.server.log.board["settings"]["retro_enabled"]:
            await self.run(scheduled=True, now=now)

    async def schedule(self):
        """Retry an unsuccessful daily run on the next minute."""
        while True:
            try:
                await self.tick(datetime.now().astimezone())
            except Exception:
                logger.exception("Daily retro failed")
            await asyncio.sleep(60)
