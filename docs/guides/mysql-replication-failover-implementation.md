# MySQL Replication Failover — Implementation Guide

> **Status: built and live-tested on 2026-12-06** against `devops_VM5`
> (192.168.70.133) / `devops_VM6` (192.168.70.134), MySQL 8.4.10 with GTID
> replication, through `python-fastapi-mysql` (`mysql-api.service`, :8002 on
> VM5). Commits `b56ab0c`, `5a1ad8a`, `961686e`. The code listings below are
> copied from the repo, and the drill results are real.
>
> This guide extends the replication pair from
> [`mysql-fastapi-build-from-scratch.md`](mysql-fastapi-build-from-scratch.md)
> with DR role transitions:
> - **switchover**: planned, zero data loss, both directions
> - **failover**: forced, used when the source is down
> - **rejoin**: brings an old source back as a replica
> - **repl-status**: read-only status
> - **live topology detection** in every playbook
>
> Its counterparts are
> [`mssql-dr-failover-implementation.md`](mssql-dr-failover-implementation.md)
> and
> [`oracle-dataguard-failover-implementation.md`](oracle-dataguard-failover-implementation.md).

## Design thinking

**MySQL replication has no failover command.** `ALTER AVAILABILITY GROUP …
FAILOVER` and `dgmgrl SWITCHOVER TO` work because a broker or cluster layer
knows both replicas. Plain GTID replication has no such layer:
- A replica is just a server that ran `START REPLICA`.
- Promoting it means `STOP REPLICA; RESET REPLICA ALL` and making it writable.
- Turning the old source into a replica means `CHANGE REPLICATION SOURCE`
  pointed the other way.

The playbooks do every one of these steps explicitly, on both hosts in one
play. So `target` is passed as an extra-var, not as `--limit`.

**Which server is the source?** The answer comes from the live servers,
not from the inventory (`topology.yml`, added to every playbook). The
source is *the one writable server that is not itself a replica and holds
the `repl` account* (the account rule was added 2026-12-10: a fresh or torn-down
pair is two writable servers without it, which is not split-brain). Without
this check, a rerun of `full-repl` after a switchover would have pointed
vm6 back at vm5 (the role default), breaking the pair. The check
recognises three cases:
- **Two writable servers** = split-brain. Every playbook refuses to run and
  points at `/rejoin`.
- **MySQL not running anywhere** = a fresh build. The defaults (vm5 → vm6)
  apply.
- **Explicit `-e repl_source_host=`** overrides the detection.

**A switchover waits for an exact GTID catch-up, not for a lag value.**
The plan was to "lock the old source, wait for `Seconds_Behind_Source=0`".
That value is a coarse, timestamp-based estimate. The build does this instead:
1. Lock the old source (`SET PERSIST super_read_only=ON`).
2. Read its final `gtid_executed`.
3. On the target, run `WAIT_FOR_EXECUTED_GTID_SET(<that set>, 120)`. A
   result of `0` proves every transaction is applied.
4. Only then promote the target.

If anything fails before the promotion, a `rescue` unlocks the old source
again, so the pair is never left with no writable server.

**Failover has a split-brain guard.** This mirrors the Oracle lab. Before
promoting, the target probes the old source over the network as `dba`
(root is localhost-only).
- If the old source still answers with `read_only=0`, the failover is
  refused with "use /switchover".
- If it is unreachable (connection refused or timeout), promotion
  proceeds.

The target first applies everything it already **retrieved** (relay log →
`WAIT_FOR_EXECUTED_GTID_SET`). Only transactions the dead source never
shipped are lost (plain async replication).

**Rejoin instead of "just start it".** A failed source that is started
again comes back **writable**, because `read_only=0` is persisted in
`mysqld-auto.cnf`. The drill showed exactly that. `/rejoin?target=` then
does three things:
1. Fences the host at once (`super_read_only`).
2. Runs an errant-transaction check:
   `GTID_SUBTRACT(target_gtid, source_gtid)` must be empty.
3. Re-points the host via `replication.yml` and runs `validate.yml`.

If the host has errant GTIDs, it stays fenced and the answer is a reseed
(`POST /deploy/backup?force_reseed=true`). Topology detection makes that
reseed run in the right direction, now vm6 → vm5. For a one-call version that picks between re-point and reseed by itself (and
also handles stopped threads, SQL drift, purged binlogs and a dead datadir), use
`/sync-rebuild?target=`. See
[`mysql-replication-sync-rebuild-implementation.md`](mysql-replication-sync-rebuild-implementation.md).

**The errant check lives in `replication.yml` too.** In the drill,
`/replication` re-pointed a diverged vm5 at vm6 and reported **success**.
Replication runs happily over diverged data. Every path that points a
replica at a source now refuses in that case.

**`repl_status.yml` is separate from `validate.yml`.** `validate` writes
a marker row. `repl-status` changes nothing, so it is safe in the middle of
an incident.

## What the live drill found (all fixed and committed)

| # | Found | Why it matters | Fix |
|---|---|---|---|
| 1 | Flow-list YAML `that: [a, x in groups['mysql_servers']]` doesn't parse: the inner `[` ends the flow list | The YAML-parse test from the build caught it before anything ran | Block lists |
| 2 | A restarted failed source is **writable** (persisted `read_only=0`) | Two writable servers | Every playbook detects split-brain and refuses; `/rejoin` fences |
| 3 | A **reverse reseed (vm6 → vm5) silently streamed nothing**: vm6 had no SSH key for vm5, and the task returned rc 0 because `set -o pipefail` without `-e` let the trailing `tail` decide the exit code | A "successful" seed that wasn't one. The `xtrabackup_binlog_info` assert caught it one task later | `set -eo pipefail` + `grep 'completed OK!'`; an **SSH key mesh** in `configure.yml` (each host's devops key authorized on every host) |
| 4 | `/replication` re-pointed a **diverged** replica and reported success | Silent data divergence | Errant-GTID guard in `replication.yml` (same as `rejoin.yml`) |
| 5 | After a reverse reseed the replica was **writable**: `mysqld-auto.cnf` (SET PERSIST) is in the datadir, so the seed copied the promoted source's `read_only=OFF` | Split-brain created by the repair itself | `restore.yml` deletes `mysqld-auto.cnf` (with `auto.cnf`) and fences the replica right after `gtid_purged` |

## Stage-by-stage code

### `ansible/roles/mysql_repl/tasks/topology.yml`

```yaml
---
# Detect the LIVE replication direction and set repl_source_host /
# repl_replica_host from it, instead of trusting the role defaults (vm5 ->
# vm6). After a switchover/failover vm6 is the source; without this, a later
# full-repl/backup/replication/site run would quietly re-point everything
# back to vm5 and break the topology.
#
# Source = the one server that is writable (read_only=0), is not itself a
# replica, and holds the replication account (i.e. has actually been a source:
# replication_user.yml creates it on the source only, and it reaches a replica
# only through the seed). A freshly installed or torn-down pair has two
# writable servers WITHOUT it -- that is a fresh build, not split-brain
# (found 2026-12-10: /teardown -> /full-repl would otherwise refuse). Rules:
#   - MySQL not installed/answering on either host -> keep the defaults (fresh build)
#   - exactly one writable non-replica           -> that's the source
#   - two writable servers                         -> FAIL (split-brain: fence one first)
#   - none writable                                -> keep the defaults, warn
# Precedence: set_fact here overrides the role defaults; an explicit
# -e repl_source_host=... (extra-vars) still overrides set_fact.

- name: Probe this host's replication role
  shell: |
    if ! mysql -N -e "SELECT 1" >/dev/null 2>&1; then echo "STATE=down"; exit 0; fi
    ro=$(mysql -N -e "SELECT @@read_only + @@super_read_only")
    src=$(mysql -e "SHOW REPLICA STATUS\G" | awk -F': ' '/ Source_Host:/{print $2}')
    repl=$(mysql -N -e "SELECT COUNT(*) FROM mysql.user WHERE user='{{ mysql_repl_user }}'")
    echo "STATE=up RO=${ro} SOURCE=${src:-none} REPL=${repl}"
  register: topo_probe
  changed_when: false
  tags: [always, topology]

- name: Collect writable non-replica hosts
  set_fact:
    topo_sources: >-
      {{ ansible_play_hosts_all | map('extract', hostvars)
         | selectattr('topo_probe.stdout', 'search', 'STATE=up RO=0 SOURCE=none REPL=[1-9]')
         | map(attribute='inventory_hostname') | list }}
    topo_up: >-
      {{ ansible_play_hosts_all | map('extract', hostvars)
         | selectattr('topo_probe.stdout', 'search', 'STATE=up') | list | length }}
  tags: [always, topology]

- name: Refuse on split-brain (two writable servers)
  fail:
    msg: >-
      Split-brain: {{ topo_sources | join(' and ') }} are BOTH writable and not replicating.
      Fence the stale one first (POST /deploy/rejoin?target=<stale host> makes it read-only and
      re-points it), then retry.
  when: topo_sources | length > 1
  tags: [always, topology]

- name: Use the live direction when exactly one source is found
  set_fact:
    repl_source_host: "{{ topo_sources[0] }}"
    repl_replica_host: "{{ (groups['mysql_servers'] | difference([topo_sources[0]])) | first }}"
  when: topo_sources | length == 1
  tags: [always, topology]

- name: Show the direction in use
  debug:
    msg: >-
      topology: source={{ repl_source_host }} replica={{ repl_replica_host }}
      ({{ 'detected live' if (topo_sources | length == 1) else ('defaults -- MySQL not up on any host yet' if (topo_up | int) == 0 else 'defaults -- no writable non-replica found') }})
      | {{ ansible_play_hosts_all | map('extract', hostvars) | map(attribute='topo_probe.stdout') | list }}
  run_once: true
  tags: [always, topology]
```

### `ansible/roles/mysql_repl/tasks/switchover.yml`

```yaml
---
# PLANNED switchover, zero data loss. Runs on BOTH hosts (MySQL has no broker
# to coordinate the swap); switchover_target (extra-var) = the host that
# should END UP as the source. Direction-agnostic: failback is the same call
# with the other target.
#
#   1. live topology (topology.yml)   -> nothing to do if target is already the source
#   2. preconditions                  -> target replicates from the current source, both threads running
#   3. lock the old source            -> SET PERSIST super_read_only=ON (no new writes possible)
#   4. exact catch-up                 -> WAIT_FOR_EXECUTED_GTID_SET(<old source's gtid_executed>) on the target
#                                       (stronger than the plan's Seconds_Behind_Source=0)
#   5. promote the target             -> STOP REPLICA; RESET REPLICA ALL; read_only OFF
#   6. old source -> replica          -> replication.yml with the direction swapped (TLS, auto-position, read-only)
#   7. verify                         -> validate.yml (marker row new source -> new replica)
# If anything fails after step 3 while the target is NOT yet promoted, the
# old source is unlocked again (rescue), so the lab never ends up with no
# writable server.

- name: Require switchover_target
  assert:
    that:
      - switchover_target is defined
      - "switchover_target in groups['mysql_servers']"
    fail_msg: "Pass -e switchover_target=vm5|vm6 (the host that should become the source)."
  run_once: true
  tags: [switchover]

- name: Detect the live topology
  include_tasks: topology.yml
  tags: [switchover]

- name: Set old/new source for this switchover
  set_fact:
    so_old: "{{ repl_source_host }}"
    so_new: "{{ switchover_target }}"
  tags: [switchover]

- name: Nothing to do if the target is already the source
  debug:
    msg: "{{ so_new }} is already the source -- no switchover needed."
  when: so_old == so_new
  run_once: true
  tags: [switchover]

- name: Stop here when already switched
  meta: end_play
  when: so_old == so_new

- name: Preconditions -- target replicates from the current source with both threads running
  shell: mysql -e "SHOW REPLICA STATUS\G"
  register: so_pre
  changed_when: false
  failed_when: >-
    ('Source_Host: ' ~ hostvars[so_old].ansible_host) not in so_pre.stdout
    or 'Replica_IO_Running: Yes' not in so_pre.stdout
    or 'Replica_SQL_Running: Yes' not in so_pre.stdout
  when: inventory_hostname == so_new
  tags: [switchover]

- name: Switchover steps
  block:
    - name: Lock the old source (no new writes)
      shell: mysql -e "SET PERSIST super_read_only = ON;"
      when: inventory_hostname == so_old
      changed_when: true

    - name: Read the old source's final GTID set
      shell: mysql -N -e "SELECT REPLACE(@@gtid_executed, '\n', '')"
      register: so_final_gtid
      changed_when: false
      when: inventory_hostname == so_old

    - name: Wait until the target has applied every transaction of the old source
      shell: mysql -N -e "SELECT WAIT_FOR_EXECUTED_GTID_SET('{{ hostvars[so_old].so_final_gtid.stdout | trim }}', 120)"
      register: so_wait
      changed_when: false
      failed_when: so_wait.stdout | trim != '0'      # 0 = all applied, 1 = timeout
      when: inventory_hostname == so_new

    - name: Promote the target (detach + writable)
      shell: |
        mysql -e "STOP REPLICA; RESET REPLICA ALL; SET PERSIST super_read_only = OFF; SET PERSIST read_only = OFF;"
      when: inventory_hostname == so_new
      changed_when: true
  rescue:
    - name: Promotion failed -- unlock the old source again
      shell: mysql -e "SET PERSIST super_read_only = OFF; SET PERSIST read_only = OFF;"
      when: inventory_hostname == so_old
      changed_when: true

    - name: Fail with the reason
      fail:
        msg: "Switchover aborted before promotion; {{ so_old }} unlocked and still the source. {{ ansible_failed_result.msg | default('') }} {{ ansible_failed_result.stdout | default('') }}"
  tags: [switchover]

- name: Re-point the old source as a replica of the new one
  include_tasks: replication.yml
  vars:
    repl_source_host: "{{ so_new }}"
    repl_replica_host: "{{ so_old }}"
  tags: [switchover]

- name: Verify end to end
  include_tasks: validate.yml
  vars:
    repl_source_host: "{{ so_new }}"
    repl_replica_host: "{{ so_old }}"
  tags: [switchover]

- name: Display result
  debug:
    msg: "Switchover complete: {{ so_new }} is the source, {{ so_old }} replicates from it."
  run_once: true
  tags: [switchover]
```

### `ansible/roles/mysql_repl/tasks/failover.yml`

```yaml
---
# FORCED failover: the current source is DOWN. Only failover_target (the
# surviving replica) is changed. Plain async replication: transactions the
# old source committed but never shipped are lost -- the replica keeps
# everything it RETRIEVED (applied first, below).
#
# Split-brain guard (as in the Oracle lab): refuse if the old source still
# answers as a writable server. Use /switchover for a planned move. After a
# failover the old source must NOT simply be started again: it comes back
# writable (read_only=0 is persisted) -- use /rejoin to fence and re-point it.

- name: Require failover_target
  assert:
    that:
      - failover_target is defined
      - "failover_target in groups['mysql_servers']"
    fail_msg: "Pass -e failover_target=vm5|vm6 (the surviving replica to promote)."
  run_once: true
  tags: [failover]

- name: Name the old source
  set_fact:
    fo_old: "{{ (groups['mysql_servers'] | difference([failover_target])) | first }}"
  tags: [failover]

- name: Target state
  shell: |
    mysql -N -e "SELECT CONCAT('RO=', @@read_only + @@super_read_only)"
    mysql -e "SHOW REPLICA STATUS\G" | grep -E " (Source_Host|Retrieved_Gtid_Set|Replica_IO_Running|Replica_SQL_Running):" || echo "  NOT_A_REPLICA"
  register: fo_target
  changed_when: false
  when: inventory_hostname == failover_target
  tags: [failover]

- name: Nothing to do if the target is already a writable non-replica
  debug:
    msg: "{{ failover_target }} is already the source -- no failover needed."
  when: inventory_hostname == failover_target and 'RO=0' in fo_target.stdout and 'NOT_A_REPLICA' in fo_target.stdout
  tags: [failover]

- name: Stop here when already the source
  meta: end_host
  when: inventory_hostname != failover_target or ('RO=0' in fo_target.stdout and 'NOT_A_REPLICA' in fo_target.stdout)

# Probed from the target over the network, as the lab admin (root is
# localhost-only). Connection refused / timeout = old source is down = safe.
- name: Probe the old source (split-brain guard)
  shell: |
    MYSQL_PWD="$ADMIN_PW" timeout 15 mysql -h {{ hostvars[fo_old].ansible_host }} -u {{ mysql_admin_user }} \
      --connect-timeout=8 -N -e "SELECT CONCAT('OLD=up RO=', @@read_only + @@super_read_only)" 2>&1 || true
  environment:
    ADMIN_PW: "{{ mysql_admin_password }}"
  register: fo_probe
  changed_when: false
  no_log: true
  tags: [failover]

- name: Refuse while the old source is still up and writable
  fail:
    msg: >-
      Refusing FAILOVER to {{ failover_target }}: {{ fo_old }} is still reachable and WRITABLE
      ({{ fo_probe.stdout | trim }}). Promoting now would create two writable sources.
      Use POST /deploy/switchover for a planned move. For a drill, stop mysqld on {{ fo_old }} first.
  when: fo_probe.stdout is search('OLD=up RO=0')
  tags: [failover]

- name: Show the guard result
  debug:
    msg: "old source {{ fo_old }}: {{ (fo_probe.stdout | trim | regex_replace('ERROR [0-9]+ \\(HY000\\): ', '')) or 'no answer' }}"
  tags: [failover]

- name: Apply everything already retrieved, then promote
  shell: |
    set -e
    rgs=$(mysql -e "SHOW REPLICA STATUS\G" | awk -F': ' '/ Retrieved_Gtid_Set:/{print $2}' | tr -d ' \n')
    mysql -e "STOP REPLICA IO_THREAD;"
    if [ -n "$rgs" ]; then
      echo "applying retrieved: $rgs"
      mysql -N -e "SELECT CONCAT('wait=', WAIT_FOR_EXECUTED_GTID_SET('$rgs', 120))"
    fi
    mysql -e "STOP REPLICA; RESET REPLICA ALL; SET PERSIST super_read_only = OFF; SET PERSIST read_only = OFF;"
    mysql -N -e "SELECT CONCAT('promoted: read_only=', @@read_only, ' gtid_executed=', REPLACE(@@gtid_executed, '\n', ''))"
  register: fo_promote
  failed_when: fo_promote.rc != 0 or 'wait=1' in fo_promote.stdout
  changed_when: true
  tags: [failover]

- name: Display result
  debug:
    msg:
      - "{{ fo_promote.stdout_lines }}"
      - "{{ failover_target }} is now the source. {{ fo_old }} must NOT be started as-is: when it is back, POST /deploy/rejoin?target={{ fo_old }}"
  tags: [failover]
```

### `ansible/roles/mysql_repl/tasks/rejoin.yml`

```yaml
---
# Bring an old source back as a replica of the current source (after a
# forced failover, or any time a host came back writable). Runs on both
# hosts; rejoin_target (extra-var) = the host to fence and re-point.
#
#   1. fence it at once: SET PERSIST super_read_only=ON (stops split-brain writes)
#   2. errant-transaction check: GTID_SUBTRACT(target's gtid_executed,
#      current source's gtid_executed) must be empty -- otherwise the target
#      has commits the source never got and can't simply follow it
#   3. empty -> replication.yml (TLS, auto-position) + validate.yml
#      not empty -> stop, report the errant GTIDs, recommend a reseed:
#      POST /deploy/backup?force_reseed=true (topology now sees one source)

- name: Require rejoin_target
  assert:
    that:
      - rejoin_target is defined
      - "rejoin_target in groups['mysql_servers']"
    fail_msg: "Pass -e rejoin_target=vm5|vm6 (the host to bring back as a replica)."
  run_once: true
  tags: [rejoin]

- name: Name the current source
  set_fact:
    rj_source: "{{ (groups['mysql_servers'] | difference([rejoin_target])) | first }}"
  tags: [rejoin]

- name: Fence the target immediately (read-only)
  shell: |
    if [ "$(mysql -N -e 'SELECT @@super_read_only')" != "1" ]; then
      mysql -e "SET PERSIST read_only = ON; SET PERSIST super_read_only = ON;" && echo FENCED
    fi
  register: rj_fence
  changed_when: "'FENCED' in rj_fence.stdout"
  when: inventory_hostname == rejoin_target
  tags: [rejoin]

- name: The current source must be writable and not a replica
  shell: |
    mysql -N -e "SELECT CONCAT('RO=', @@read_only + @@super_read_only)"
    mysql -e "SHOW REPLICA STATUS\G" | grep -c "Source_Host" || true
  register: rj_src_state
  changed_when: false
  failed_when: "'RO=0' not in rj_src_state.stdout or rj_src_state.stdout_lines[-1] | trim != '0'"
  when: inventory_hostname == rj_source
  tags: [rejoin]

- name: Read both GTID sets
  shell: mysql -N -e "SELECT REPLACE(@@gtid_executed, '\n', '')"
  register: rj_gtid
  changed_when: false
  tags: [rejoin]

- name: Errant transactions on the target (in target, not in source)
  shell: mysql -N -e "SELECT GTID_SUBTRACT('{{ hostvars[rejoin_target].rj_gtid.stdout | trim }}', '{{ hostvars[rj_source].rj_gtid.stdout | trim }}')"
  register: rj_errant
  changed_when: false
  when: inventory_hostname == rj_source
  tags: [rejoin]

- name: Refuse to rejoin a diverged server
  fail:
    msg: >-
      {{ rejoin_target }} has errant transactions the source never received:
      {{ hostvars[rj_source].rj_errant.stdout | trim }}. It is fenced (read-only) now.
      Rebuild it from the source instead: POST /deploy/backup?force_reseed=true
  when: (hostvars[rj_source].rj_errant.stdout | trim) != ''
  run_once: true
  tags: [rejoin]

- name: Re-point the target as a replica of the current source
  include_tasks: replication.yml
  vars:
    repl_source_host: "{{ rj_source }}"
    repl_replica_host: "{{ rejoin_target }}"
  tags: [rejoin]

- name: Verify end to end
  include_tasks: validate.yml
  vars:
    repl_source_host: "{{ rj_source }}"
    repl_replica_host: "{{ rejoin_target }}"
  tags: [rejoin]
```

### `ansible/roles/mysql_repl/tasks/repl_status.yml`

```yaml
---
# Read-only replication snapshot -- changes nothing (unlike validate.yml,
# which writes a marker row). Safe any time, including mid-incident.

- name: Detect the live topology
  include_tasks: topology.yml
  tags: [repl_status]

- name: Collect role, read-only flags, GTID set and replica status
  shell: |
    if ! mysql -N -e "SELECT 1" >/dev/null 2>&1; then echo "mysqld: DOWN"; exit 0; fi
    mysql -N -e "SELECT CONCAT('server_id=', @@server_id, ' read_only=', @@read_only, ' super_read_only=', @@super_read_only, ' version=', VERSION())"
    mysql -N -e "SELECT CONCAT('gtid_executed=', REPLACE(@@gtid_executed, '\n', ''))"
    mysql -e "SHOW REPLICA STATUS\G" | grep -E "^ *(Source_Host|Replica_IO_Running|Replica_SQL_Running|Seconds_Behind_Source|Last_IO_Error|Last_SQL_Error|Retrieved_Gtid_Set):" || echo "  (not a replica)"
  register: rs
  changed_when: false
  tags: [repl_status]

- name: Display
  debug:
    msg: "{{ inventory_hostname }} ({{ 'SOURCE' if inventory_hostname == repl_source_host else 'REPLICA' }}): {{ rs.stdout_lines | map('trim') | list }}"
  tags: [repl_status]
```

### Playbooks

All four have the same shape: `hosts: mysql_servers`, `gather_facts: no`,
and an `include_role` of the matching task file. `site.yml`, `backup.yml`,
`replication.yml` and `validate.yml` now run `topology.yml` first (in
`site.yml`, after `configure`).

```yaml
---
# Both hosts; -e switchover_target=vm5|vm6 (the API passes it).
- name: "Planned switchover: switchover_target becomes the source (zero data loss)"
  hosts: mysql_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run switchover tasks
      include_role:
        name: mysql_repl
        tasks_from: switchover.yml
```

### Changed build tasks (see the build guide for full listings)

- `configure.yml`: SSH key mesh (`ssh-keygen` if missing, `slurp`, then
  `authorized_key` for every host).
- `backup.yml`: `set -eo pipefail` and `grep -q 'completed OK!'`.
- `restore.yml`:
  - `rm auto.cnf mysqld-auto.cnf`
  - fence read-only after `gtid_purged`
- `replication.yml`: errant-GTID guard before `CHANGE REPLICATION SOURCE`.

### API (`app/deployer.py`, `app/routes/deploy.py`)

| Endpoint | Playbook | Extra-var | Notes |
|---|---|---|---|
| `POST /api/v1/deploy/repl-status` | `repl_status.yml` | — | Read-only; allowed while another task runs |
| `POST /api/v1/deploy/switchover?target=vm5\|vm6` | `switchover.yml` | `switchover_target` | `target` = the host that ends up as the source |
| `POST /api/v1/deploy/failover?target=vm5\|vm6` | `failover.yml` | `failover_target` | Refuses if the old source is up and writable |
| `POST /api/v1/deploy/rejoin?target=vm5\|vm6` | `rejoin.yml` | `rejoin_target` | `target` = the host to bring back as a replica |

All other operations get `409` while a task is running, and any other
`target` gets `400`. The tests (`tests/test_api.py`, 21) cover:
- the target passthrough without `--limit`
- the 400/409 rules
- every build playbook including `topology.yml`
- the stream fail-loud, SSH mesh and errant guard
- the `mysqld-auto.cnf` removal

## Run it — CLI (from anywhere that reaches VM5)

```bash
API=http://192.168.70.133:8002/api/v1/deploy
curl -X POST $API/repl-status                       # who is the source? (topology line in the log)
curl -X POST "$API/switchover?target=vm6"            # planned: vm6 becomes the source
curl -X POST "$API/switchover?target=vm5"            # and back
curl -s $API/history | jq '.executions[0] | {operation,status,error}'
tail -F ~/devops/my-devops-project/python-fastapi-mysql/logs/ansible.log   # on VM5
```

**DR drill (forced failover):**
```bash
# on VM5: write markers, then crash mysqld and keep it down
sudo mysql -e "INSERT INTO labdb.repl_check (note, src) VALUES ('before crash', @@hostname)"
sudo systemctl kill -s SIGKILL mysqld; sudo systemctl stop mysqld   # stop => no auto-restart
curl -X POST "$API/failover?target=vm6"
# later, VM5 back:
sudo systemctl start mysqld          # comes back WRITABLE -> split-brain until the next call
curl -X POST "$API/rejoin?target=vm5"
# if rejoin reports errant GTIDs:
curl -X POST "$API/backup?force_reseed=true"   # reseeds vm5 FROM vm6 (topology)
curl -X POST "$API/replication"
curl -X POST "$API/switchover?target=vm5"      # optional: back to the normal layout
```

VM5 is the API controller, so the API keeps working while VM5's mysqld is
down.

## Run it — Swagger UI

Open http://192.168.70.133:8002/api/docs.
1. Run **POST /deploy/repl-status** → Execute, then **GET /deploy/history**.
2. Run **POST /deploy/switchover** → Try it out → `target` = `vm6` →
   Execute.
3. Poll **GET /deploy/history** until `status` is `success` or `failed`.
   If it failed, `error` holds Ansible's message (refusals are
   self-explanatory).
4. Use the same flow for `/failover` and `/rejoin`.

## Live results (2026-12-06)

| Step | Result |
|---|---|
| `repl-status` | ✅ `topology: source=vm5 replica=vm6 (detected live)` |
| `failover?target=vm6` with vm5 healthy | ✅ **refused**: "vm5 is still reachable and WRITABLE (OLD=up RO=0)…" |
| `switchover?target=vm6` | ✅ ~20 s; vm6 `read_only=0`, vm5 replica of .134 over TLS, lag 0, identical GTID sets |
| `full-repl` after the switchover | ✅ `topology: source=vm6`, seed skipped, **vm6 kept as the source** |
| `switchover?target=vm5` | ✅ back to normal |
| Drill: 2 markers on vm5 → SIGKILL + stop → `failover?target=vm6` | ✅ vm6 promoted; **7/7 rows, including the last marker** (nothing lost: vm6 had retrieved everything) |
| Start vm5 again | ⚠️ vm5 `read_only=0` → `repl-status` **refused with split-brain** (by design) |
| `rejoin?target=vm5` | ✅ fenced, no errant GTIDs, replica of vm6, validate OK |
| Errant write on vm5, then `rejoin` | ✅ **refused**: "errant transactions … `84bb3112…:24`. It is fenced" |
| `backup?force_reseed=true` (vm6 → vm5) | ❌ #3 → fixed; then ❌ #5 → fixed; then ✅ vm5 reseeded, errant row gone, read-only |
| `replication` on the diverged vm5 (before the reseed) | ❌ #4 (reported success) → fixed → ✅ refused |
| Final `switchover?target=vm5` + `validate` | ✅ vm5 source `0/0`, vm6 `1/1`, 11 rows both, identical `gtid_executed`, TLS, lag 0 |

After the reseeds, vm5 has a new `server_uuid` (`cded676f…`). The
`gtid_executed` set now lists three UUIDs: the original vm5, vm6, and the
new vm5. That is normal.

## Verification by hand

```bash
# each host (root creds come from /root/.my.cnf)
sudo mysql -e "SELECT @@read_only, @@super_read_only, REPLACE(@@gtid_executed, CHAR(10), '')"
sudo mysql -e "SHOW REPLICA STATUS\G" | grep -E "Source_Host|Replica_IO_Running:|Replica_SQL_Running:|Seconds_Behind_Source|Source_SSL_Allowed"
```

The healthy pattern:
- exactly one host is `0 0`, the other `1 1`
- the read-only host shows the other's IP with `Yes`/`Yes` and lag 0
- the GTID sets are identical once idle

## What this lab's DR setup doesn't cover

- **No semi-sync replication.** In a forced failover, transactions the source
  never shipped are lost. A switchover is still lossless, through the
  lock-then-GTID-wait ordering.
- **No automatic failure detection.** No Orchestrator, MHA or InnoDB
  Cluster: you call `/failover` yourself.
- **No proxy or VIP.** Clients must know the source (`/repl-status`, or the
  writable host in Workbench).
- **Fencing only works while the old source answers.** If it comes back
  writable and something writes to it before `/rejoin`, those writes become
  errant GTIDs. The guards catch them, and the fix is a reseed.
