from __future__ import annotations
from pathlib import Path
import pytest


# Don't collect integration tests unless explicitly targeted
# They need TEST_MODE=live or recordings to exist
def pytest_collection_modifyitems(config, items):
    """Skip integration tests unless explicitly run."""
    import os
    if os.environ.get("RUN_INTEGRATION"):
        return
    skip = pytest.mark.skip(reason="set RUN_INTEGRATION=1 to run")
    for item in items:
        if "integration" in str(item.fspath):
            item.add_marker(skip)
