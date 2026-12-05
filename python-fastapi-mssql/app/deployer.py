"""Deployment orchestration wrapper for FastAPI."""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime
from typing import Dict, List, Optional

from app.ansible_runner import AnsibleRunner
from app.config import settings


logger = logging.getLogger(__name__)


class SequenceStepError(RuntimeError):
    """Raised when one step of a multi-playbook sequence fails, carrying the partial results."""

    def __init__(self, message: str, results: Dict[str, object]) -> None:
        super().__init__(message)
        self.results = results


class TaskConflictError(RuntimeError):
    """Raised by start_task when another host-mutating task is already queued/running."""


class AnsibleMssqlDeployer:
    """Deploy MSSQL using Ansible playbooks."""

    AG_MUTATING_OPERATIONS = ("failover", "sync-rebuild", "alwayson", "full-ag", "teardown", "rewind", "reset-baseline")
    # Everything except these changes vm1/vm2. Ported from python-fastapi-oracle-dg
    # (2026-12-05): the AG-only guard above left /install, /backup-restore,
    # /build, /restore-adventureworks and /install-tools able to run twice at
    # once (a Swagger double-click sends two requests ~1 s apart), and its
    # check-then-start in the route wasn't atomic.
    READ_ONLY_OPERATIONS = ("ag-status",)

    def __init__(self) -> None:
        self.ansible = AnsibleRunner()
        self._history: List[Dict] = []
        self._lock = threading.Lock()

    def start_task(self, operation: str) -> str:
        """Register a task; refuse (TaskConflictError) if it would overlap another mutating task.
        Check and insert happen under one lock acquisition, so near-simultaneous requests can't both pass."""
        task_id = str(uuid.uuid4())
        with self._lock:
            if not operation.startswith(self.READ_ONLY_OPERATIONS):
                for task in self._history:
                    if task["status"] in ("queued", "running") and not task["operation"].startswith(self.READ_ONLY_OPERATIONS):
                        raise TaskConflictError(
                            f"'{task['operation']}' (task {task['task_id']}) is still {task['status']} -- "
                            f"wait for it to finish (GET /api/v1/deploy/status) before starting '{operation}'."
                        )
            self._history.insert(0,
            {
                "task_id": task_id,
                "operation": operation,
                "status": "queued",
                "started_at": datetime.now().isoformat(),
                "completed_at": None,
                "results": None,
                "error": None,
            }
            )
        return task_id

    def get_history(self) -> List[Dict]:
        with self._lock:
            return list(self._history)

    def ag_operation_in_progress(self) -> Optional[str]:
        """Operation name of a queued-or-running AG-mutating task, or None if the AG is free to touch.

        Checks "queued" as well as "running": start_task() records "queued"
        synchronously, but status doesn't flip to "running" until the
        background task actually starts (after the HTTP response is sent
        and the ansible-playbook subprocess is spawned) -- a real window
        where a second request could otherwise slip past this check.
        """
        with self._lock:
            for task in self._history:
                if task["status"] in ("queued", "running") and task["operation"].startswith(self.AG_MUTATING_OPERATIONS):
                    return task["operation"]
        return None

    def _record(self, record: Dict) -> None:
        with self._lock:
            self._history.insert(0, record)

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
            # A single run_playbook() returns normally even when ansible-playbook
            # exits non-zero, so without this check a failed playbook was recorded
            # as "success" (multi-step sequences were fine: they raise
            # SequenceStepError). Same bug found and fixed in python-fastapi-oracle-dg.
            if isinstance(result, dict) and result.get("success") is False:
                error = f"{result.get('playbook')} exited with rc={result.get('return_code')}"
                fatal = [line for line in str(result.get("stdout", "")).splitlines() if "fatal:" in line or "FAILED!" in line]
                if fatal:
                    error += f": {fatal[-1][:500]}"
                logger.error(f"Task {task_id} ({operation}) failed -- {error}")
                self._update(task_id, status="failed", completed_at=datetime.now().isoformat(), error=error, results=result)
                return
            logger.info(f"Task {task_id} ({operation}) succeeded")
            self._update(
                task_id,
                status="success",
                completed_at=datetime.now().isoformat(),
                results=result,
            )
        except Exception as exc:
            logger.exception(f"Deployment task {task_id} ({operation}) failed")
            self._update(
                task_id,
                status="failed",
                completed_at=datetime.now().isoformat(),
                error=str(exc),
                results=getattr(exc, "results", None),
            )

    def deploy_install(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("site.yml", extra_vars=self._build_extra_vars()))

    def deploy_backup_restore(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("backup.yml", extra_vars=self._build_extra_vars()))

    def deploy_alwayson(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("alwayson.yml", extra_vars=self._build_extra_vars()))

    def deploy_full_ag(self, task_id: str) -> None:
        self._run_task(task_id, self._run_full_ag_sequence)

    def _run_full_ag_sequence(self) -> Dict[str, object]:
        results: Dict[str, object] = {}
        results["restore_vm1"] = self.ansible.run_playbook(
            "site.yml",
            limit="vm1",
            extra_vars=self._build_extra_vars(),
        )
        if not results["restore_vm1"]["success"]:
            raise SequenceStepError("restore_vm1 step failed; see results.restore_vm1 for details", results)

        results["backup_restore_vm2"] = self.ansible.run_playbook(
            "backup.yml",
            extra_vars=self._build_extra_vars(),
        )
        if not results["backup_restore_vm2"]["success"]:
            raise SequenceStepError("backup_restore_vm2 step failed; see results.backup_restore_vm2 for details", results)

        results["alwayson"] = self.ansible.run_playbook(
            "alwayson.yml",
            extra_vars=self._build_extra_vars(),
        )
        if not results["alwayson"]["success"]:
            raise SequenceStepError("alwayson step failed; see results.alwayson for details", results)

        return results

    def deploy_build(self, task_id: str) -> None:
        """Run the MSSQL build playbook which prepares hosts and runs the mssql_build role."""
        self._run_task(task_id, lambda: self.ansible.run_playbook("build.yml", extra_vars=self._build_extra_vars()))
    
    def deploy_teardown(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("teardown.yml", extra_vars=self._build_extra_vars()))

    def deploy_reset_baseline(self, task_id: str) -> None:
        self._run_task(task_id, self._run_reset_baseline_sequence)

    def _run_reset_baseline_sequence(self) -> Dict[str, object]:
        results: Dict[str, object] = {}
        results["teardown"] = self.ansible.run_playbook("teardown.yml", extra_vars=self._build_extra_vars())
        if not results["teardown"]["success"]:
            raise SequenceStepError("teardown step failed; see results.teardown for details", results)

        results["uninstall"] = self.ansible.run_playbook("uninstall.yml", extra_vars=self._build_extra_vars())
        if not results["uninstall"]["success"]:
            raise SequenceStepError("uninstall step failed; see results.uninstall for details", results)

        return results

    def deploy_rewind(self, task_id: str) -> None:
        self._run_task(task_id, self._run_rewind_sequence)

    def _run_rewind_sequence(self) -> Dict[str, object]:
        results: Dict[str, object] = {}
        results["teardown"] = self.ansible.run_playbook("teardown.yml", extra_vars=self._build_extra_vars())
        if not results["teardown"]["success"]:
            raise SequenceStepError("teardown step failed; see results.teardown for details", results)

        results["reinstall_vm1"] = self.ansible.run_playbook(
            "site.yml",
            limit="vm1",
            extra_vars=self._build_extra_vars(),
        )
        if not results["reinstall_vm1"]["success"]:
            raise SequenceStepError("reinstall_vm1 step failed; see results.reinstall_vm1 for details", results)

        return results

    def get_rewind_plan(self) -> Dict[str, object]:
        """Static description of each destructive playbook -- not a live dry-run,
        since these are shell/sqlcmd tasks that Ansible --check can't safely simulate."""
        return {
            "note": "Describes what each playbook does; not a live check-mode run.",
            "teardown": {
                "playbook": "teardown.yml",
                "endpoint": "POST /api/v1/deploy/teardown",
                "leaves_mssql_installed": True,
                "steps": [
                    "Drop the Availability Group on both replicas (independently, CLUSTER_TYPE=NONE)",
                    "Take AdventureWorks out of HADR if still flagged",
                    "Drop the AdventureWorks database on both replicas",
                    "Drop the Always On endpoint and AG certificate on both replicas",
                    "Drop the database master key",
                    "Remove AG certificate files, striped backups, seed backups, and the downloaded AdventureWorks2019.bak",
                    "Clear the controller-side backup/cert relay directories",
                ],
            },
            "rewind": {
                "playbooks": ["teardown.yml", "site.yml (limit vm1)"],
                "endpoint": "POST /api/v1/deploy/rewind",
                "leaves_mssql_installed": True,
                "steps": [
                    "Everything in teardown, then",
                    "Re-run site.yml against vm1 only: reconfirm config and restore a fresh AdventureWorks",
                    "Leaves vm1 with a clean AdventureWorks and no AG -- ready to retry backup/restore/alwayson",
                ],
            },
            "reset-baseline": {
                "playbooks": ["teardown.yml", "uninstall.yml"],
                "endpoint": "POST /api/v1/deploy/reset-baseline",
                "leaves_mssql_installed": False,
                "steps": [
                    "Teardown first (safe no-op if already clean): drop the AG, AdventureWorks, and backup artifacts",
                    "Stop mssql-server",
                    "Remove mssql-server and mssql-tools packages and their yum repos",
                    "Delete /var/opt/mssql, data_dir, log_dir, backup_dir",
                    "Clear controller-side relay directories",
                    "Host returns to a bare VM -- call POST /api/v1/deploy/install to rebuild",
                ],
            },
        }

    def get_hosts(self) -> Dict:
        return {
            "hosts": [
                {"name": "vm1", "host": settings.VM1_HOST, "user": settings.VM1_USER, "port": settings.SSH_PORT},
                {"name": "vm2", "host": settings.VM2_HOST, "user": settings.VM2_USER, "port": settings.SSH_PORT},
            ]
        }

    def resolve_hosts(self) -> Dict:
        import socket

        results = {}
        for hostname in [settings.VM1_HOST, settings.VM2_HOST]:
            try:
                results[hostname] = {
                    "address": socket.gethostbyname(hostname),
                    "resolved": True,
                }
            except OSError as exc:
                results[hostname] = {
                    "resolved": False,
                    "error": str(exc),
                }
        return results

    def ping_hosts(self) -> Dict:
        import socket

        results = []
        for host in [settings.VM1_HOST, settings.VM2_HOST]:
            try:
                with socket.create_connection((host, settings.SSH_PORT), timeout=settings.SSH_TIMEOUT):
                    results.append({"host": host, "status": "reachable"})
            except Exception as exc:
                results.append({"host": host, "status": "unreachable", "error": str(exc)})
        return {
            "status": "success" if all(r["status"] == "reachable" for r in results) else "failed",
            "results": results,
        }

    def install_tools(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("site.yml", tags=["install", "tools"], extra_vars=self._build_extra_vars()))

    def restore_adventureworks(self, task_id: str) -> None:
        self._run_task(
            task_id,
            lambda: self.ansible.run_playbook(
                "site.yml",
                limit="vm1",
                extra_vars=self._build_extra_vars(),
            ),
        )

    def _build_extra_vars(self) -> Dict[str, object]:
        return {
            "sa_password": settings.MSSQL_SA_PASSWORD,
            "mssql_version": settings.MSSQL_VERSION,
            "mssql_edition": settings.MSSQL_EDITION,
            "backup_dir": settings.BACKUP_DIR,
            "data_dir": settings.DATA_DIR,
            "log_dir": settings.MSSQL_LOG_DIR,
            "mssql_port": settings.MSSQL_PORT,
            "ansible_private_key_file": settings.ANSIBLE_PRIVATE_KEY_FILE,
            "local_backup_dir": settings.LOCAL_BACKUP_DIR,
            "local_cert_relay_dir": settings.LOCAL_CERT_RELAY_DIR,
        }

    def deploy_ag_status(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("ag_status.yml", extra_vars=self._build_extra_vars()))

    def deploy_failover(self, task_id: str, target: str, mode: str = "planned") -> None:
        self._run_task(
            task_id,
            lambda: self.ansible.run_playbook(
                "failover.yml",
                limit=target,
                extra_vars={**self._build_extra_vars(), "failover_mode": mode},
            ),
        )

    def deploy_sync_rebuild(self, task_id: str, target: str) -> None:
        self._run_task(
            task_id,
            lambda: self.ansible.run_playbook(
                "sync_rebuild.yml",
                limit=target,
                extra_vars=self._build_extra_vars(),
            ),
        )            
