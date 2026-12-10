# Session Handoff: DevOps DB labs (MSSQL AG + Oracle Data Guard + MySQL replication)

Last updated **2026-12-06**. Start here when picking the work up in a new
Claude Code session (any shell). Detailed history lives in the guides linked
below. This file is the map.

## Resume in a new terminal (PowerShell or anything else)

```powershell
cd C:\Users\mozy\devops
claude --continue      # reopen the most recent conversation for this folder
claude --resume        # ...or pick one from the list
claude                 # ...or start fresh: project memory + this file give the context
```

A fresh session in `C:\Users\mozy\devops` automatically loads:
- the project memory in `%USERPROFILE%\.claude\projects\C--Users-mozy-devops\memory\`
  (lab topology, the state of both labs, working preferences);
- `CLAUDE.md`.

Then point it at this file. Helper scripts for driving the VMs from Windows
are in `.claude-local\` (local only, git-excluded; see its README).

## Lab map

| VM | IP | What runs there |
|---|---|---|
| devops_VM1 | 192.168.70.129 | SQL Server 2019 **AG1 primary**, MSSQL controller: `mssql-api.service` → http://192.168.70.129:8000/api/docs |
| devops_VM2 | 192.168.70.130 | SQL Server 2019 **AG1 secondary** |
| devops_VM3 | 192.168.70.131 | Oracle 19c **DG primary `orcl_p`**, Oracle controller: `oracle-dg-api.service` → http://192.168.70.131:8001/api/docs |
| devops_VM4 | 192.168.70.132 | Oracle 19c **DG physical standby `orcl_s`** |
| devops_VM5 | 192.168.70.133 | MySQL 8.4.10 **replication source**, MySQL controller: `mysql-api.service` → http://192.168.70.133:8002/api/docs |
| devops_VM6 | 192.168.70.134 | MySQL 8.4.10 **replica** (`super_read_only`) |

All six: CentOS 8.5, 2 vCPU, user `devops` with sudo; 4 GB RAM (VM5/VM6: 3 GB). Databases and
APIs start by themselves after a reboot. Credentials: see `.env` /
`.env.example` / role defaults (never written in docs; the GitHub mirror is
public).

## State at handoff

**Oracle Data Guard** (`python-fastapi-oracle-dg/`): healthy and fully
automated.
- Build: `POST /deploy/full-dg`, idempotent; it also rebuilds after a
  teardown.
- DR: `/dr-prep`, `/switchover?target=`, `/failover?target=` (split-brain
  guard), `/reinstate?target=`, `/sync-rebuild?target=&force=` (standby-only
  rebuild: restart apply → reinstate → re-duplicate that host; never touches
  the primary).
- Reverse path: `/teardown` (level 1), `/rewind`, `/reset-baseline`
  (level 2).
- Read-only: `GET /rewind-plan`.

Everything was live-tested, including a forced-failover drill (zero data
loss) and a rebuild from bare VMs. SQL Developer connections are in
`python-fastapi-oracle-dg/tools/sqldeveloper/`; DG1/DG2 follow the primary.

**MSSQL AG** (`python-fastapi-mssql/`): AG1 healthy (VM1 primary, VM2
secondary, AdventureWorks SYNCHRONIZED). 2026-12-05:
- the API now runs as a service (SELinux `bin_t` fix), single worker
- 409 guard on every operation
- VM1 disk cleaned up; VM1/VM2 at 4 GB RAM, VMware snapshot chains
  consolidated
- SSMS group `MSSQL_AG_Lab` registered on Windows

Decided by the user: no AG listener and no AWX work for now.

**MySQL replication** (`python-fastapi-mysql/`, 2026-12-06): built and
live-tested. `POST /deploy/full-repl` runs site → XtraBackup seed (streamed)
→ GTID replication over TLS → validate. It's idempotent. Steps:
`/install`, `/backup?force_reseed=`, `/replication`, `/validate`. Remote
admin `dba` for MySQL Workbench (connections added). **DR is built and
drilled**: `/repl-status`, `/switchover?target=`, `/failover?target=` (split-brain
guard), `/rejoin?target=` (fence + errant-GTID check; else `/backup?force_reseed=true`),
`/sync-rebuild?target=` (picks NONE / start threads / re-point / XtraBackup reseed itself, escalates).
Every playbook detects the live source, so the source may be vm6. Check `/repl-status` first.
Reverse path built 2026-12-10: `/teardown` (level 1), `/rewind` (teardown + full-repl),
`/reset-baseline` (level 2, bare VMs), `/rewind-plan`. Proven by reset-baseline → full-repl.
The MySQL lab tracker is complete; Workbench connections added by the user.

## Open items

| Item | Notes |
|---|---|
| Consolidate the VMware snapshot on VM3/VM4 | Proven method: VM off → back up folder → `vmrun snapshot` + `vmrun deleteSnapshot` |
| Delete `D:\VMware VMs\_backup_20261205\` | ~40 GB backup of VM1/VM2 taken before consolidation; remove once happy |
| Reset the oracle OS password on VM3/VM4 | The level-2 reset recreated the user: `sudo passwd oracle` |
| Optional | Fast-Start Failover observer; MSSQL readable secondary; Agent XPs on VM2 |

## Where the detail is

| Topic | Doc |
|---|---|
| Oracle build: journal #1–57, snapshot, lessons, tracker, log reference, SQL Developer | `docs/guides/oracle-fastapi-build-from-scratch.md` |
| Oracle switchover/failover/reinstate + drill results | `docs/guides/oracle-dataguard-failover-implementation.md` |
| Oracle teardown / rewind / reset-baseline | `docs/guides/oracle-rewind-and-teardown-implementation.md` |
| Oracle DR sync / standby rebuild (paths NONE/A/B/C, live results) | `docs/guides/oracle-dataguard-sync-rebuild-implementation.md` |
| MySQL build: journal, changes from plan, snapshot, lessons, tracker, logs, Workbench | `docs/guides/mysql-fastapi-build-from-scratch.md` |
| MySQL DR: switchover/failover/rejoin design, code, drill results | `docs/guides/mysql-replication-failover-implementation.md` |
| MySQL DR: sync-rebuild paths, code, 8 live scenarios | `docs/guides/mysql-replication-sync-rebuild-implementation.md` |
| MySQL teardown / rewind / reset-baseline, code, live results | `docs/guides/mysql-rewind-and-teardown-implementation.md` |
| MSSQL changes, operations, SSMS | `python-fastapi-mssql/CHANGELOG.md`, `python-fastapi-mssql/RUNBOOK.md` |
| Repo conventions | `CLAUDE.md` |

Git: work on `main`, push to both remotes (`gitlab` = source of truth,
`github` = public mirror).
