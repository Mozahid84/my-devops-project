"""API smoke tests -- GET-only plus monkeypatched sequences, never shells out to Ansible."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client():
    return TestClient(app)


def test_root_endpoint(client):
    assert client.get("/").status_code == 200


def test_health_check(client):
    response = client.get("/api/v1/health/check")
    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_deployment_status(client):
    response = client.get("/api/v1/deploy/status")
    assert response.status_code == 200
    assert "status" in response.json()


def test_hosts_endpoint(client):
    names = [h["name"] for h in client.get("/api/v1/deploy/hosts").json()["inventory"]["hosts"]]
    assert names == ["vm3", "vm4"]


def test_extra_vars_use_absolute_controller_paths():
    from pathlib import Path
    from app.deployer import AnsibleOracleDeployer

    extra = AnsibleOracleDeployer()._build_extra_vars()
    assert Path(extra["local_software_dir"]).is_absolute()
    assert Path(extra["local_cert_relay_dir"]).is_absolute()


def test_full_dg_sequence_stops_on_site_failure(monkeypatch):
    from app.deployer import AnsibleOracleDeployer, SequenceStepError

    deployer = AnsibleOracleDeployer()
    calls = []

    def fake_run_playbook(playbook_name, **kwargs):
        calls.append(playbook_name)
        return {"success": False, "playbook": playbook_name, "stdout": "", "stderr": "boom"}

    monkeypatch.setattr(deployer.ansible, "run_playbook", fake_run_playbook)
    with pytest.raises(SequenceStepError):
        deployer._run_full_dg_sequence()
    assert calls == ["site.yml"]


@pytest.mark.parametrize("path", ["/api/v1/health/check", "/api/v1/health/ready", "/api/v1/health/live"])
def test_health_endpoints_do_not_crash(client, path):
    """health.py is shared with the MSSQL service; it must only read settings this config defines."""
    assert client.get(path).status_code != 500


def test_runner_finds_ansible_next_to_python_without_venv_on_path(monkeypatch, tmp_path):
    """uvicorn started as .venv/bin/uvicorn (venv not activated) must still find ansible-playbook."""
    from app.ansible_runner import AnsibleRunner

    (tmp_path / "ansible-playbook").write_text("")
    monkeypatch.setattr("app.ansible_runner.shutil.which", lambda name: None)
    monkeypatch.setattr("app.ansible_runner.sys.executable", str(tmp_path / "python"))
    assert AnsibleRunner()._resolve_command() == str(tmp_path / "ansible-playbook")


def test_second_mutating_task_is_refused_while_one_is_active():
    """Swagger double-click guard: a second host-mutating playbook must not start."""
    from app.deployer import AnsibleOracleDeployer, TaskConflictError

    deployer = AnsibleOracleDeployer()
    first = deployer.start_task("site")
    with pytest.raises(TaskConflictError):
        deployer.start_task("site")
    with pytest.raises(TaskConflictError):
        deployer.start_task("standby")
    deployer.start_task("validate")          # read-only is still allowed
    deployer._update(first, status="failed")
    deployer.start_task("site")              # free again once the first one ends


def test_install_endpoint_returns_409_while_busy(client, monkeypatch):
    from app.routes import deploy as deploy_routes

    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    monkeypatch.setattr(deploy_routes.deployer, "deploy_site", lambda task_id: None)   # never shell out
    assert client.post("/api/v1/deploy/install").status_code == 200   # stays "queued": fake runner never updates it
    response = client.post("/api/v1/deploy/install")
    assert response.status_code == 409
    assert "still" in response.json()["detail"]
