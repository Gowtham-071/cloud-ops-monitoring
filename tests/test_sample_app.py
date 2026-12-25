import pytest
from conftest import ROOT

SOURCE = ROOT / "services" / "sample_app" / "app.py"
HOOKS = ["/simulate-error", "/simulate-latency", "/simulate-crash"]


@pytest.mark.parametrize("path", HOOKS)
def test_fault_hooks_are_off_by_default(load_service, monkeypatch, path):
    monkeypatch.delenv("ENABLE_FAULT_HOOKS", raising=False)
    client = load_service(SOURCE).app.test_client()
    assert client.post(path).status_code == 404


@pytest.mark.parametrize("path", HOOKS)
def test_fault_hooks_reject_get(load_service, monkeypatch, path):
    monkeypatch.setenv("ENABLE_FAULT_HOOKS", "true")
    client = load_service(SOURCE).app.test_client()
    assert client.get(path).status_code == 405


def test_error_hook_makes_work_fail_when_enabled(load_service, monkeypatch):
    monkeypatch.setenv("ENABLE_FAULT_HOOKS", "true")
    client = load_service(SOURCE).app.test_client()
    assert client.get("/work").status_code == 200
    assert client.post("/simulate-error").status_code == 200
    assert client.get("/work").status_code == 500
