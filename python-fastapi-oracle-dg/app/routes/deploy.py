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
    """Run the whole build in sequence: provision + primary DB, duplicate standby, configure Data Guard."""
    logger.info("Received deployment request - Full Data Guard workflow")
    try:
        task_id = deployer.start_task("full-dg")
        background_tasks.add_task(deployer.deploy_full_dg, task_id)
        return {
            "status": "initiated",
            "task_id": task_id,
            "message": "Full Oracle Data Guard build started",
            "engine": "ansible",
            "playbooks": ["site.yml", "standby.yml", "dataguard.yml"],
            "operations": [
                "Provision vm3 + vm4, create primary database (vm3)",
                "Duplicate standby database from primary (vm4)",
                "Configure and enable the Data Guard broker",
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
