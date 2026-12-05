# FastAPI + Ansible MSSQL Lab Runbook

## Goal
Run the FastAPI service locally on this PC, target the VMware SQL VMs (`devops_VM1` and `devops_VM2`), and test the full workflow end to end.

## Prerequisites
- VMware Workstation Pro running with two Linux VMs
- `devops_VM1` at `192.168.70.129`
- `devops_VM2` at `192.168.70.130`
- Git Bash available
- Python available in Git Bash
- SSH access from this host to both VMs
- Internet access from the VMs

## 1. Verify VMware Networking
From Git Bash:

```bash
ping -c 2 192.168.70.129
ping -c 2 192.168.70.130
ssh devops@192.168.70.129 'hostname'
ssh devops@192.168.70.130 'hostname'
```

If names are needed, add them to `/etc/hosts` on the VMs or your workstation host file.

## 2. Configure SSH Keys
If you do not already have a key:

```bash
ssh-keygen -t rsa -b 4096 -C "mssql-lab"
```

Copy the key to both VMs using the existing `devops` account:

```bash
ssh-copy-id -i ~/.ssh/id_rsa.pub devops@192.168.70.129
ssh-copy-id -i ~/.ssh/id_rsa.pub devops@192.168.70.130
```

Verify the login:

```bash
ssh -i ~/.ssh/id_rsa devops@192.168.70.129 'hostname'
ssh -i ~/.ssh/id_rsa devops@192.168.70.130 'hostname'
```

## 3. Create or Update Local Environment File
From the project root:

```bash
cd python-fastapi-mssql
cp .env.example .env
```

Edit `.env` and set at least:

```env
MSSQL_SA_PASSWORD=YourStr0ng!Passw0rd
VM1_HOST=192.168.70.129
VM2_HOST=192.168.70.130
VM1_USER=devops
VM2_USER=devops
SSH_KEY_PATH=~/.ssh/id_rsa
ANSIBLE_INVENTORY=./ansible/inventory/hosts.ini
ANSIBLE_PLAYBOOK_DIR=./ansible/playbooks
ANSIBLE_CMD=ansible-playbook
```

## 4. Install Python Dependencies
In Git Bash:

```bash
cd python-fastapi-mssql
python -m venv venv
source venv/Scripts/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
ansible-galaxy collection install -r ansible/requirements.yml
```

`restore.yml`'s VM1-to-controller backup fetch uses the `synchronize`
module, which ships in the `ansible.posix` collection, not ansible-core --
without it, `full-ag`/`backup` fail at playbook-parse time with `ERROR!
couldn't resolve module/action 'synchronize'`. `rsync` itself must also be
installed on VM1 and VM2 (not the controller) for `synchronize` to work --
typically already present on RHEL/CentOS-family hosts.

If you are in Git Bash on Windows, `source venv/Scripts/activate` should work. If not, use:

```bash
source venv/Scripts/activate
```

## 5. Start the FastAPI Service
```bash
cd python-fastapi-mssql
source venv/Scripts/activate
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Open:
- http://localhost:8000/api/docs

## 6. Test the Workflow
### Install MSSQL and restore AdventureWorks
```bash
curl -X POST http://localhost:8000/api/v1/deploy/install
```

### Create backup on VM1 and restore on VM2
```bash
curl -X POST http://localhost:8000/api/v1/deploy/backup
```

### Run the full AdventureWorks + AG workflow
```bash
curl -X POST http://localhost:8000/api/v1/deploy/full-ag
```

### Configure Always On Availability Group
```bash
curl -X POST http://localhost:8000/api/v1/deploy/alwayson
```

### Check status
```bash
curl http://localhost:8000/api/v1/deploy/status
```

## 7. Reset and Start Over for Testing
Use this when you want to tear down and replay the lab from scratch.

### Automated (preferred)
Three levels, from least to most destructive -- see
`docs/guides/mssql-rewind-and-teardown-implementation.md` for the full design
and what each one does under the hood.

```bash
# Drop the AG, AdventureWorks, and backup artifacts. Leaves MSSQL installed
# and configured -- ready to re-run backup/alwayson/full-ag. Safe to re-run.
curl -X POST http://localhost:8000/api/v1/deploy/teardown

# Teardown, then restore a fresh AdventureWorks on vm1 only. Leaves the lab
# ready to retry backup/restore/alwayson from a clean baseline.
curl -X POST http://localhost:8000/api/v1/deploy/rewind

# Full uninstall: stops mssql-server, removes the packages/repos, deletes
# /var/opt/mssql and the data/log/backup directories. Returns both VMs to a
# bare state -- does NOT reinstall.
curl -X POST http://localhost:8000/api/v1/deploy/reset-baseline
```

**After `reset-baseline`, always call `POST /deploy/install` first** (not
`/full-ag` directly) — `/full-ag` only installs MSSQL on vm1
(`site.yml -l vm1`), it never touches vm2's install state. Since
`reset-baseline` wipes both VMs, going straight to `/full-ag` fails once it
reaches vm2 (`sqlcmd: No such file or directory` -- vm2 has no MSSQL
installed at all). `/deploy/install` runs `site.yml` unlimited (both
hosts), which is the actual prerequisite:
```bash
curl -X POST http://localhost:8000/api/v1/deploy/install
# wait for status: success in /deploy/history, then:
curl -X POST http://localhost:8000/api/v1/deploy/full-ag
```

Watch progress the same way as any other deployment call:
```bash
tail -f logs/ansible.log
curl http://localhost:8000/api/v1/deploy/history | jq '.executions[0]'
```

`GET /api/v1/deploy/rewind-plan` returns a static description of what each of
the three does, without running anything -- useful before you run one for
the first time.

### Manual fallback
If the API isn't running, or you want to reset without going through it:

### Stop the API
Press `Ctrl+C` in the terminal running Uvicorn.

### Remove local artifacts
```bash
cd python-fastapi-mssql
rm -rf backups logs
mkdir -p backups logs
```

### Optional: clean the target VMs before redeployment
On the VMs, remove prior SQL artifacts if needed:

```bash
systemctl stop mssql-server
rm -rf /var/opt/mssql/data/* /var/opt/mssql/log/* /backup/*
yum remove -y mssql-server mssql-tools || true
systemctl reset-failed mssql-server || true
```

### Restart the API
```bash
source venv/Scripts/activate
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

## 8. Useful Commands
```bash
curl http://localhost:8000/api/v1/health/check
curl http://localhost:8000/api/v1/deploy/history
curl http://localhost:8000/api/v1/deploy/hosts
```

## 9. Checking Logs

**Important: VM1 is the Ansible controller.** In this lab, `devops_VM1`
(192.168.70.129) is not just a deployment target -- it's also the machine
`uvicorn`/`ansible-playbook` actually run on (confirm with `hostname`; it
reports `devops_VM1`). So every "controller-side" log below is a **local
file on VM1 itself**, no SSH needed. VM2 (192.168.70.130) is the only
genuinely separate/remote host, and its logs do require SSH.

### SSMS on the Windows host (since 2026-12-05)

SSMS 18 → **View → Registered Servers** → *Database Engine* →
**`MSSQL_AG_Lab`**: `devops_VM1` (192.168.70.129, teal status bar) and
`devops_VM2` (192.168.70.130, orange). Both use SQL login `sa`; you're asked
for the password on first connect (tick "Remember password" if you like).
- **AG view:** connect to the primary (VM1) → Object Explorer → **Always
  On High Availability → Availability Groups → AG1 → right-click → Show
  Dashboard**. It shows replica roles, synchronization state and data-loss
  estimate. **Failover Wizard** is on the same menu (this lab uses the API's
  `/failover`).
- **Right-click the group → New Query** runs one query against both
  instances at once (e.g. `SELECT @@SERVERNAME, role_desc FROM
  sys.dm_hadr_availability_replica_states WHERE is_local = 1`).
- The secondary's AdventureWorks shows *(Synchronized)* but can't be
  expanded: AG1 has `ALLOW_CONNECTIONS = NO` for secondaries (lab default).
- If SSMS was open when `RegSrvr.xml` was updated, restart it once. Backup:
  `RegSrvr.xml.bak-20261205` in the same folder.

### The API service (since 2026-12-05)

The API runs as **`mssql-api.service`** on VM1 and starts at boot. Don't
start uvicorn by hand while the unit is active (port 8000 clash).
```bash
systemctl status mssql-api
sudo journalctl -u mssql-api -f            # uvicorn output, access log, restarts
sudo systemctl restart mssql-api           # only when NO playbook is running
# (re)install the unit -- from the CLI, not through the API:
cd ~/devops/my-devops-project/python-fastapi-mssql
.venv/bin/ansible-playbook -i ansible/inventory/hosts.ini ansible/playbooks/api_service.yml
```
- One worker only (in-memory task history and 409 guard). A second
  mutating call while one is queued or running returns **409** with the
  running task's id.
- SELinux on VM1 is enforcing. If a recreated `.venv` makes the unit fail
  with `203/EXEC`, rerun `api_service.yml`: it relabels `.venv/bin` as
  `bin_t`.
- `mssql-server` itself is enabled on both VMs, and AG1 resumes by itself
  after a reboot (verified 2026-12-05).

### On VM1 (the controller) -- all local paths, no SSH
- **`python-fastapi-mssql/logs/ansible.log`** -- the actual persistent
  Ansible execution log. `ansible.cfg` sets `log_path` here, so every
  `ansible-playbook` run (from the API or run by hand) appends its full
  output to this file, independent of whether the API process has restarted.
  Before `ansible.cfg` was added there was **no** persistent Ansible log --
  only the in-memory API history below, which is lost on restart.
  ```bash
  tail -f python-fastapi-mssql/logs/ansible.log
  ```
- **Per-run history via the API** -- also has the full `stdout`/`stderr` of
  every `ansible-playbook` invocation, but only for the current process's
  lifetime (in-memory, not written to disk):
  ```bash
  curl http://localhost:8000/api/v1/deploy/history | jq
  ```
  A playbook that exits non-zero shows `"status": "failed"` with the exit code
  and last `fatal:` line in `error` (before 2026-11-29 it was wrongly shown as
  `success`). Passwords in `command`/`stdout` are masked as `********`.
- **The same Ansible output from a browser** -- `GET /api/v1/logs/latest`
  with `source=ansible` (Swagger) or:
  ```bash
  curl 'http://localhost:8000/api/v1/logs/latest?source=ansible&lines=50' | jq -r .logs
  ```
- **`python-fastapi-mssql/logs/app.log`** -- the FastAPI application log.
  This only has terse one-line request events and Python tracebacks on
  failure, *not* the Ansible command output -- check `ansible.log` for that.
  ```bash
  tail -f python-fastapi-mssql/logs/app.log
  ```
- **SQL Server's own error log for VM1's instance** -- the most useful
  thing to check for install/restore/Always On issues on this host, since
  it's SQL Server itself reporting what happened (HADR state changes,
  endpoint/certificate errors, AG join attempts, etc.):
  ```bash
  sudo tail -100 /var/opt/mssql/log/errorlog
  ```
  Older logs roll to `errorlog.1`, `errorlog.2`, etc. in the same directory.
- **The one-off deployment summary** written by `site.yml`'s `post_tasks`
  after each install run:
  ```bash
  cat /tmp/mssql_deployment_vm1.txt
  ```
- For more verbose Ansible output on future runs, raise `ANSIBLE_VERBOSE` in
  `.env` (e.g. to `3` for `-vvv`) -- this affects `ansible.log` too.

### On VM2 -- genuinely remote, SSH required
- SQL Server's error log (same relevance as VM1's, for VM2's replica):
  ```bash
  ssh devops@192.168.70.130 'sudo tail -100 /var/opt/mssql/log/errorlog'
  ```
- Deployment summary:
  ```bash
  ssh devops@192.168.70.130 'cat /tmp/mssql_deployment_vm2.txt'
  ```

## 10. Push to GitLab and GitHub
From the workspace root:

```bash
cd /c/Users/mozy/devops
git status
git add .
git commit -m "Add FastAPI Ansible integration and lab runbook"
git push gitlab main
git push github main
```

If the remotes are not set yet:

```bash
git remote add gitlab https://gitlab.com/mozahidhossaingitlab-group/my-devops-project.git
git remote add github https://github.com/Mozahid84/my-devops-project.git
```
