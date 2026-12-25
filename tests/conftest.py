import importlib.util
from pathlib import Path

import pytest
from prometheus_client import REGISTRY

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def load_service():
    """Import a service script as a fresh module, so state never leaks between tests."""
    before = set(REGISTRY._collector_to_names)

    def _load(path: Path):
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    yield _load
    for collector in set(REGISTRY._collector_to_names) - before:
        REGISTRY.unregister(collector)
