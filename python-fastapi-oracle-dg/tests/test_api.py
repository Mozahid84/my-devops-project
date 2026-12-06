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


def test_nonzero_playbook_exit_marks_task_failed(monkeypatch):
    """run_playbook returns normally on rc!=0; the task must still end up 'failed'."""
    from app.deployer import AnsibleOracleDeployer

    deployer = AnsibleOracleDeployer()
    monkeypatch.setattr(deployer.ansible, "run_playbook", lambda *a, **k: {
        "success": False, "return_code": 2, "playbook": "site.yml",
        "stdout": "TASK [x]\nfatal: [vm3]: FAILED! => {\"msg\": \"boom\"}\n"})
    task_id = deployer.start_task("site")
    deployer.deploy_site(task_id)
    task = deployer.get_history()[0]
    assert task["status"] == "failed"
    assert "rc=2" in task["error"] and "boom" in task["error"]


def test_passwords_are_masked_in_run_results(monkeypatch, tmp_path):
    import subprocess
    from app.ansible_runner import AnsibleRunner

    runner = AnsibleRunner()
    runner.playbook_dir = tmp_path
    (tmp_path / "site.yml").write_text("---\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, stdout="cmd: dbca -sysPassword 'S3cret!x'", stderr=""))
    result = runner.run_playbook("site.yml", extra_vars={"oracle_pwd": "S3cret!x", "db_name": "orcl"})
    assert "S3cret!x" not in result["command"] + result["stdout"]
    assert "orcl" in result["command"]


def test_latest_logs_can_read_ansible_log(client):
    assert client.get("/api/v1/logs/latest", params={"source": "nope"}).status_code == 400
    assert client.get("/api/v1/logs/latest", params={"source": "ansible", "lines": 5}).status_code == 200


@pytest.mark.parametrize("path", ["/api/v1/deploy/switchover", "/api/v1/deploy/failover", "/api/v1/deploy/reinstate"])
def test_role_transition_rejects_bad_target(client, path):
    assert client.post(path, params={"target": "vm1"}).status_code == 400


@pytest.mark.parametrize("path,method,playbook", [
    ("/api/v1/deploy/switchover", "deploy_switchover", "switchover.yml"),
    ("/api/v1/deploy/failover", "deploy_failover", "failover.yml"),
    ("/api/v1/deploy/reinstate", "deploy_reinstate", "reinstate.yml"),
])
def test_role_transition_runs_playbook_limited_to_target(client, monkeypatch, path, method, playbook):
    """Each transition must run its playbook with --limit <target>, never against both hosts."""
    from app.routes import deploy as deploy_routes

    calls = []
    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    monkeypatch.setattr(deploy_routes.deployer.ansible, "run_playbook",
                        lambda name, **kw: calls.append((name, kw.get("limit"))) or {"success": True, "playbook": name})
    response = client.post(path, params={"target": "vm4"})
    assert response.status_code == 200 and response.json()["playbook"] == playbook
    assert calls == [(playbook, "vm4")]
    assert deploy_routes.deployer.get_history()[0]["status"] == "success"


def test_transition_refused_while_another_task_runs(client, monkeypatch):
    from app.routes import deploy as deploy_routes

    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    deploy_routes.deployer.start_task("dr-prep")          # stays queued
    assert client.post("/api/v1/deploy/switchover", params={"target": "vm4"}).status_code == 409


def test_dr_playbooks_exist_and_require_single_target():
    from pathlib import Path

    for name in ("switchover", "failover", "reinstate"):
        text = Path(f"ansible/playbooks/{name}.yml").read_text()
        assert "ansible_play_hosts_all | length == 1" in text
        assert Path(f"ansible/roles/oracle_dg/tasks/{name}.yml").exists()
    assert Path("ansible/playbooks/dr_prep.yml").exists()


def _fake_runner(calls, fail_on=None):
    def run(playbook_name, **kwargs):
        calls.append(playbook_name)
        return {"success": playbook_name != fail_on, "playbook": playbook_name, "stdout": "", "stderr": ""}
    return run


def test_full_dg_runs_all_four_steps_in_order(monkeypatch):
    from app.deployer import AnsibleOracleDeployer

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls))
    d._run_full_dg_sequence()
    assert calls == ["site.yml", "standby.yml", "dataguard.yml", "dr_prep.yml"]


def test_rewind_is_teardown_then_the_full_dg_steps(monkeypatch):
    from app.deployer import AnsibleOracleDeployer

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls))
    d._run_rewind_sequence()
    assert calls == ["teardown.yml", "site.yml", "standby.yml", "dataguard.yml", "dr_prep.yml"]


@pytest.mark.parametrize("sequence,expected", [
    ("_run_rewind_sequence", ["teardown.yml"]),
    ("_run_reset_baseline_sequence", ["teardown.yml"]),
])
def test_reverse_sequences_stop_when_teardown_fails(monkeypatch, sequence, expected):
    """A failed teardown must never continue into a rebuild or an uninstall."""
    from app.deployer import AnsibleOracleDeployer, SequenceStepError

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls, fail_on="teardown.yml"))
    with pytest.raises(SequenceStepError):
        getattr(d, sequence)()
    assert calls == expected


def test_reset_baseline_is_teardown_then_uninstall_and_no_rebuild(monkeypatch):
    from app.deployer import AnsibleOracleDeployer

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls))
    d._run_reset_baseline_sequence()
    assert calls == ["teardown.yml", "uninstall.yml"]


def test_rewind_plan_endpoint(client):
    plan = client.get("/api/v1/deploy/rewind-plan").json()
    assert plan["teardown"]["level"] == 1 and plan["reset_baseline"]["level"] == 2
    assert plan["rewind"]["playbooks"][0] == "teardown.yml"
    assert any("staged" in k or "rpm" in k.lower() for k in plan["reset_baseline"]["keeps"])


@pytest.mark.parametrize("path", ["/api/v1/deploy/teardown", "/api/v1/deploy/rewind", "/api/v1/deploy/reset-baseline"])
def test_reverse_endpoints_respect_the_409_guard(client, monkeypatch, path):
    from app.routes import deploy as deploy_routes

    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    deploy_routes.deployer.start_task("site")   # stays queued
    assert client.post(path).status_code == 409


def test_uninstall_never_deletes_the_staged_rpm():
    from pathlib import Path

    text = Path("ansible/roles/oracle_dg/tasks/uninstall.yml").read_text()
    deleted = text.split("Delete Oracle directories and the swapfile")[1].split("- name:")[0]
    assert "oracle_stage_dir" not in deleted and "u01_mount" not in deleted


def test_sync_rebuild_rejects_bad_target(client):
    assert client.post("/api/v1/deploy/sync-rebuild", params={"target": "vm1"}).status_code == 400


@pytest.mark.parametrize("force", [False, True])
def test_sync_rebuild_runs_limited_to_target_and_passes_force(client, monkeypatch, force):
    from app.routes import deploy as deploy_routes

    calls = []
    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    monkeypatch.setattr(deploy_routes.deployer.ansible, "run_playbook",
                        lambda name, **kw: calls.append((name, kw.get("limit"), kw["extra_vars"]["force_rebuild"]))
                        or {"success": True, "playbook": name})
    r = client.post("/api/v1/deploy/sync-rebuild", params={"target": "vm3", "force": str(force).lower()})
    assert r.status_code == 200 and r.json()["force"] is force
    assert calls == [("sync_rebuild.yml", "vm3", force)]


def test_sync_rebuild_respects_409_guard(client, monkeypatch):
    from app.routes import deploy as deploy_routes

    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    deploy_routes.deployer.start_task("switchover-vm4")
    assert client.post("/api/v1/deploy/sync-rebuild", params={"target": "vm4"}).status_code == 409


def test_standby_build_has_no_hardcoded_vm4_or_orcl_p():
    """The standby build must work in either direction (rebuild vm3 as standby after a role swap)."""
    from pathlib import Path

    for f in ("standby_prep.yml", "duplicate_standby.yml"):
        code = "\n".join(l for l in Path(f"ansible/roles/oracle_dg/tasks/{f}").read_text().splitlines()
                         if not l.lstrip().startswith("#"))
        assert "'vm4'" not in code and "primary_db_unique_name | upper" not in code, f
    assert "teardown_keep_broker" in Path("ansible/roles/oracle_dg/tasks/teardown.yml").read_text()
