"""Deployment routes"""
from fastapi import APIRouter, HTTPException, status, BackgroundTasks
import logging
from app.config import settings
from app.deployer import AnsibleOracleDeployer, TaskConflictError

router = APIRouter()
logger = logging.getLogger(__name__)

deployer = AnsibleOracleDeployer()


@router.get("/status")
async def get_deployment_status():
    """Get current deployment status"""
    history = deployer.get_history()
    latest = history[0] if history else None
    return {
        "status": latest["status"] if latest else "ready",
        "latest_task": latest,
        "engine": "ansible",
        "oracle_version": settings.ORACLE_VERSION,
        "db_name": settings.DB_NAME,
        "vm3": settings.VM3_HOST,
        "vm4": settings.VM4_HOST,
    }


@router.post("/prep")
async def deploy_prep(background_tasks: BackgroundTasks):
    """Host prep + Oracle RPM install on vm3 and vm4 (prep.yml) -- no listener/database"""
    try:
        task_id = deployer.start_task("prep")
    except TaskConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    background_tasks.add_task(deployer.deploy_prep, task_id)
    return {"status": "initiated", "task_id": task_id, "playbook": "prep.yml"}


@router.post("/install")
async def deploy_install(background_tasks: BackgroundTasks):
    """Provision both hosts and create the primary database.

    Long-running (30-60+ minutes depending on install media transfer speed).
    Returns immediately with a task ID.
    """
    logger.info("Received deployment request - Provision + primary DB (site.yml)")
    try:
        task_id = deployer.start_task("site")
        background_tasks.add_task(deployer.deploy_site, task_id)
        return {
            "status": "initiated",
            "task_id": task_id,
            "message": "Oracle provisioning + primary database creation started",
            "engine": "ansible",
            "playbook": "site.yml",
            "estimated_duration_minutes": 60,
            "instructions": "Check /api/v1/deploy/status or /api/v1/deploy/history for progress",
        }
    except TaskConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception as e:
        logger.error(f"Error initiating deployment: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to initiate deployment: {str(e)}")


@router.post("/standby")
async def deploy_standby(background_tasks: BackgroundTasks):
    """Duplicate the standby database from the primary via RMAN.

    Prerequisites: /install must have completed successfully first.
    """
    logger.info("Received deployment request - Standby duplication")
    try:
        task_id = deployer.start_task("standby")
        background_tasks.add_task(deployer.deploy_standby, task_id)
        return {
            "status": "initiated",
            "task_id": task_id,
            "message": "Standby duplication started",
            "engine": "ansible",
            "playbook": "standby.yml",
            "operations": [
                "Start a nomount shell instance on vm4",
                "Copy the primary's password file to vm4",
                "RMAN DUPLICATE ... FOR STANDBY FROM ACTIVE DATABASE",
                "Start managed recovery (redo apply)",
            ],
            "estimated_duration_minutes": 30,
        }
    except TaskConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception as e:
        logger.error(f"Error initiating standby duplication: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to initiate standby duplication: {str(e)}")


@router.post("/dataguard")
async def deploy_dataguard(background_tasks: BackgroundTasks):
    """Create the Data Guard broker configuration across vm3 and vm4."""
    logger.info("Received deployment request - Data Guard broker")
    try:
        task_id = deployer.start_task("dataguard")
        background_tasks.add_task(deployer.deploy_dataguard, task_id)
        return {
            "status": "initiated",
            "task_id": task_id,
            "message": "Data Guard broker configuration started",
            "engine": "ansible",
            "playbook": "dataguard.yml",
            "estimated_duration_minutes": 10,
            "operations": [
                "Verify listener reachability",
                "CREATE CONFIGURATION / ADD DATABASE",
                "ENABLE CONFIGURATION",
                "Set protection mode",
                "Verify broker status",
            ],
        }
    except TaskConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception as e:
        logger.error(f"Error initiating Data Guard configuration: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to initiate Data Guard configuration: {str(e)}")


@router.post("/full-dg")
async def deploy_full_dg(background_tasks: BackgroundTasks):
    """Run the whole build in sequence: provision + primary DB, duplicate standby, configure Data Guard, DR prep.
    Idempotent: steps already done are skipped, so it also rebuilds after /teardown or /reset-baseline."""
    logger.info("Received deployment request - Full Data Guard workflow")
    try:
        task_id = deployer.start_task("full-dg")
        background_tasks.add_task(deployer.deploy_full_dg, task_id)
        return {
            "status": "initiated",
            "task_id": task_id,
            "message": "Full Oracle Data Guard build started",
            "engine": "ansible",
            "playbooks": [p for _, p in deployer.FULL_DG_STEPS],
            "operations": [
                "Provision vm3 + vm4, create primary database (vm3) -- skips anything already installed",
                "Duplicate standby database from primary (vm4)",
                "Configure and enable the Data Guard broker",
                "DR prep: flashback ON, THREAD 1 standby redo logs, orcl_rw/orclpdb1_rw services",
            ],
            "estimated_duration_minutes": 120,
        }
    except TaskConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception as e:
        logger.error(f"Error initiating full Data Guard workflow: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to initiate full Data Guard workflow: {str(e)}")


@router.post("/validate")
async def deploy_validate(background_tasks: BackgroundTasks):
    """Read-only Data Guard status check -- role, open mode, apply/transport lag, broker configuration."""
    logger.info("Received deployment request - Validate (read-only)")
    try:
        task_id = deployer.start_task("validate")
        background_tasks.add_task(deployer.deploy_validate, task_id)
        return {
            "status": "initiated",
            "task_id": task_id,
            "message": "Validation started",
            "engine": "ansible",
            "playbook": "validate.yml",
            "estimated_duration_minutes": 2,
        }
    except TaskConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception as e:
        logger.error(f"Error initiating validation: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to initiate validation: {str(e)}")


@router.get("/history")
async def get_deployment_history():
    """Get deployment execution history"""
    try:
        history = deployer.get_history()
        return {"total_executions": len(history), "executions": history}
    except Exception as e:
        logger.error(f"Error retrieving history: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to retrieve history: {str(e)}")


@router.get("/hosts")
async def get_target_hosts():
    """Get target host information"""
    try:
        inventory = deployer.get_hosts()
        return {
            "status": "success",
            "inventory": inventory,
            "dns": deployer.resolve_hosts(),
            "ansible_inventory": settings.ANSIBLE_INVENTORY,
            "ansible_playbooks": settings.ANSIBLE_PLAYBOOK_DIR,
        }
    except Exception as e:
        logger.error(f"Error retrieving hosts: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to retrieve hosts: {str(e)}")


@router.post("/ping")
async def ping_hosts():
    """Ping all target hosts to verify connectivity"""
    try:
        return deployer.ping_hosts()
    except Exception as e:
        logger.error(f"Error pinging hosts: {str(e)}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to ping hosts: {str(e)}")


# ---------------------------------------------------------------------------
# Role transitions -- see docs/guides/oracle-dataguard-failover-implementation.md
# `target` is the host that should END UP primary (switchover/failover) or be
# reinstated (reinstate). All four are host-mutating, so the start_task guard
# returns 409 while any other mutating task is queued/running.
# ---------------------------------------------------------------------------

_DG_TARGETS = ("vm3", "vm4")


def _start_dr_task(operation: str, *, playbook: str, message: str, minutes: int, target: str = None):
    if target is not None and target not in _DG_TARGETS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="target must be 'vm3' or 'vm4'")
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
        "target": target,
        "estimated_duration_minutes": minutes,
    }


@router.post("/dr-prep")
async def deploy_dr_prep(background_tasks: BackgroundTasks):
    """One-off hardening before role transitions (both hosts, safe to rerun):
    Flashback Database ON (needed by /reinstate) and standby redo logs recreated as THREAD 1.
    Briefly pauses redo apply on the standby."""
    logger.info("Received deployment request - DR prep (flashback + SRLs)")
    task_id, body = _start_dr_task("dr-prep", playbook="dr_prep.yml",
                                   message="DR prep started (flashback ON, THREAD 1 standby redo logs)", minutes=3)
    background_tasks.add_task(deployer.deploy_dr_prep, task_id)
    return body


@router.post("/switchover")
async def deploy_switchover(background_tasks: BackgroundTasks, target: str):
    """PLANNED role swap so `target` (vm3 or vm4) becomes primary -- zero data loss.
    The broker must report the target 'Ready for Switchover: Yes'; the old primary is
    automatically restarted as the standby. Switch back = same call with the other target."""
    logger.info(f"Received deployment request - Switchover to {target}")
    task_id, body = _start_dr_task(f"switchover-{target}", playbook="switchover.yml", target=target,
                                   message=f"Switchover to {target} started", minutes=5)
    background_tasks.add_task(deployer.deploy_switchover, task_id, target)
    return body


@router.post("/failover")
async def deploy_failover(background_tasks: BackgroundTasks, target: str):
    """FORCED failover so `target` (vm3 or vm4) becomes primary -- only when the current
    primary is DOWN. Refuses if the partner is still an open primary (split-brain guard).
    May lose unshipped redo (ASYNC). Afterwards bring the old primary back with /reinstate."""
    logger.info(f"Received deployment request - Failover to {target}")
    task_id, body = _start_dr_task(f"failover-{target}", playbook="failover.yml", target=target,
                                   message=f"Failover to {target} started", minutes=3)
    background_tasks.add_task(deployer.deploy_failover, task_id, target)
    return body


@router.post("/reinstate")
async def deploy_reinstate(background_tasks: BackgroundTasks, target: str):
    """After a failover: start `target`'s old primary MOUNT and REINSTATE it as a standby
    (needs Flashback Database ON from before the failover -- see /dr-prep)."""
    logger.info(f"Received deployment request - Reinstate {target}")
    task_id, body = _start_dr_task(f"reinstate-{target}", playbook="reinstate.yml", target=target,
                                   message=f"Reinstate of {target} started", minutes=5)
    background_tasks.add_task(deployer.deploy_reinstate, task_id, target)
    return body



# ---------------------------------------------------------------------------
# Reverse path -- two levels, mirroring python-fastapi-mssql
# (docs/guides/oracle-rewind-and-teardown-implementation.md)
# ---------------------------------------------------------------------------

@router.get("/rewind-plan")
async def get_rewind_plan():
    """What /teardown, /rewind and /reset-baseline remove and keep (static, read-only)."""
    return deployer.get_rewind_plan()


@router.post("/teardown")
async def deploy_teardown(background_tasks: BackgroundTasks):
    """LEVEL 1: remove the Data Guard configuration and BOTH databases.
    Keeps Oracle software, listener, OS prep, /u01 and the staged RPM. Rebuild: /full-dg."""
    logger.info("Received deployment request - Teardown (level 1)")
    task_id, body = _start_dr_task("teardown", playbook="teardown.yml",
                                   message="Teardown started (DG config + both databases)", minutes=3)
    background_tasks.add_task(deployer.deploy_teardown, task_id)
    return body


@router.post("/rewind")
async def deploy_rewind(background_tasks: BackgroundTasks):
    """LEVEL 1 + rebuild: teardown, then the same steps as /full-dg (site, standby,
    dataguard, dr_prep). Already-installed software and OS prep are skipped."""
    logger.info("Received deployment request - Rewind (teardown + full-dg)")
    task_id, body = _start_dr_task("rewind", playbook="teardown.yml + full-dg steps",
                                   message="Rewind started: teardown, then rebuild via the full-dg steps", minutes=35)
    background_tasks.add_task(deployer.deploy_rewind, task_id)
    return body


@router.post("/reset-baseline")
async def deploy_reset_baseline(background_tasks: BackgroundTasks):
    """LEVEL 2: teardown + uninstall -> both VMs back to bare (keeps /u01 and the staged RPM).
    Does not rebuild: call /full-dg afterwards."""
    logger.info("Received deployment request - Reset baseline (level 2)")
    task_id, body = _start_dr_task("reset-baseline", playbook="teardown.yml + uninstall.yml",
                                   message="Reset to bare VMs started (teardown + uninstall)", minutes=8)
    background_tasks.add_task(deployer.deploy_reset_baseline, task_id)
    return body



@router.post("/sync-rebuild")
async def deploy_sync_rebuild(background_tasks: BackgroundTasks, target: str, force: bool = False):
    """DR sync / standby rebuild of `target` (vm3 or vm4) from the current primary, escalating only
    as far as needed: A restart redo apply -> B reinstate (flashback, after a failover) -> C wipe that
    host's database and RMAN-duplicate it again. force=true goes straight to C.
    Refuses if `target` is the live primary. The primary is never rebuilt (unlike /rewind)."""
    logger.info(f"Received deployment request - Sync/rebuild {target} (force={force})")
    task_id, body = _start_dr_task(f"sync-rebuild-{target}", playbook="sync_rebuild.yml", target=target,
                                   message=f"Sync/rebuild of {target} started (force={force})", minutes=6)
    background_tasks.add_task(deployer.deploy_sync_rebuild, task_id, target, force)
    body["force"] = force
    return body
