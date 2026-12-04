"""Deployment orchestration wrapper for FastAPI."""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime
from pathlib import Path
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
    """Raised by start_task when a host-mutating playbook is already queued/running."""


class AnsibleOracleDeployer:
    """Deploy Oracle 19c + Data Guard using Ansible playbooks."""

    # Every playbook except validate changes vm3/vm4. Two at once is never
    # safe: a Swagger double-click on /install on 2026-11-29 started two
    # site.yml runs 0.4 s apart, i.e. two concurrent dbca's for the same SID.
    READ_ONLY_OPERATIONS = ("validate",)

    def __init__(self) -> None:
        self.ansible = AnsibleRunner()
        self._history: List[Dict] = []
        self._lock = threading.Lock()

    def start_task(self, operation: str) -> str:
        """Register a task; refuse (TaskConflictError) if it would overlap a mutating one.

        Check and insert happen under one lock acquisition, so two near-
        simultaneous requests can't both pass the check.
        """
        task_id = str(uuid.uuid4())
        with self._lock:
            if operation not in self.READ_ONLY_OPERATIONS:
                for task in self._history:
                    if task["status"] in ("queued", "running") and task["operation"] not in self.READ_ONLY_OPERATIONS:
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
            # exits non-zero -- the original code marked those "success" (seen
            # live: three failed site.yml runs all showed success in /history).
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

    def deploy_prep(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("prep.yml", extra_vars=self._build_extra_vars()))

    def deploy_site(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("site.yml", extra_vars=self._build_extra_vars()))

    def deploy_standby(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("standby.yml", extra_vars=self._build_extra_vars()))

    def deploy_dataguard(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("dataguard.yml", extra_vars=self._build_extra_vars()))

    def deploy_validate(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("validate.yml", extra_vars=self._build_extra_vars()))

    # --- Role transitions (oracle-dataguard-failover-implementation.md) ---
    # target = the host whose database should END UP primary (switchover /
    # failover) or be reinstated as a standby (reinstate). Direction-agnostic:
    # failback is the same call with the other target.

    def deploy_dr_prep(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("dr_prep.yml", extra_vars=self._build_extra_vars()))

    def deploy_switchover(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("switchover.yml", limit=target, extra_vars=self._build_extra_vars()))

    def deploy_failover(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("failover.yml", limit=target, extra_vars=self._build_extra_vars()))

    def deploy_reinstate(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("reinstate.yml", limit=target, extra_vars=self._build_extra_vars()))

    def deploy_full_dg(self, task_id: str) -> None:
        self._run_task(task_id, self._run_full_dg_sequence)

    def _run_full_dg_sequence(self) -> Dict[str, object]:
        results: Dict[str, object] = {}
        results["site"] = self.ansible.run_playbook("site.yml", extra_vars=self._build_extra_vars())
        if not results["site"]["success"]:
            raise SequenceStepError("site step failed; see results.site for details", results)

        results["standby"] = self.ansible.run_playbook("standby.yml", extra_vars=self._build_extra_vars())
        if not results["standby"]["success"]:
            raise SequenceStepError("standby step failed; see results.standby for details", results)

        results["dataguard"] = self.ansible.run_playbook("dataguard.yml", extra_vars=self._build_extra_vars())
        if not results["dataguard"]["success"]:
            raise SequenceStepError("dataguard step failed; see results.dataguard for details", results)

        return results

    def get_hosts(self) -> Dict:
        return {
            "hosts": [
                {"name": "vm3", "host": settings.VM3_HOST, "user": settings.VM3_USER, "port": settings.SSH_PORT, "role": "primary"},
                {"name": "vm4", "host": settings.VM4_HOST, "user": settings.VM4_USER, "port": settings.SSH_PORT, "role": "standby"},
            ]
        }

    def resolve_hosts(self) -> Dict:
        import socket

        results = {}
        for hostname in [settings.VM3_HOST, settings.VM4_HOST]:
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
        for host in [settings.VM3_HOST, settings.VM4_HOST]:
            try:
                with socket.create_connection((host, settings.SSH_PORT), timeout=settings.SSH_TIMEOUT):
                    results.append({"host": host, "status": "reachable"})
            except Exception as exc:
                results.append({"host": host, "status": "unreachable", "error": str(exc)})
        return {
            "status": "success" if all(r["status"] == "reachable" for r in results) else "failed",
            "results": results,
        }

    def _build_extra_vars(self) -> Dict[str, object]:
        return {
            "oracle_pwd": settings.ORACLE_PWD,
            "oracle_version": settings.ORACLE_VERSION,
            "db_name": settings.DB_NAME,
            "listener_port": settings.LISTENER_PORT,
            # Absolute paths: a relative copy/fetch path inside a role resolves
            # against the role/playbook dirs, not the uvicorn working directory.
            "local_software_dir": str(Path(settings.LOCAL_SOFTWARE_DIR).resolve()),
            "local_cert_relay_dir": str(Path(settings.LOCAL_CERT_RELAY_DIR).resolve()),
        }
