"""Regression checks for the in-process test harness's global-state isolation."""

import logging

from flotilla import R
from inproc_fixtures import InprocFlotilla


def test_inproc_server_restores_registry_and_logs_to_its_own_directory(tmp_path):
    """D6: each start owns its access log and restores the preceding registry and logger state."""
    logger = logging.getLogger("flotilla.access")
    previous_registry = (R.settings, R.flotilla)
    previous_logging = (list(logger.handlers), logger.level, logger.propagate)
    handler = logging.FileHandler(tmp_path / "previous.log")
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    logger.propagate = True
    expected_logging = (list(logger.handlers), logger.level, logger.propagate)
    first = InprocFlotilla()
    second = InprocFlotilla()
    try:
        for instance in (first, first, second):
            instance.start_server()
            assert R.settings is not previous_registry[0]
            assert R.flotilla is not previous_registry[1]
            path = instance.state / "access.log"
            count = path.read_text().count("GET /") if path.exists() else 0
            assert instance.http("/")[0] == 200
            assert path.exists()
            assert path.read_text().count("GET /") == count + 1
            owned_handlers = list(logger.handlers)
            assert handler not in owned_handlers
            instance.stop_server()
            assert R.settings is previous_registry[0]
            assert R.flotilla is previous_registry[1]
            assert (list(logger.handlers), logger.level, logger.propagate) == expected_logging
            assert all(item.stream is None for item in owned_handlers)
            assert handler.stream is not None
        assert (first.state / "access.log").read_text().count("GET /") == 2
        assert (second.state / "access.log").read_text().count("GET /") == 1
    finally:
        first.cleanup()
        second.cleanup()
        R.settings, R.flotilla = previous_registry
        logger.handlers, logger.level, logger.propagate = previous_logging
        handler.close()
