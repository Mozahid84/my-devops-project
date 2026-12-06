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
