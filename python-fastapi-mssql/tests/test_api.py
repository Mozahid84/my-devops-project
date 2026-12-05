"""Pytest configuration"""
import os
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.ansible_runner import AnsibleRunner


@pytest.fixture
def client():
    """Create test client"""
    return TestClient(app)


def test_root_endpoint(client):
    """Test root endpoint"""
    response = client.get("/")
    assert response.status_code == 200
    assert "service" in response.json()


def test_api_root_endpoint(client):
    """Test API root endpoint"""
    response = client.get("/api/v1/")
    assert response.status_code == 200
    assert "version" in response.json()


def test_health_check(client):
    """Test health check endpoint"""
    response = client.get("/api/v1/health/check")
    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_deployment_status(client):
    """Test deployment status endpoint"""
    response = client.get("/api/v1/deploy/status")
    assert response.status_code == 200
    data = response.json()
    assert "status" in data
    assert "mssql_version" in data


def test_ansible_runner_uses_python_scripts_path(monkeypatch):
    """The runner should prefer the conda Scripts directory when the executable is not on PATH."""
    runner = AnsibleRunner()
    monkeypatch.setattr("app.ansible_runner.shutil.which", lambda name: None)
    monkeypatch.setattr(os, "environ", {"PATH": ""})
    monkeypatch.setattr("app.ansible_runner.sys.prefix", "C:/temp/env")
    # Also isolate the "next to the running python" lookup: on a Linux venv
    # (VM1) a real ansible-playbook sits beside sys.executable, so without
    # this the runner (correctly) finds it and the test failed there.
    monkeypatch.setattr("app.ansible_runner.sys.executable", "C:/temp/env/python")

    command = runner._resolve_command()

    assert command == "ansible-playbook"

def test_rewind_plan_endpoint(client):
    """GET-only, no side effects, safe to call in CI."""
    response = client.get("/api/v1/deploy/rewind-plan")
    assert response.status_code == 200
    data = response.json()
    assert "teardown" in data and "rewind" in data and "reset-baseline" in data


def test_deploy_rewind_sequence_stops_on_teardown_failure(monkeypatch):
    """Rewind must not attempt site.yml if teardown itself fails."""
    from app.deployer import AnsibleMssqlDeployer, SequenceStepError

    deployer = AnsibleMssqlDeployer()
    calls = []

    def fake_run_playbook(playbook_name, tags=None, limit=None, extra_vars=None, skip_tags=None):
        calls.append(playbook_name)
        return {"success": False, "playbook": playbook_name, "stdout": "", "stderr": "boom"}

    monkeypatch.setattr(deployer.ansible, "run_playbook", fake_run_playbook)

    try:
        deployer._run_rewind_sequence()
        assert False, "expected SequenceStepError"
    except SequenceStepError:
        pass

    assert calls == ["teardown.yml"]


def test_deploy_reset_baseline_sequence_stops_on_teardown_failure(monkeypatch):
    """reset-baseline must not attempt uninstall if teardown itself fails --
    same shape as the rewind test above."""
    from app.deployer import AnsibleMssqlDeployer, SequenceStepError

    deployer = AnsibleMssqlDeployer()
    calls = []

    def fake_run_playbook(playbook_name, tags=None, limit=None, extra_vars=None, skip_tags=None):
        calls.append(playbook_name)
        return {"success": False, "playbook": playbook_name, "stdout": "", "stderr": "boom"}

    monkeypatch.setattr(deployer.ansible, "run_playbook", fake_run_playbook)

    try:
        deployer._run_reset_baseline_sequence()
        assert False, "expected SequenceStepError"
    except SequenceStepError:
        pass

    assert calls == ["teardown.yml"]


def test_nonzero_playbook_exit_marks_task_failed(monkeypatch):
    """run_playbook returns normally on rc!=0; the task must still end up 'failed', not 'success'."""
    from app.deployer import AnsibleMssqlDeployer

    deployer = AnsibleMssqlDeployer()
    monkeypatch.setattr(deployer.ansible, "run_playbook", lambda *a, **k: {
        "success": False, "return_code": 2, "playbook": "site.yml",
        "stdout": "TASK [x]\nfatal: [vm1]: FAILED! => {\"msg\": \"boom\"}\n"})
    task_id = deployer.start_task("install")
    deployer.deploy_install(task_id)
    task = deployer.get_history()[0]
    assert task["status"] == "failed"
    assert "rc=2" in task["error"] and "boom" in task["error"]


def test_passwords_are_masked_in_run_results(monkeypatch, tmp_path):
    import subprocess

    runner = AnsibleRunner()
    runner.playbook_dir = tmp_path
    (tmp_path / "site.yml").write_text("---\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, stdout="cmd: sqlcmd -U sa -P 'S3cret!x'", stderr=""))
    result = runner.run_playbook("site.yml", extra_vars={"sa_password": "S3cret!x", "mssql_port": 1433})
    assert "S3cret!x" not in result["command"] + result["stdout"]
    assert "1433" in result["command"]


def test_runner_finds_ansible_next_to_python_without_venv_on_path(monkeypatch, tmp_path):
    """uvicorn started as .venv/bin/uvicorn (venv not activated) must still find ansible-playbook."""
    (tmp_path / "ansible-playbook").write_text("")
    monkeypatch.setattr("app.ansible_runner.shutil.which", lambda name: None)
    monkeypatch.setattr("app.ansible_runner.sys.executable", str(tmp_path / "python"))
    assert AnsibleRunner()._resolve_command() == str(tmp_path / "ansible-playbook")


def test_latest_logs_can_read_ansible_log(client):
    assert client.get("/api/v1/logs/latest", params={"source": "nope"}).status_code == 400
    assert client.get("/api/v1/logs/latest", params={"source": "ansible", "lines": 5}).status_code == 200


def test_any_mutating_task_is_refused_while_another_runs():
    """Ported from the Oracle service: guard covers install/backup/build too, not just AG operations."""
    from app.deployer import AnsibleMssqlDeployer, TaskConflictError

    d = AnsibleMssqlDeployer()
    first = d.start_task("install")
    for op in ("install", "backup-restore", "build", "alwayson"):
        with pytest.raises(TaskConflictError):
            d.start_task(op)
    d.start_task("ag-status")                 # read-only still allowed
    d._update(first, status="success")
    d.start_task("backup-restore")             # free again


def test_install_endpoint_returns_409_while_busy(client, monkeypatch):
    from app.routes import deploy as deploy_routes

    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    deploy_routes.deployer.start_task("build")  # stays queued
    response = client.post("/api/v1/deploy/install")
    assert response.status_code == 409 and "still" in response.json()["detail"]
