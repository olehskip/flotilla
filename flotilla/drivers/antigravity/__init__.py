"""The Antigravity driver: one Antigravity session over `agy acp` stdio JSON-RPC."""

import sqlite3 as sqlite3
import time as time

from flotilla.coordination.alerts import (
    resolve_permission_choice as _resolve_permission_choice,  # noqa: F401 - public alias
)
from flotilla.drivers.base import DriverError as DriverError
from flotilla.infra.timing import seconds as seconds

from . import background as delegate  # noqa: F401 - compatibility for wake prompts
from .acp import AcpResponseError as AcpResponseError
from .acp import _AcpTransport as _AcpTransport
from .acp import acp_tool_result as acp_tool_result
from .acp import extract_warning_error as extract_warning_error
from .background import COMMAND_FINISHED_WAKE_PROMPT as COMMAND_FINISHED_WAKE_PROMPT
from .background import EMPTY_ANSWER_WAKE_PROMPT as EMPTY_ANSWER_WAKE_PROMPT
from .background import OOB_WAKE_PROMPT as OOB_WAKE_PROMPT
from .background import SUBAGENT_WAKE_PROMPT as SUBAGENT_WAKE_PROMPT
from .background import _child_wait_prompt as _child_wait_prompt
from .driver import AcpDelegateClient as AcpDelegateClient
from .driver import AntigravityDriver as AntigravityDriver
from .permissions import _format_permission_question as _format_permission_question
from .permissions import _normalize_permission_options as _normalize_permission_options
from .subagents import _has_live_command_child_sync as _has_live_command_child_sync
from .subagents import format_agy_subagent_label as format_agy_subagent_label
from .subagents import parse_agy_task_details as parse_agy_task_details
from .transcripts import AgySubagentTranscript as AgySubagentTranscript
from .transcripts import AntigravityTranscripts as AntigravityTranscripts
from .transcripts import backfill_history as backfill_history
from .transcripts import parse_agy_system_message as parse_agy_system_message
from .usage import QUOTA_MAX_SECONDS as QUOTA_MAX_SECONDS
from .usage import agy_quota_rate_limit as agy_quota_rate_limit
from .usage import agy_rate_limit_events as agy_rate_limit_events
from .usage import probe_agy_usage as probe_agy_usage
from .usage import quota_duration_seconds as quota_duration_seconds

# Read these through the package so runtime overrides reach every driver component.
CLOSE_TIMEOUT = 2.0
STOP_TIMEOUT = 3.0
USAGE_TIMEOUT = seconds("FLOTILLA_AGY_USAGE_TIMEOUT", 15)
IDLE_FLUSH_SECONDS = seconds("FLOTILLA_AGY_IDLE_FLUSH_SECONDS", 2)
DB_POLL_SECONDS = seconds("FLOTILLA_AGY_DB_POLL_SECONDS", 2)
PARK_SETTLE_SECONDS = seconds("FLOTILLA_AGY_PARK_SETTLE_SECONDS", 0.5)

STUCK_STEP_SECONDS = seconds("FLOTILLA_AGY_STUCK_STEP_SECONDS", 120)
CHILD_WAIT_SECONDS = seconds("FLOTILLA_AGY_CHILD_WAIT_SECONDS", 600)
USAGE_POLL_INTERVAL = seconds("FLOTILLA_AGY_USAGE_INTERVAL", 600)
