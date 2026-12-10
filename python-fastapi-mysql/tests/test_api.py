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


@pytest.mark.parametrize("path", ["/api/v1/deploy/switchover", "/api/v1/deploy/failover", "/api/v1/deploy/rejoin", "/api/v1/deploy/sync-rebuild"])
def test_dr_rejects_bad_target(client, path):
    assert client.post(path, params={"target": "vm1"}).status_code == 400


@pytest.mark.parametrize("path,playbook,var", [
    ("/api/v1/deploy/switchover", "switchover.yml", "switchover_target"),
    ("/api/v1/deploy/failover", "failover.yml", "failover_target"),
    ("/api/v1/deploy/rejoin", "rejoin.yml", "rejoin_target"),
    ("/api/v1/deploy/sync-rebuild", "sync_rebuild.yml", "rebuild_target"),
])
def test_dr_passes_target_as_extra_var(client, monkeypatch, path, playbook, var):
    """MySQL DR acts on BOTH hosts (no broker), so target goes in as an extra-var, not --limit."""
    from app.routes import deploy as r

    calls = []
    monkeypatch.setattr(r.deployer, "_history", [])
    monkeypatch.setattr(r.deployer.ansible, "run_playbook", lambda name, **kw: calls.append((name, kw)) or {"success": True, "playbook": name})
    assert client.post(path, params={"target": "vm6"}).status_code == 200
    name, kw = calls[0]
    assert name == playbook and kw["extra_vars"][var] == "vm6" and kw.get("limit") is None


def test_dr_respects_409_but_status_is_read_only(client, monkeypatch):
    from app.routes import deploy as r

    monkeypatch.setattr(r.deployer, "_history", [])
    r.deployer.start_task("switchover-vm6")
    assert client.post("/api/v1/deploy/failover", params={"target": "vm6"}).status_code == 409
    monkeypatch.setattr(r.deployer.ansible, "run_playbook", lambda name, **kw: {"success": True, "playbook": name})
    assert client.post("/api/v1/deploy/repl-status").status_code == 200


def test_build_playbooks_detect_live_topology():
    """After a switchover vm6 is the source; build playbooks must not fall back to the vm5 default."""
    from pathlib import Path

    for p in ("site.yml", "backup.yml", "replication.yml", "validate.yml"):
        assert "tasks_from: topology.yml" in Path(f"ansible/playbooks/{p}").read_text(), p


def test_seed_stream_fails_loudly_and_works_in_both_directions():
    """set -e + pipefail (a trailing `tail` hid a failed ssh), XtraBackup's own 'completed OK!',
    and an SSH key mesh so the stream also works when vm6 is the source."""
    from pathlib import Path

    backup = Path("ansible/roles/mysql_repl/tasks/backup.yml").read_text()
    assert "set -eo pipefail" in backup and "completed OK!" in backup
    assert "authorized_key" in Path("ansible/roles/mysql_repl/tasks/configure.yml").read_text()


def test_replication_refuses_a_diverged_replica():
    from pathlib import Path

    text = Path("ansible/roles/mysql_repl/tasks/replication.yml").read_text()
    assert "GTID_SUBTRACT" in text and "Refuse to replicate into a diverged replica" in text
    assert text.index("GTID_SUBTRACT") < text.index("CHANGE REPLICATION SOURCE")


def test_restore_does_not_inherit_the_sources_persisted_read_only_off():
    """mysqld-auto.cnf (SET PERSIST) is in the datadir; a reseed from a promoted source copied
    read_only=OFF onto the replica -> two writable servers. Removed + replica fenced after restore."""
    from pathlib import Path

    text = Path("ansible/roles/mysql_repl/tasks/restore.yml").read_text()
    assert "mysqld-auto.cnf" in text
    assert text.index("Set gtid_purged") < text.index("Fence the restored replica")


def test_sync_rebuild_force_reseed_uses_its_own_var_name(client, monkeypatch):
    """force_reseed as an extra-var would override the playbook's include vars -> rebuild_force_reseed."""
    from app.routes import deploy as r

    calls = []
    monkeypatch.setattr(r.deployer, "_history", [])
    monkeypatch.setattr(r.deployer.ansible, "run_playbook", lambda name, **kw: calls.append((name, kw)) or {"success": True, "playbook": name})
    assert client.post("/api/v1/deploy/sync-rebuild", params={"target": "vm5", "force_reseed": "true"}).status_code == 200
    ev = calls[0][1]["extra_vars"]
    assert ev["rebuild_force_reseed"] is True and "force_reseed" not in ev


def test_sync_rebuild_covers_every_path():
    from pathlib import Path

    text = Path("ansible/roles/mysql_repl/tasks/sync_rebuild.yml").read_text()
    for needle in ("NONE: already in sync", "A: pointed at the source", "B: not replicating", "errant GTIDs",
                   "purged binlogs", "SQL thread error", "will not start", "rb_after", "repl_wait_strict: false", "include_tasks: backup.yml"):
        assert needle in text, needle
    assert "topology.yml" not in text.split("---", 1)[1].split("- name:", 1)[1]


def test_sync_rebuild_escalation_is_lockstep_not_rescue():
    """A rescue section let the source decide 'no reseed' before the target escalated (live T8)."""
    from pathlib import Path

    text = Path("ansible/roles/mysql_repl/tasks/sync_rebuild.yml").read_text()
    assert "rescue:" not in text
    assert "repl_wait_strict" in Path("ansible/roles/mysql_repl/tasks/replication.yml").read_text()


def test_restore_refuses_a_stale_backup_and_consumes_it():
    from pathlib import Path

    text = Path("ansible/roles/mysql_repl/tasks/restore.yml").read_text()
    assert "hostvars[repl_source_host].xb_stream is succeeded" in text
    assert text.index("Refuse to restore a backup") < text.index("Prepare the backup")
    assert "Empty the consumed backup" in text



def test_rewind_plan_is_static_and_lists_three_endpoints(client):
    r = client.get("/api/v1/deploy/rewind-plan")
    assert r.status_code == 200
    body = r.json()
    assert {"teardown", "rewind", "reset_baseline"} <= set(body)
    assert body["rewind"]["playbooks"][0] == "teardown.yml" and body["rewind"]["playbooks"][-1] == "validate.yml"


@pytest.mark.parametrize("path,playbooks", [
    ("/api/v1/deploy/teardown", ["teardown.yml"]),
    ("/api/v1/deploy/reset-baseline", ["uninstall.yml"]),
    ("/api/v1/deploy/rewind", ["teardown.yml", "site.yml", "backup.yml", "replication.yml", "validate.yml"]),
])
def test_reverse_path_runs_the_right_playbooks(client, monkeypatch, path, playbooks):
    from app.routes import deploy as r

    calls = []
    monkeypatch.setattr(r.deployer, "_history", [])
    monkeypatch.setattr(r.deployer.ansible, "run_playbook", lambda name, **kw: calls.append(name) or {"success": True, "playbook": name})
    assert client.post(path).status_code == 200
    assert calls == playbooks


def test_rewind_stops_when_teardown_fails(client, monkeypatch):
    from app.routes import deploy as r

    calls = []
    monkeypatch.setattr(r.deployer, "_history", [])
    monkeypatch.setattr(r.deployer.ansible, "run_playbook",
                        lambda name, **kw: calls.append(name) or {"success": name != "teardown.yml", "playbook": name})
    client.post("/api/v1/deploy/rewind")
    assert calls == ["teardown.yml"] and r.deployer._history[-1]["status"] == "failed"


def test_topology_ignores_writable_servers_without_the_repl_account():
    """A fresh/torn-down pair = two writable non-replicas; that is a fresh build, not split-brain."""
    from pathlib import Path

    text = Path("ansible/roles/mysql_repl/tasks/topology.yml").read_text()
    assert "REPL=[1-9]" in text


def test_teardown_and_uninstall_keep_passwords_off_command_lines():
    from pathlib import Path

    td = Path("ansible/roles/mysql_repl/tasks/teardown.yml").read_text()
    assert "TMP_PW" in td and "no_log: true" in td and "RESET BINARY LOGS AND GTIDS" in td
    un = Path("ansible/roles/mysql_repl/tasks/uninstall.yml").read_text()
    assert "/root/.my.cnf" in un and "userdel mysql" in un
