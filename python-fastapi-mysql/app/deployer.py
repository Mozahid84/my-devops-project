"""Deployment orchestration for the MySQL 8.4 XtraBackup replication lab.

Same skeleton as python-fastapi-oracle-dg (where these patterns were proven
live): atomic 409 guard, non-zero playbook exit = failed task, stop-at-first-
failure sequences carrying partial results, passwords masked by AnsibleRunner.
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime
from typing import Dict, List

from app.ansible_runner import AnsibleRunner
from app.config import settings


logger = logging.getLogger(__name__)


class SequenceStepError(RuntimeError):
    """Raised when one step of a multi-playbook sequence fails, carrying the partial results."""

    def __init__(self, message: str, results: Dict[str, object]) -> None:
        super().__init__(message)
        self.results = results


class TaskConflictError(RuntimeError):
    """Raised by start_task when a host-mutating playbook is already queued/running."""


class AnsibleMysqlDeployer:
    """Deploy MySQL 8.4 + XtraBackup-seeded GTID replication using Ansible playbooks."""

    # Everything except validate changes vm5/vm6. A Swagger double-click sends
    # two requests ~1 s apart -- never run two mutating playbooks at once.
    READ_ONLY_OPERATIONS = ("validate", "repl-status")

    # The full build. Every step is idempotent (packages present, config
    # unchanged, seed skipped while the replica already replicates from the
    # source), so rerunning it -- or running it after a teardown -- only
    # (re)does what's missing.
    FULL_REPL_STEPS = (
        ("site", "site.yml"),                    # install + configure both, replication user on the source
        ("backup_restore", "backup.yml"),        # stream XtraBackup source -> replica, prepare, restore, gtid_purged
        ("replication", "replication.yml"),      # CHANGE REPLICATION SOURCE (GTID, TLS), START REPLICA, read-only replica
        ("validate", "validate.yml"),            # marker row source -> replica, GTID/lag/read-only check
    )

    def __init__(self) -> None:
        self.ansible = AnsibleRunner()
        self._history: List[Dict] = []
        self._lock = threading.Lock()

    # ---------------- task bookkeeping ----------------

    def start_task(self, operation: str) -> str:
        """Register a task; refuse (TaskConflictError) if it would overlap a mutating one.
        Check and insert happen under one lock acquisition."""
        task_id = str(uuid.uuid4())
        with self._lock:
            if operation not in self.READ_ONLY_OPERATIONS:
                for task in self._history:
                    if task["status"] in ("queued", "running") and task["operation"] not in self.READ_ONLY_OPERATIONS:
                        raise TaskConflictError(
                            f"'{task['operation']}' (task {task['task_id']}) is still {task['status']} -- "
                            f"wait for it to finish (GET /api/v1/deploy/status) before starting '{operation}'."
                        )
            self._history.insert(0, {
                "task_id": task_id,
                "operation": operation,
                "status": "queued",
                "started_at": datetime.now().isoformat(),
                "completed_at": None,
                "results": None,
                "error": None,
            })
        return task_id

    def get_history(self) -> List[Dict]:
        with self._lock:
            return list(self._history)

    def _update(self, task_id: str, **changes) -> None:
        with self._lock:
            task = next(item for item in self._history if item["task_id"] == task_id)
            task.update(changes)

    def _run_task(self, task_id: str, action) -> None:
        self._update(task_id, status="running")
        operation = next((t["operation"] for t in self.get_history() if t["task_id"] == task_id), "?")
        logger.info(f"Task {task_id} ({operation}) running")
        try:
            result = action()
            # run_playbook() returns normally on a non-zero exit -- that's still a failure.
            if isinstance(result, dict) and result.get("success") is False:
                error = f"{result.get('playbook')} exited with rc={result.get('return_code')}"
                fatal = [line for line in str(result.get("stdout", "")).splitlines() if "fatal:" in line or "FAILED!" in line]
                if fatal:
                    error += f": {fatal[-1][:500]}"
                logger.error(f"Task {task_id} ({operation}) failed -- {error}")
                self._update(task_id, status="failed", completed_at=datetime.now().isoformat(), error=error, results=result)
                return
            logger.info(f"Task {task_id} ({operation}) succeeded")
            self._update(task_id, status="success", completed_at=datetime.now().isoformat(), results=result)
        except Exception as exc:
            logger.exception(f"Deployment task {task_id} ({operation}) failed")
            self._update(task_id, status="failed", completed_at=datetime.now().isoformat(),
                         error=str(exc), results=getattr(exc, "results", None))

    def _run_steps(self, steps, results: Dict[str, object], extra: Dict[str, object] | None = None) -> Dict[str, object]:
        """Run playbooks in order, stopping at the first failure (SequenceStepError keeps partial results)."""
        for key, playbook in steps:
            results[key] = self.ansible.run_playbook(playbook, extra_vars={**self._build_extra_vars(), **(extra or {})})
            if not results[key]["success"]:
                raise SequenceStepError(f"{key} step failed; see results.{key} for details", results)
        return results

    # ---------------- build ----------------

    def deploy_site(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("site.yml", extra_vars=self._build_extra_vars()))

    def deploy_backup_restore(self, task_id: str, force_reseed: bool = False) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "backup.yml", extra_vars={**self._build_extra_vars(), "force_reseed": bool(force_reseed)}))

    def deploy_replication(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("replication.yml", extra_vars=self._build_extra_vars()))

    def deploy_validate(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("validate.yml", extra_vars=self._build_extra_vars()))

    def deploy_full_repl(self, task_id: str) -> None:
        self._run_task(task_id, self._run_full_repl_sequence)

    def _run_full_repl_sequence(self) -> Dict[str, object]:
        return self._run_steps(self.FULL_REPL_STEPS, {})

    # ---------------- DR (mysql-replication-failover-implementation.md) ----------------
    # target = the host that should END UP as the source (switchover/failover)
    # or be brought back as a replica (rejoin). Direction-agnostic; the
    # playbooks read the live topology, never assume vm5 is the source.

    def deploy_repl_status(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("repl_status.yml", extra_vars=self._build_extra_vars()))

    def deploy_switchover(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "switchover.yml", extra_vars={**self._build_extra_vars(), "switchover_target": target}))

    def deploy_failover(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "failover.yml", extra_vars={**self._build_extra_vars(), "failover_target": target}))

    def deploy_rejoin(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "rejoin.yml", extra_vars={**self._build_extra_vars(), "rejoin_target": target}))

    def deploy_sync_rebuild(self, task_id: str, target: str, force_reseed: bool = False) -> None:
        # rebuild_force_reseed, not force_reseed: an extra-var named force_reseed
        # would beat the playbook's own include vars for the reseed step.
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "sync_rebuild.yml", extra_vars={**self._build_extra_vars(), "rebuild_target": target,
                                            "rebuild_force_reseed": bool(force_reseed)}))

    # ---------------- reverse path (mysql-rewind-and-teardown-implementation.md) ----------------
    # Two levels, like python-fastapi-oracle-dg / -mssql:
    #   1 /teardown        both servers re-initialised, MySQL stays installed
    #     /rewind          teardown + the full-repl steps
    #   2 /reset-baseline  uninstall: MySQL + XtraBackup removed (a superset of teardown)

    def get_rewind_plan(self) -> Dict[str, object]:
        """Static description of the reverse path (not a dry-run)."""
        return {
            "note": "Describes what each endpoint does; not a live dry-run.",
            "teardown": {
                "level": 1,
                "endpoint": "POST /api/v1/deploy/teardown",
                "playbooks": ["teardown.yml"],
                "removes": [
                    "Replication on whichever host is the replica (config, relay logs)",
                    "Both datadirs wiped and re-initialised by the RPM's first-start script: "
                    "labdb, repl and dba users, binlogs, GTID history (gtid_executed empty), "
                    "persisted settings (read_only), server_uuid (new)",
                    "XtraBackup workspace (/backup/xtrabackup contents) and /tmp/xtrabackup_backup.log",
                ],
                "keeps": ["MySQL 8.4.10 + XtraBackup packages and repos", "lab config /etc/my.cnf.d/lab-replication.cnf",
                          "root password (re-set, so /root/.my.cnf still works)", "firewalld 3306", "error logs",
                          "SSH key mesh", "API service"],
                "note": "MySQL Workbench can't log in as dba until the rebuild recreates it.",
            },
            "rewind": {
                "level": "1 + rebuild",
                "endpoint": "POST /api/v1/deploy/rewind",
                "playbooks": ["teardown.yml"] + [p for _, p in self.FULL_REPL_STEPS],
                "note": "Rebuild = the same steps as POST /deploy/full-repl; vm5 becomes the source again.",
            },
            "reset_baseline": {
                "level": 2,
                "endpoint": "POST /api/v1/deploy/reset-baseline",
                "playbooks": ["uninstall.yml"],
                "removes": [
                    "Everything teardown removes, plus:",
                    "mysql-community-* 8.4.10, percona-xtrabackup-84, mysql84-community-release, percona-release",
                    "MySQL/Percona repo files; AppStream mysql module reset",
                    "/var/lib/mysql, /var/log/mysql, /backup/xtrabackup, /etc/my.cnf(.d), /root/.my.cnf, /var/log/mysqld.log",
                    "mysql OS user + group, firewalld 3306",
                ],
                "keeps": ["CentOS vault repo edits", "rsync, policycoreutils-python-utils", "SSH key mesh",
                          "the API service on VM5 (venv, mysql-api.service, :8002)"],
                "then": "POST /api/v1/deploy/full-repl rebuilds from bare",
            },
        }

    def deploy_teardown(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("teardown.yml", extra_vars=self._build_extra_vars()))

    def deploy_rewind(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self._run_steps((("teardown", "teardown.yml"),) + self.FULL_REPL_STEPS, {}))

    def deploy_reset_baseline(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("uninstall.yml", extra_vars=self._build_extra_vars()))

    # ---------------- info ----------------

    def get_hosts(self) -> Dict:
        return {
            "hosts": [
                {"name": "vm5", "host": settings.VM5_HOST, "user": settings.VM5_USER, "port": settings.SSH_PORT, "role": "primary (source)"},
                {"name": "vm6", "host": settings.VM6_HOST, "user": settings.VM6_USER, "port": settings.SSH_PORT, "role": "replica"},
            ]
        }

    def resolve_hosts(self) -> Dict:
        import socket

        results = {}
        for hostname in [settings.VM5_HOST, settings.VM6_HOST]:
            try:
                results[hostname] = {"address": socket.gethostbyname(hostname), "resolved": True}
            except OSError as exc:
                results[hostname] = {"resolved": False, "error": str(exc)}
        return results

    def ping_hosts(self) -> Dict:
        import socket

        results = []
        for host in [settings.VM5_HOST, settings.VM6_HOST]:
            for port, label in ((settings.SSH_PORT, "ssh"), (settings.MYSQL_PORT, "mysql")):
                try:
                    with socket.create_connection((host, port), timeout=5):
                        results.append({"host": host, "port": port, "service": label, "status": "reachable"})
                except Exception as exc:
                    results.append({"host": host, "port": port, "service": label, "status": "unreachable", "error": str(exc)})
        ssh_ok = all(r["status"] == "reachable" for r in results if r["service"] == "ssh")
        return {"status": "success" if ssh_ok else "failed", "results": results}

    def _build_extra_vars(self) -> Dict[str, object]:
        # *password* keys are masked in /status and /history by AnsibleRunner
        return {
            "mysql_root_password": settings.MYSQL_ROOT_PASSWORD,
            "mysql_repl_password": settings.MYSQL_REPL_PASSWORD,
            "mysql_version": settings.MYSQL_VERSION,
            "mysql_port": settings.MYSQL_PORT,
            "backup_dir": settings.BACKUP_DIR,
        }
