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

    def deploy_sync_rebuild(self, task_id: str, target: str, force: bool = False) -> None:
        """Sync/rebuild ONE standby: restart apply -> reinstate -> full re-duplicate (escalates as needed)."""
        extra = {**self._build_extra_vars(), "force_rebuild": bool(force)}
        self._run_task(task_id, lambda: self.ansible.run_playbook("sync_rebuild.yml", limit=target, extra_vars=extra))

    def deploy_full_dg(self, task_id: str) -> None:
        self._run_task(task_id, self._run_full_dg_sequence)

    # Ordered steps of the full build. Each playbook skips what's already done
    # (RPM installed, prep applied, spfile present, standby already a standby,
    # broker config present, flashback on, ...), so rerunning it -- or running it
    # after a teardown -- only (re)creates what's missing.
    FULL_DG_STEPS = (
        ("site", "site.yml"),          # prep + RPM + listener + primary DB + DB auto-start unit
        ("standby", "standby.yml"),    # RMAN active duplicate to vm4
        ("dataguard", "dataguard.yml"),  # broker configuration + validate
        ("dr_prep", "dr_prep.yml"),    # flashback, THREAD 1 SRLs, orcl_rw/orclpdb1_rw services
    )

    def _run_steps(self, steps, results: Dict[str, object]) -> Dict[str, object]:
        """Run playbooks in order, stopping at the first failure (SequenceStepError keeps partial results)."""
        for key, playbook in steps:
            results[key] = self.ansible.run_playbook(playbook, extra_vars=self._build_extra_vars())
            if not results[key]["success"]:
                raise SequenceStepError(f"{key} step failed; see results.{key} for details", results)
        return results

    def _run_full_dg_sequence(self) -> Dict[str, object]:
        return self._run_steps(self.FULL_DG_STEPS, {})

    # --- Reverse path: two levels, mirroring python-fastapi-mssql ---
    # Level 1  teardown       : DG config + both databases gone, software kept.
    #          rewind         : teardown, then the SAME full-dg steps (rebuild).
    # Level 2  reset-baseline : teardown + uninstall -> bare VMs (+ /u01, staged RPM).
    #          Rebuild from there with POST /deploy/full-dg.

    def deploy_teardown(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self._run_steps((("teardown", "teardown.yml"),), {}))

    def deploy_rewind(self, task_id: str) -> None:
        self._run_task(task_id, self._run_rewind_sequence)

    def _run_rewind_sequence(self) -> Dict[str, object]:
        return self._run_steps((("teardown", "teardown.yml"),) + self.FULL_DG_STEPS, {})

    def deploy_reset_baseline(self, task_id: str) -> None:
        self._run_task(task_id, self._run_reset_baseline_sequence)

    def _run_reset_baseline_sequence(self) -> Dict[str, object]:
        return self._run_steps((("teardown", "teardown.yml"), ("uninstall", "uninstall.yml")), {})

    def get_rewind_plan(self) -> Dict[str, object]:
        """Static description of the reverse path (not a live check-mode run:
        these are shell/sqlplus/dgmgrl tasks Ansible --check can't simulate)."""
        return {
            "note": "Describes what each endpoint does; not a live dry-run.",
            "teardown": {
                "level": 1,
                "endpoint": "POST /api/v1/deploy/teardown",
                "playbooks": ["teardown.yml"],
                "removes": [
                    "Broker configuration (REMOVE CONFIGURATION from whichever database is live PRIMARY)",
                    "oracle-dg.service stopped + disabled (SHUTDOWN IMMEDIATE, then ABORT safety net)",
                    "Both databases: OMF datafiles/redo/controlfiles (oradata), FRA, admin/adump",
                    "ORACLE_HOME/dbs: spfile, pfile, password file, broker dr1/dr2*.dat, hc/lk files",
                    "/etc/oratab SID line, /tmp summaries, controller password-file relay",
                ],
                "keeps": ["Oracle software (RPM)", "listener (running)", "OS prep", "/u01 + staged RPM",
                          "oracle user (and its password)", "diagnostic logs (/opt/oracle/diag)", "API service"],
            },
            "rewind": {
                "level": "1 + rebuild",
                "endpoint": "POST /api/v1/deploy/rewind",
                "playbooks": ["teardown.yml"] + [p for _, p in self.FULL_DG_STEPS],
                "note": "Rebuild = the same steps as POST /deploy/full-dg; already-done steps (RPM, prep) are skipped.",
            },
            "reset_baseline": {
                "level": 2,
                "endpoint": "POST /api/v1/deploy/reset-baseline",
                "playbooks": ["teardown.yml", "uninstall.yml"],
                "removes": [
                    "Everything teardown removes, plus:",
                    "oracle-dg.service unit + /usr/local/bin/oracle-dg-ctl",
                    "listener, Oracle EE RPM (dnf remove), oracle-database-preinstall-19c",
                    "/opt/oracle bind mount (+ fstab), /u01/oracle (software leftovers, inventory, diag logs)",
                    "/u01/swapfile (+ fstab), oracle user + 7 groups, /etc/oratab line",
                ],
                "keeps": ["/u01 disk and /u01/stage/<rpm> (needs an Oracle account to re-download)",
                          "vault repos, firewalld 1521, SELinux permissive, THP kernel arg, /etc/hosts (prep re-applies)",
                          "the API service on the controller"],
                "then": "POST /api/v1/deploy/full-dg rebuilds from bare",
            },
        }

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
