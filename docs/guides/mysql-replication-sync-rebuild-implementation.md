# MySQL Replication Sync Rebuild — Implementation Guide

> **Status: built and live-tested on 2026-12-06** on `devops_VM5` /
> `devops_VM6` (MySQL 8.4.10, XtraBackup 8.4.0-8), through
> `python-fastapi-mysql` (`mysql-api.service`, :8002 on VM5). Commits
> `e3dc47f` and `630c244`. The code listings are copied from the repo, and
> all 8 test scenarios below ran for real.
>
> This guide is the counterpart of
> [`mysql-replication-failover-implementation.md`](mysql-replication-failover-implementation.md).
> Failover moves the source role; sync-rebuild makes the *other* host a
> healthy, in-sync replica again, whatever state it is in. It has the same
> shape as the Oracle lab's `/sync-rebuild` (paths NONE/A/B/C) and
> [`mssql-dr-sync-rebuild-implementation.md`](mssql-dr-sync-rebuild-implementation.md).

## Design thinking

**One endpoint, and it picks the cheapest safe repair:
`POST /deploy/sync-rebuild?target=vm5|vm6[&force_reseed=true]`.** `target`
is the broken or stale host. The other host must be the live source
(writable and not a replica), or the call refuses. Every path ends with
`validate.yml`.

| Path | When (checked in this order) | Repair | Data copied |
|---|---|---|---|
| **C** | `force_reseed=true` | XtraBackup reseed source → target | full (~72 MB, seconds) |
| **C** | target mysqld won't start (dead or corrupt datadir) | reseed | full |
| **C** | **errant GTIDs**: `GTID_SUBTRACT(target, source) <> ''` | reseed | full |
| **C** | **purged gap**: `GTID_SUBTRACT(source.gtid_purged, target) <> ''`. The source no longer has binlogs the target needs, so auto-position would fail with 1236 | reseed | full |
| **C** | SQL thread error (e.g. 1032 row not found: drift that GTIDs can't see) | reseed | full |
| **C** | IO error 1236/13114 (source can't serve the binlog) | reseed | full |
| **NONE** | pointed at the source, IO and SQL both `Yes` | nothing (validate only) | — |
| **A** | pointed at the source, threads stopped, no errors | `START REPLICA` | none |
| **B** | not replicating from the source (the old primary after a failover, `RESET REPLICA ALL`, pointed elsewhere) | fence + `CHANGE REPLICATION SOURCE` (TLS, auto-position) | none |
| **A/B → C** | A or B didn't bring both threads up (a probe afterwards) | **escalate** to the reseed | full |

All the checks come from MySQL itself (GTID set arithmetic and replica
status), so there's no guessing. `GTID_SUBTRACT` answers two questions:
- does the target have something the source doesn't?
- does the target still need something the source threw away?

**Why it's a separate endpoint when `/rejoin` and `/backup?force_reseed`
exist.** Those two are the building blocks, and you have to pick the right
one yourself. `/sync-rebuild` does the choosing. It also covers what they
don't:
- a dead datadir (it starts mysqld and treats "won't start" as the answer)
- the purged-binlog gap
- SQL-thread drift
- stopped threads
- run-time escalation

`/rejoin` stays as the strict variant: it refuses rather than reseeds.

**The target is fenced first.** If mysqld is down it is started, then
`super_read_only=ON` is set at once, before any decision. An old primary
that came back writable stops accepting writes immediately, so it can't
pick up new errant transactions while it is being repaired.

**No `topology.yml` here, unlike every other playbook.** Topology refuses
on split-brain, and repairing a stale writable old primary is exactly what
this endpoint is for. The caller names the stale host. The other host must
pass the "writable, not a replica" check.

**Escalation runs in lockstep, without `block`/`rescue`.** The first
version wrapped A/B in a `block` with a `rescue` section that set
`rb_escalated`. Under Ansible's linear strategy, a host running `rescue`
tasks and a host that finished the block **don't stay in step**. The source
evaluated "escalate?" before the target's rescue had set it, so it decided
"no reseed" and skipped the stream. Meanwhile the target restored **the
previous seed still in `/backup/xtrabackup`**, rolling it back to old data
(T8 below). Two fixes followed:
1. The A/B attempt is non-fatal: `replication.yml`'s wait task gets
   `ignore_errors` when `repl_wait_strict=false`. Then **one probe** of the
   target decides, with all hosts in lockstep.
2. `restore.yml` refuses any backup the source didn't stream successfully
   **in this run** (`hostvars[source].xb_stream is succeeded`). After a
   restore it **empties** `backup_dir`, so a stale seed can't be picked up
   later by any path.

**An extra-var called `force_reseed` would break path C.** Extra-vars beat
the `include_tasks` vars that path C uses (`force_reseed: true`). So the
API passes the user's choice as `rebuild_force_reseed`.

## Stage-by-stage code

### `ansible/roles/mysql_repl/tasks/sync_rebuild.yml`

```yaml
---
# DR sync / rebuild: bring rebuild_target back as a healthy, in-sync replica
# of the current source using the CHEAPEST SAFE repair. Runs on both hosts;
# rebuild_target (extra-var) = the broken / stale host, the other host must be
# the live source (writable, not a replica).
#
# Decision (MySQL-native, from GTID sets and replica status -- no guessing):
#   NONE  target already replicates from the source, both threads running
#   A     still pointed at the source, threads stopped, no errors   -> START REPLICA
#   B     not replicating from the source (old primary after a      -> fence + CHANGE REPLICATION
#         failover, RESET REPLICA ALL, pointed elsewhere)              SOURCE (no data copied)
#   C     reseed with XtraBackup source -> target when ANY of:
#           - rebuild_force_reseed=true
#           - target mysqld won't start (broken datadir)
#           - errant GTIDs:  GTID_SUBTRACT(target, source) <> ''   (target has commits the source lacks)
#           - purged gap:    GTID_SUBTRACT(source.gtid_purged, target) <> ''
#                            (source no longer has the binlogs the target needs -> auto-position fails, 1236)
#           - SQL thread error (data drift GTIDs can't see, e.g. 1032 row not found)
#           - IO error 1236/13114 (source can't serve the binlog)
#         and as an ESCALATION when A or B fails at run time (rescue).
# Every path ends with validate.yml (marker row source -> target).
#
# Deliberately NOT topology.yml: that refuses on split-brain, and fixing a
# stale writable old primary is exactly what this is for -- the caller names it.

- name: Require rebuild_target
  assert:
    that:
      - rebuild_target is defined
      - "rebuild_target in groups['mysql_servers']"
    fail_msg: "Pass -e rebuild_target=vm5|vm6 (the host to resync/rebuild as a replica)."
  run_once: true
  tags: [sync_rebuild]

- name: Name the source
  set_fact:
    rb_source: "{{ (groups['mysql_servers'] | difference([rebuild_target])) | first }}"
  tags: [sync_rebuild]

- name: The source must be up, writable and not a replica
  shell: |
    mysql -N -e "SELECT CONCAT('RO=', @@read_only + @@super_read_only)"
    echo "REPLICA_ROWS=$(mysql -e 'SHOW REPLICA STATUS\G' | grep -c Source_Host)"
    mysql -N -e "SELECT CONCAT('EXEC=', REPLACE(@@gtid_executed, CHAR(10), ''))"
    mysql -N -e "SELECT CONCAT('PURGED=', REPLACE(@@gtid_purged, CHAR(10), ''))"
  register: rb_sstate
  changed_when: false
  failed_when: rb_sstate.rc != 0 or 'RO=0' not in rb_sstate.stdout or 'REPLICA_ROWS=0' not in rb_sstate.stdout
  when: inventory_hostname == rb_source
  tags: [sync_rebuild]

# A stopped (crashed, or stopped after a failover) target is started so it can
# be inspected; if it won't start, that is itself the answer (path C).
- name: Start mysqld on the target if it is down
  shell: |
    systemctl is-active --quiet mysqld || timeout 150 systemctl start mysqld || true
    systemctl is-active mysqld || true
  register: rb_start
  changed_when: false
  when: inventory_hostname == rebuild_target
  tags: [sync_rebuild]

- name: Fence the target read-only straight away (no writes while it is being repaired)
  shell: |
    mysql -N -e "SELECT 1" >/dev/null 2>&1 || { echo DOWN; exit 0; }
    if [ "$(mysql -N -e 'SELECT @@super_read_only')" != "1" ]; then
      mysql -e "SET PERSIST read_only = ON; SET PERSIST super_read_only = ON;" && echo FENCED
    fi
  register: rb_fence
  changed_when: "'FENCED' in rb_fence.stdout"
  when: inventory_hostname == rebuild_target
  tags: [sync_rebuild]

- name: Target state
  shell: |
    if ! mysql -N -e "SELECT 1" >/dev/null 2>&1; then echo "UP=no"; exit 0; fi
    echo "UP=yes"
    mysql -N -e "SELECT CONCAT('EXEC=', REPLACE(@@gtid_executed, CHAR(10), ''))"
    mysql -e "SHOW REPLICA STATUS\G" | awk -F': ' '/^ *(Source_Host|Replica_IO_Running|Replica_SQL_Running|Last_IO_Errno|Last_SQL_Errno|Last_SQL_Error):/{sub(/^ +/, "", $1); print $1 "=" $2}'
  register: rb_tstate
  changed_when: false
  when: inventory_hostname == rebuild_target
  tags: [sync_rebuild]

- name: Parse the target state (key=value lines -> dict)
  set_fact:
    rb_t: >-
      {%- set d = {} -%}{%- for l in rb_tstate.stdout_lines if '=' in l -%}{%- set _ = d.update({l.split('=', 1)[0]: l.split('=', 1)[1]}) -%}{%- endfor -%}{{ d }}
  when: inventory_hostname == rebuild_target
  tags: [sync_rebuild]

- name: Parse the source state
  set_fact:
    rb_s: >-
      {%- set d = {} -%}{%- for l in rb_sstate.stdout_lines if '=' in l -%}{%- set _ = d.update({l.split('=', 1)[0]: l.split('=', 1)[1]}) -%}{%- endfor -%}{{ d }}
  when: inventory_hostname == rb_source
  tags: [sync_rebuild]

- name: GTID comparison on the source (errant on target / purged gap)
  shell: |
    mysql -N -e "SELECT CONCAT('ERRANT=', GTID_SUBTRACT('{{ hostvars[rebuild_target].rb_t.EXEC }}', '{{ rb_s.EXEC }}'))"
    mysql -N -e "SELECT CONCAT('MISSING=', GTID_SUBTRACT('{{ rb_s.PURGED }}', '{{ hostvars[rebuild_target].rb_t.EXEC }}'))"
  register: rb_cmp
  changed_when: false
  when: inventory_hostname == rb_source and hostvars[rebuild_target].rb_t.UP == 'yes'
  tags: [sync_rebuild]

- name: Parse the comparison
  set_fact:
    rb_c: >-
      {%- set d = {} -%}{%- for l in rb_cmp.stdout_lines if '=' in l -%}{%- set _ = d.update({l.split('=', 1)[0]: l.split('=', 1)[1]}) -%}{%- endfor -%}{{ d }}
  when: inventory_hostname == rb_source and rb_cmp.stdout_lines is defined
  tags: [sync_rebuild]

- name: Decide the repair path
  set_fact:
    rb_path: >-
      {%- set t = hostvars[rebuild_target].rb_t -%}
      {%- set c = hostvars[rb_source].rb_c | default({}) -%}
      {%- set errant = c.ERRANT | default('') -%}
      {%- set missing = c.MISSING | default('') -%}
      {%- set src = t.Source_Host | default('') -%}
      {%- set io = t.Replica_IO_Running | default('') -%}
      {%- set sql = t.Replica_SQL_Running | default('') -%}
      {%- set io_errno = t.Last_IO_Errno | default('0') -%}
      {%- set sql_errno = t.Last_SQL_Errno | default('0') -%}
      {%- if rebuild_force_reseed | default(false) | bool -%}C: forced (rebuild_force_reseed=true)
      {%- elif t.UP != 'yes' -%}C: target mysqld will not start (systemd: {{ hostvars[rebuild_target].rb_start.stdout_lines | last | default('?') }})
      {%- elif errant -%}C: errant GTIDs on the target: {{ errant }}
      {%- elif missing -%}C: source has purged binlogs the target still needs: {{ missing }}
      {%- elif sql_errno not in ['', '0'] -%}C: SQL thread error {{ sql_errno }} (data drift: {{ t.Last_SQL_Error | default('') | truncate(120) }})
      {%- elif io_errno in ['1236', '13114'] -%}C: source cannot serve the binlog (IO error {{ io_errno }})
      {%- elif src == hostvars[rb_source].ansible_host and io == 'Yes' and sql == 'Yes' -%}NONE: already in sync
      {%- elif src == hostvars[rb_source].ansible_host -%}A: pointed at the source, threads stopped (IO={{ io }} SQL={{ sql }})
      {%- else -%}B: not replicating from {{ rb_source }} (source_host='{{ src }}')
      {%- endif -%}
  tags: [sync_rebuild]

- name: Show the decision
  debug:
    msg: "sync-rebuild {{ rebuild_target }} <- {{ rb_source }}: PATH {{ rb_path }}"
  run_once: true
  tags: [sync_rebuild]

# ---- A / B: no data movement; if it doesn't come up, escalate to C --------
# Deliberately not a block with a rescue section: under the linear strategy a
# host running rescue tasks and a host that finished the block are not kept
# in step -- the source evaluated the escalation BEFORE the target had set it,
# skipped the stream, and the target restored a STALE backup (found live
# 2026-12-06, test T8). Instead the attempt is non-fatal and one probe of the
# target decides, with all hosts in lockstep.
- name: Path A -- restart the replica threads
  shell: mysql -e "START REPLICA;"
  when: inventory_hostname == rebuild_target and rb_path.startswith('A')
  changed_when: true
  tags: [sync_rebuild]

- name: Path A/B -- (re)point at the source, read-only, wait for both threads (non-fatal)
  include_tasks: replication.yml
  vars:
    repl_source_host: "{{ rb_source }}"
    repl_replica_host: "{{ rebuild_target }}"
    repl_wait_strict: false
  when: rb_path[0] in ['A', 'B']
  tags: [sync_rebuild]

- name: Did path A/B work? (probe the target)
  shell: mysql -e "SHOW REPLICA STATUS\G" | grep -E "Source_Host|Replica_IO_Running:|Replica_SQL_Running:|Last_IO_Error:|Last_SQL_Error:" || true
  register: rb_after
  changed_when: false
  when: inventory_hostname == rebuild_target and rb_path[0] in ['A', 'B']
  tags: [sync_rebuild]

- name: Final decision (C, or escalated from A/B)
  set_fact:
    rb_reseed: >-
      {%- set a = hostvars[rebuild_target].rb_after.stdout | default('') -%}
      {{ rb_path.startswith('C')
         or (rb_path[0] in ['A', 'B']
             and not (('Source_Host: ' ~ hostvars[rb_source].ansible_host) in a
                      and 'Replica_IO_Running: Yes' in a and 'Replica_SQL_Running: Yes' in a)) }}
  tags: [sync_rebuild]

- name: Show escalation
  debug:
    msg: "Path {{ rb_path[0] }} failed at run time ({{ hostvars[rebuild_target].rb_after.stdout_lines | default([]) | map('trim') | select('search', 'Error: .') | list | join(' ') | truncate(200) }}) -> ESCALATING to C (XtraBackup reseed {{ rb_source }} -> {{ rebuild_target }})"
  when: rb_reseed | bool and not rb_path.startswith('C')
  run_once: true
  tags: [sync_rebuild]

# ---- C: XtraBackup reseed, source -> target (same tasks as /backup) --------
- name: Path C -- stream a fresh XtraBackup of the source into the target
  include_tasks: backup.yml
  vars:
    repl_source_host: "{{ rb_source }}"
    repl_replica_host: "{{ rebuild_target }}"
    force_reseed: true
  when: rb_reseed | bool
  tags: [sync_rebuild]

- name: Path C -- prepare, restore, gtid_purged, fence
  include_tasks: restore.yml
  vars:
    repl_source_host: "{{ rb_source }}"
    repl_replica_host: "{{ rebuild_target }}"
    force_reseed: true
  when: rb_reseed | bool
  tags: [sync_rebuild]

- name: Path C -- start replication
  include_tasks: replication.yml
  vars:
    repl_source_host: "{{ rb_source }}"
    repl_replica_host: "{{ rebuild_target }}"
  when: rb_reseed | bool
  tags: [sync_rebuild]

# ---- every path -----------------------------------------------------------
- name: Verify end to end
  include_tasks: validate.yml
  vars:
    repl_source_host: "{{ rb_source }}"
    repl_replica_host: "{{ rebuild_target }}"
  tags: [sync_rebuild]

- name: Display result
  debug:
    msg: >-
      sync-rebuild complete: {{ rebuild_target }} is an in-sync replica of {{ rb_source }}.
      Path {{ 'C (escalated from ' ~ rb_path[0] ~ ')' if (rb_reseed | bool and not rb_path.startswith('C')) else rb_path }}
  run_once: true
  tags: [sync_rebuild]
```

### `ansible/playbooks/sync_rebuild.yml`

```yaml
---
# Both hosts; -e rebuild_target=vm5|vm6 [rebuild_force_reseed=true] (the API passes them).
- name: "DR sync/rebuild: resync or reseed rebuild_target as a replica of the current source"
  hosts: mysql_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run sync_rebuild tasks
      include_role:
        name: mysql_repl
        tasks_from: sync_rebuild.yml
```

### Changes to shared tasks

- `replication.yml`: the wait for both threads has
  `ignore_errors: "{{ not (repl_wait_strict | default(true) | bool) }}"`.
  It stays strict everywhere except sync-rebuild.
- `restore.yml`:
  - "Refuse to restore a backup that was not streamed in this run" comes
    before `--prepare`
  - "Empty the consumed backup" comes after the fence

### API

`app/deployer.py`:
```python
    def deploy_sync_rebuild(self, task_id: str, target: str, force_reseed: bool = False) -> None:
        # rebuild_force_reseed, not force_reseed: an extra-var named force_reseed
        # would beat the playbook's own include vars for the reseed step.
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "sync_rebuild.yml", extra_vars={**self._build_extra_vars(), "rebuild_target": target,
                                            "rebuild_force_reseed": bool(force_reseed)}))
```

`app/routes/deploy.py`: `POST /api/v1/deploy/sync-rebuild?target=vm5|vm6&force_reseed=false`
(`400` for any other target, `409` while another task runs). The tests
(27 in total) cover:
- the target and `rebuild_force_reseed` passthrough
- every path present
- no `rescue` in the file
- the stale-backup guard

## Run it

```bash
API=http://192.168.70.133:8002/api/v1/deploy
curl -X POST "$API/sync-rebuild?target=vm6"                   # usually: the replica
curl -X POST "$API/sync-rebuild?target=vm5"                   # after a failover: the old primary
curl -X POST "$API/sync-rebuild?target=vm6&force_reseed=true" # always reseed
curl -s $API/history | jq '.executions[0] | {operation,status,error}'
# the decision, on VM5:
grep -o 'sync-rebuild [a-z0-9]* <- [a-z0-9]*: PATH [^"]*' ~/devops/my-devops-project/python-fastapi-mysql/logs/ansible.log | tail -1
```

In Swagger (http://192.168.70.133:8002/api/docs), open **POST
/deploy/sync-rebuild** → Try it out → set `target` → Execute. Then poll
**GET /deploy/history**.

## Live tests (2026-12-06), each with an independent check afterwards

| # | Broken how | Decision | Result |
|---|---|---|---|
| T1 | Healthy pair | **NONE**: already in sync | ✅ validate only |
| T2 | `STOP REPLICA` on vm6 | **A**: threads stopped | ✅ IO/SQL Yes, lag 0 |
| T3 | Drift: deleted row id=1 on vm6 with `sql_log_bin=0`, then updated it on vm5. SQL thread stopped with **1032** | **C**: SQL thread error 1032 | ✅ reseeded (new UUID), 15 = 15 rows, row 1 back |
| T4 | Replica stopped, write on vm5, `FLUSH` + `PURGE BINARY LOGS BEFORE NOW()` | **A** (correct: the purge skipped the just-rotated log, timestamp in the same second, so nothing was missing) | ✅ |
| T4b | Same, with `PURGE BINARY LOGS TO '<current>'` | **C**: source purged `cded676f…:21` | ✅ reseeded, 20 = 20 rows |
| T5 | vm6 mysqld stopped, `mysql.ibd` moved away, so it won't start | **C**: target mysqld will not start (systemd: failed) | ✅ datadir rebuilt |
| T6 | SIGKILL + stop vm5, `failover?target=vm6`, then sync-rebuild vm5 **while still down** | **B**: not replicating from vm6 | ✅ started, fenced, replica of vm6, same UUID (no copy) |
| T7 | Errant write on vm5 | **C**: errant GTIDs `cded676f…:29` | ✅ **reverse** reseed vm6 → vm5, errant row gone |
| T8 | Replica stopped, write on vm6, the binlog **file deleted from disk** (not PURGEd, so `gtid_purged` doesn't show it) | **A**, which failed at run time | ❌ escalation race: vm6 skipped the stream, vm5 **restored T7's stale seed**. Fixed in `630c244` |
| — | Repair of that state | **C**: IO error 13114 | ✅ |
| T8b | Same as T8, after the fix | **A**, failed with 1236 "Could not open log file", then **ESCALATING to C** | ✅ fresh stream, 29 = 29 rows, `failed=0 ignored=1` |
| end | Index cleanup (`PURGE BINARY LOGS TO`), `switchover?target=vm5`, `full-repl` rerun | — | ✅ vm5 source, vm6 replica, 31 = 31 rows, identical GTIDs, `changed=0` (except validate's marker row) |

## Verification by hand

```bash
sudo mysql -e "SELECT @@read_only, @@super_read_only, @@server_uuid, REPLACE(@@gtid_executed, CHAR(10), '')"
sudo mysql -e "SHOW REPLICA STATUS\G" | grep -E "Source_Host|Replica_IO_Running:|Replica_SQL_Running:|Last_IO_Errno|Last_SQL_Errno|Seconds_Behind"
sudo ls -A /backup/xtrabackup     # empty after any reseed
```

After a path C repair the target has a new `server_uuid`. This is
intended (`auto.cnf` is removed). It's why `gtid_executed` gains an extra
UUID each time a host that was reseeded later becomes the source.

## What could still go wrong (learning notes)

- **Both hosts dead or diverged.** Sync-rebuild needs one good source.
  With none, rebuild from a backup or `full-repl` on a clean pair
  (teardown/rewind is the next item on the tracker).
- **A reseed drops whatever only the target had.** That's the point for
  errant transactions, but look at them first if they could be real data:
  the decision line prints the errant GTID set. The row data is gone once
  the reseed has run.
- **The A/B attempt waits up to 90 s** (18 × 5 s) before escalating. That's
  fine in a lab. Production would watch for `Last_IO_Errno` and stop
  waiting early.
- **Drift that doesn't break replication is invisible.** A row changed on
  the replica with `sql_log_bin=0` and never touched again on the source
  causes no error. Only a checksum tool (`pt-table-checksum`) would find
  it. The lab doesn't run one.
