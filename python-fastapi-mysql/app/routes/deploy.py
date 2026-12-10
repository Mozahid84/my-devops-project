"""Deployment routes -- MySQL 8.4 + XtraBackup GTID replication (vm5 source, vm6 replica)."""
from fastapi import APIRouter, BackgroundTasks, HTTPException, status
import logging

from app.config import settings
from app.deployer import AnsibleMysqlDeployer, TaskConflictError

logger = logging.getLogger(__name__)
router = APIRouter()
deployer = AnsibleMysqlDeployer()


def _start(operation: str, runner, *args, playbook: str, message: str, minutes: int, **body_extra):
    """Register the task (409 if another mutating task is queued/running) and queue the runner."""
    try:
        task_id = deployer.start_task(operation)
    except TaskConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    return task_id, {
        "status": "initiated",
        "task_id": task_id,
        "message": message,
        "engine": "ansible",
        "playbook": playbook,
        "estimated_duration_minutes": minutes,
        "instructions": "Poll GET /api/v1/deploy/status or /history; live output: GET /api/v1/logs/latest?source=ansible",
        **body_extra,
    }


@router.get("/status")
async def get_deployment_status():
    """Latest task status."""
    history = deployer.get_history()
    latest = history[0] if history else None
    return {
        "status": latest["status"] if latest else "ready",
        "latest_task": latest,
        "engine": "ansible",
        "mysql_version": settings.MYSQL_VERSION,
        "vm5": settings.VM5_HOST,
        "vm6": settings.VM6_HOST,
    }


@router.post("/install")
async def deploy_install(background_tasks: BackgroundTasks):
    """site.yml: install + configure MySQL 8.4 and XtraBackup on vm5 + vm6, replication user on the source."""
    logger.info("Received deployment request - Install (site.yml)")
    task_id, body = _start("site", None, playbook="site.yml", message="MySQL install/configure started", minutes=10)
    background_tasks.add_task(deployer.deploy_site, task_id)
    return body


@router.post("/backup")
async def deploy_backup_restore(background_tasks: BackgroundTasks, force_reseed: bool = False):
    """backup.yml: stream a hot XtraBackup of vm5 into vm6, prepare and restore it, set gtid_purged.
    Skipped while vm6 already replicates from vm5, unless force_reseed=true."""
    logger.info(f"Received deployment request - Backup/restore (force_reseed={force_reseed})")
    task_id, body = _start("backup-restore", None, playbook="backup.yml",
                           message="XtraBackup seed of the replica started", minutes=5, force_reseed=force_reseed)
    background_tasks.add_task(deployer.deploy_backup_restore, task_id, force_reseed)
    return body


@router.post("/replication")
async def deploy_replication(background_tasks: BackgroundTasks):
    """replication.yml: GTID auto-position replication vm5 -> vm6 (TLS), replica read-only."""
    logger.info("Received deployment request - Replication")
    task_id, body = _start("replication", None, playbook="replication.yml", message="Replication setup started", minutes=2)
    background_tasks.add_task(deployer.deploy_replication, task_id)
    return body


@router.post("/validate")
async def deploy_validate(background_tasks: BackgroundTasks):
    """validate.yml: marker row on the source must appear on the replica; GTID, lag, read-only check."""
    logger.info("Received deployment request - Validate")
    task_id, body = _start("validate", None, playbook="validate.yml", message="Replication validation started", minutes=1)
    background_tasks.add_task(deployer.deploy_validate, task_id)
    return body


@router.post("/full-repl")
async def deploy_full_repl(background_tasks: BackgroundTasks):
    """The whole build in order (site, backup/restore, replication, validate). Idempotent:
    steps already done are skipped, so it also resumes after a failure."""
    logger.info("Received deployment request - Full replication workflow")
    task_id, body = _start("full-repl", None, playbook="site.yml, backup.yml, replication.yml, validate.yml",
                           message="Full MySQL replication build started", minutes=20,
                           playbooks=[p for _, p in deployer.FULL_REPL_STEPS])
    background_tasks.add_task(deployer.deploy_full_repl, task_id)
    return body


@router.get("/history")
async def get_deployment_history():
    history = deployer.get_history()
    return {"status": "success", "count": len(history), "executions": history}


@router.get("/hosts")
async def get_target_hosts():
    return {
        "status": "success",
        "inventory": deployer.get_hosts(),
        "dns": deployer.resolve_hosts(),
        "ansible_inventory": settings.ANSIBLE_INVENTORY,
        "ansible_playbooks": settings.ANSIBLE_PLAYBOOK_DIR,
    }


@router.post("/ping")
async def ping_target_hosts():
    """TCP reachability of SSH (22) and MySQL (3306) on vm5/vm6."""
    return deployer.ping_hosts()



# ---------------------------------------------------------------------------
# DR -- switchover / failover / rejoin (docs/guides/mysql-replication-failover-implementation.md)
# ---------------------------------------------------------------------------

_TARGETS = ("vm5", "vm6")


def _check_target(target: str) -> None:
    if target not in _TARGETS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="target must be 'vm5' or 'vm6'")


@router.post("/repl-status")
async def deploy_repl_status(background_tasks: BackgroundTasks):
    """Read-only snapshot: live topology, read-only flags, GTID sets, replica threads. Changes nothing."""
    task_id, body = _start("repl-status", None, playbook="repl_status.yml", message="Replication status started", minutes=1)
    background_tasks.add_task(deployer.deploy_repl_status, task_id)
    return body


@router.post("/switchover")
async def deploy_switchover(background_tasks: BackgroundTasks, target: str):
    """PLANNED role swap so `target` (vm5 or vm6) becomes the source -- zero data loss.
    Locks the old source, waits until the target has applied its exact GTID set, promotes the
    target, re-points the old source as a replica (TLS, auto-position) and validates.
    Switch back = the same call with the other target."""
    _check_target(target)
    logger.info(f"Received deployment request - Switchover to {target}")
    task_id, body = _start(f"switchover-{target}", None, playbook="switchover.yml",
                           message=f"Switchover to {target} started", minutes=2, target=target)
    background_tasks.add_task(deployer.deploy_switchover, task_id, target)
    return body


@router.post("/failover")
async def deploy_failover(background_tasks: BackgroundTasks, target: str):
    """FORCED promotion of `target` when the current source is DOWN. Refuses if the old source
    still answers as writable (split-brain guard). Unshipped transactions on the old source are
    lost. Afterwards bring the old source back with /rejoin -- never just start it."""
    _check_target(target)
    logger.info(f"Received deployment request - Failover to {target}")
    task_id, body = _start(f"failover-{target}", None, playbook="failover.yml",
                           message=f"Failover to {target} started", minutes=2, target=target)
    background_tasks.add_task(deployer.deploy_failover, task_id, target)
    return body


@router.post("/rejoin")
async def deploy_rejoin(background_tasks: BackgroundTasks, target: str):
    """Fence `target` (read-only) and bring it back as a replica of the current source, if it has
    no errant transactions; otherwise it stays fenced and you reseed with /backup?force_reseed=true."""
    _check_target(target)
    logger.info(f"Received deployment request - Rejoin {target}")
    task_id, body = _start(f"rejoin-{target}", None, playbook="rejoin.yml",
                           message=f"Rejoin of {target} started", minutes=2, target=target)
    background_tasks.add_task(deployer.deploy_rejoin, task_id, target)
    return body


@router.post("/sync-rebuild")
async def deploy_sync_rebuild(background_tasks: BackgroundTasks, target: str, force_reseed: bool = False):
    """DR sync/rebuild: make `target` an in-sync replica of the current source with the cheapest SAFE repair.
    NONE already in sync | A threads stopped -> START REPLICA | B not replicating (e.g. old primary after a
    failover) -> fence + re-point, no data copied | C XtraBackup reseed when the target has errant GTIDs, the
    source purged binlogs it needs, the SQL thread hit data drift, mysqld won't start, or force_reseed=true.
    A/B escalate to C automatically if they fail. Ends with validate."""
    _check_target(target)
    logger.info(f"Received deployment request - Sync/rebuild {target} (force_reseed={force_reseed})")
    task_id, body = _start(f"sync-rebuild-{target}", None, playbook="sync_rebuild.yml",
                           message=f"Sync/rebuild of {target} started", minutes=5, target=target, force_reseed=force_reseed)
    background_tasks.add_task(deployer.deploy_sync_rebuild, task_id, target, force_reseed)
    return body



# ---------------------------------------------------------------------------
# Reverse path -- two levels (docs/guides/mysql-rewind-and-teardown-implementation.md)
# ---------------------------------------------------------------------------

@router.get("/rewind-plan")
async def get_rewind_plan():
    """What /teardown, /rewind and /reset-baseline remove and keep (static, read-only)."""
    return deployer.get_rewind_plan()


@router.post("/teardown")
async def deploy_teardown(background_tasks: BackgroundTasks):
    """LEVEL 1: both servers re-initialised -- no replication, lab data, lab users or GTID history.
    MySQL stays installed and root keeps its password. Rebuild: /full-repl."""
    logger.info("Received deployment request - Teardown (level 1)")
    task_id, body = _start("teardown", None, playbook="teardown.yml",
                           message="Teardown started (both servers re-initialised)", minutes=2)
    background_tasks.add_task(deployer.deploy_teardown, task_id)
    return body


@router.post("/rewind")
async def deploy_rewind(background_tasks: BackgroundTasks):
    """LEVEL 1 + rebuild: teardown, then the /full-repl steps (site, backup, replication, validate)."""
    logger.info("Received deployment request - Rewind (teardown + full-repl)")
    task_id, body = _start("rewind", None, playbook="teardown.yml + full-repl steps",
                           message="Rewind started: teardown, then rebuild via the full-repl steps", minutes=5)
    background_tasks.add_task(deployer.deploy_rewind, task_id)
    return body


@router.post("/reset-baseline")
async def deploy_reset_baseline(background_tasks: BackgroundTasks):
    """LEVEL 2: MySQL + XtraBackup uninstalled, both VMs back to pre-install (the API on VM5 stays).
    Does not rebuild: call /full-repl afterwards."""
    logger.info("Received deployment request - Reset baseline (level 2)")
    task_id, body = _start("reset-baseline", None, playbook="uninstall.yml",
                           message="Reset to bare VMs started (uninstall)", minutes=3)
    background_tasks.add_task(deployer.deploy_reset_baseline, task_id)
    return body
