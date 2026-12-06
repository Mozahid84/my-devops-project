"""API smoke tests -- never shell out to Ansible (run_playbook is faked where needed)."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client():
    return TestClient(app)


def _fake_runner(calls, fail_on=None):
    def run(playbook_name, **kwargs):
        calls.append((playbook_name, kwargs.get("extra_vars", {})))
        return {"success": playbook_name != fail_on, "playbook": playbook_name, "return_code": 2 if playbook_name == fail_on else 0,
                "stdout": "fatal: [vm6]: FAILED! => boom" if playbook_name == fail_on else "", "stderr": ""}
    return run


def test_root_and_health(client):
    assert client.get("/").json()["service"] == "MySQL Replication Deployment API"
    assert client.get("/api/v1/health/check").json()["status"] == "healthy"
    for path in ("/api/v1/health/ready", "/api/v1/health/live"):
        assert client.get(path).status_code != 500


def test_status_and_hosts(client):
    assert client.get("/api/v1/deploy/status").json()["mysql_version"] == "8.4.10"
    assert [h["name"] for h in client.get("/api/v1/deploy/hosts").json()["inventory"]["hosts"]] == ["vm5", "vm6"]


def test_full_repl_runs_four_steps_in_order(monkeypatch):
    from app.deployer import AnsibleMysqlDeployer

    d = AnsibleMysqlDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls))
    d._run_full_repl_sequence()
    assert [c[0] for c in calls] == ["site.yml", "backup.yml", "replication.yml", "validate.yml"]


def test_full_repl_stops_at_first_failure(monkeypatch):
    from app.deployer import AnsibleMysqlDeployer, SequenceStepError

    d = AnsibleMysqlDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls, fail_on="backup.yml"))
    with pytest.raises(SequenceStepError):
        d._run_full_repl_sequence()
    assert [c[0] for c in calls] == ["site.yml", "backup.yml"]


def test_failed_playbook_marks_task_failed(monkeypatch):
    from app.deployer import AnsibleMysqlDeployer

    d = AnsibleMysqlDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls, fail_on="site.yml"))
    tid = d.start_task("site")
    d.deploy_site(tid)
    task = d.get_history()[0]
    assert task["status"] == "failed" and "rc=2" in task["error"] and "boom" in task["error"]


def test_backup_passes_force_reseed(client, monkeypatch):
    from app.routes import deploy as r

    calls = []
    monkeypatch.setattr(r.deployer, "_history", [])
    monkeypatch.setattr(r.deployer.ansible, "run_playbook", _fake_runner(calls))
    assert client.post("/api/v1/deploy/backup", params={"force_reseed": "true"}).status_code == 200
    assert calls[0][0] == "backup.yml" and calls[0][1]["force_reseed"] is True


def test_409_guard(client, monkeypatch):
    from app.routes import deploy as r

    monkeypatch.setattr(r.deployer, "_history", [])
    r.deployer.start_task("site")   # stays queued
    for path in ("/api/v1/deploy/install", "/api/v1/deploy/backup", "/api/v1/deploy/replication", "/api/v1/deploy/full-repl"):
        assert client.post(path).status_code == 409
    monkeypatch.setattr(r.deployer.ansible, "run_playbook", _fake_runner([]))
    assert client.post("/api/v1/deploy/validate").status_code == 200   # read-only still allowed


def test_passwords_never_in_command_or_output(monkeypatch, tmp_path):
    import subprocess
    from app.ansible_runner import AnsibleRunner

    runner = AnsibleRunner(); runner.playbook_dir = tmp_path
    (tmp_path / "site.yml").write_text("---\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="x Rpw!1 y", stderr=""))
    res = runner.run_playbook("site.yml", extra_vars={"mysql_root_password": "Rpw!1", "mysql_repl_password": "Qpw!2", "mysql_port": 3306})
    assert "Rpw!1" not in res["command"] + res["stdout"] and "Qpw!2" not in res["command"]


def test_role_has_no_hardcoded_hosts_in_task_logic():
    """Direction comes from repl_source_host / repl_replica_host (lesson from the Oracle standby build)."""
    from pathlib import Path

    for f in Path("ansible/roles/mysql_repl/tasks").glob("*.yml"):
        code = "\n".join(l for l in f.read_text().splitlines() if not l.lstrip().startswith("#"))
        assert "== 'vm5'" not in code and "== 'vm6'" not in code and "hostvars['vm5']" not in code, f.name


def test_every_ansible_yaml_file_parses():
    """--syntax-check only loads statically included files; include_role/include_tasks
    targets are parsed at runtime. Parse them all here (an unquoted ': ' broke install.yml)."""
    import glob
    import yaml

    files = glob.glob("ansible/**/*.yml", recursive=True)
    assert files
    for f in files:
        yaml.safe_load(open(f, encoding="utf-8"))
