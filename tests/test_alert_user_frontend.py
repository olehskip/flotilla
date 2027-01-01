"""Legacy module loader shared by the remaining Node tests."""

import shutil

import pytest
from conftest import REPO
from test_sessions_table import NODE_PREAMBLE, TS_DIR

# The preamble of test_sessions_table, with the build-time global that the deploy provider reads (vite defines it
# at build time; the node run has no build) given a stub value.
PREAMBLE = NODE_PREAMBLE.replace(
    "window: fakeProxy,", '__FLOTILLA_VERSION__: { build: "test", commit: "test" }, window: fakeProxy,', 1)

FRONTEND = REPO / "frontend"
NOTIFY = FRONTEND / "src" / "entities" / "notify"
HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
needs_node = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
