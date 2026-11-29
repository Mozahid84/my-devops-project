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
