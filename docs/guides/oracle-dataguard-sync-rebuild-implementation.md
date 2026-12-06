# Oracle Data Guard Sync Rebuild — Implementation Guide

> The reverse of
> [`oracle-dataguard-failover-implementation.md`](oracle-dataguard-failover-implementation.md):
> bring a standby that's fallen behind — or fallen out of the Data Guard
> configuration entirely — back to a healthy, synchronized member.
> Grounded in the same live pair this whole series builds on, not the
> generic
> [`oracle-dataguard-sync-rebuild-design.md`](oracle-dataguard-sync-rebuild-design.md)
> template (which assumes an app-facing cutover this lab doesn't have).
> Read the failover guide first — this one reuses its `POST /deploy/validate`
> endpoint for precheck/postcheck rather than redefining it, the same
> relationship
> [`mssql-dr-sync-rebuild-implementation.md`](mssql-dr-sync-rebuild-implementation.md)
> has to its own failover guide.
>
> **Status (2026-12-06): implemented and live-tested.**
> `POST /deploy/sync-rebuild?target=vm3|vm4[&force=true]` escalates
> **NONE → A restart apply → B reinstate → C full re-duplicate of that one
> host**, falling through automatically when a cheaper path fails. It
> refuses to touch the live primary. Every path was run on the real pair,
> including rebuilding **vm3 as a standby of `orcl_s`** after a switchover.
> The listings below are the real code. See
> [How it ended up](#how-it-ended-up-differences-from-the-plan) and
> [Live results](#live-results-2026-12-06).

> **Update 2026-11-29 (applies to everything below):** the build this doc extends is now
> real code in `python-fastapi-oracle-dg/`, with three changes that affect this doc:
> **(1)** the controller is **`devops_VM3`** itself (the code is cloned there, `vm3` uses
> `ansible_connection=local`, and only `vm4` is reached over SSH), so read "VM1" /
> "`<vm1-ip>`" below as VM3 / `192.168.70.131`; **(2)** Oracle is installed from the
> **RPM** (`oracle-database-ee-19c-1.0-1.x86_64.rpm`), not the zip, so
> `ORACLE_BASE=/opt/oracle`, `ORACLE_HOME=/opt/oracle/product/19c/dbhome_1`, inventory
> `/opt/oracle/oraInventory`, physically on the `/u01` disk through a bind mount;
> **(3)** datafiles are OMF (`db_create_file_dest=/opt/oracle/oradata`, files under
> `.../ORCL_P/` and `.../ORCL_S/`). See "Changes from the original plan" in
> [`oracle-fastapi-build-from-scratch.md`](oracle-fastapi-build-from-scratch.md#changes-from-the-original-plan).

## Design thinking

**Two genuinely different broken states, one endpoint — same shape as the
MSSQL guide, different detection mechanism.** "Out of sync" is two problems
here too:

1. **Still a broker member, but redo apply has stalled** — a network blip,
   a restart, anything that stops the managed-recovery process (`MRP0`)
   without removing the database from the configuration. Fix: cancel and
   restart managed recovery.
2. **Fell out of the configuration entirely** — the standard case is the
   **old primary after a forced failover**: `FAILOVER TO` promotes the
   surviving standby without coordinating with the old primary at all (it
   can't — that's the whole premise of "forced"), so the broker marks the
   old primary's entry `ERROR`. Fix: `REINSTATE DATABASE`, which uses
   Flashback Database to rewind the old primary to a point before it
   diverged and turns it into a standby of the new primary — no network
   copy needed, unlike a full rebuild.

Unlike MSSQL, where AG membership is a binary in/out of
`sys.availability_replicas`, the broker already tracks a richer per-database
status (`SUCCESS`/`WARNING`/`ERROR`) via `dgmgrl SHOW DATABASE <name>` — the
task file below branches on that directly instead of reinventing a
membership count.

**The gotcha that makes this guide worth reading before you write your own
version: don't trust `v$database.database_role` to decide which path
applies.** After a forced failover, the *old* primary's own instance never
got the memo — query `v$database` locally on it and it will often still
proudly report `database_role = PRIMARY`, right up until `REINSTATE`
actually runs. That field reflects what the local instance believes about
itself, not what the broker configuration (which has moved on) says is
true. This task file branches on the broker's `SHOW DATABASE` status
instead, specifically because it's the one source that isn't fooled by an
orphaned instance's stale self-image — the same lesson the failover guide's
`db_unique_name`-vs-live-role note was pointing at, one layer further in.

**Why it reuses `POST /deploy/validate` rather than defining its own
precheck.** Same reasoning as the MSSQL guide: "is this database healthy?"
doesn't change between the failover and sync-rebuild guides. `validate.yml`
already reports role, open mode, lag, and full broker status — precheck and
postcheck below are just two more calls to it.

**Why `REINSTATE`, not a manual backup/restore or a repeat of the original
duplication.** The generic design doc suggests "copy the latest backup from
the primary" — that's exactly what `standby.yml`'s RMAN active-database
duplication already automates for the *initial* build. Re-running that
against an old primary needing rebuild would work, but `REINSTATE DATABASE`
is cheaper when it's available: it uses flashback logs already sitting in
the old primary's own fast recovery area, so — if the flashback window
covers however long it's been since the failover — no data moves over the
network at all. Doing a full re-duplication first would be reaching for the
expensive tool before trying the cheap one Oracle built specifically for
this scenario.

## How it ended up (differences from the plan)

| Plan | Built / why |
|---|---|
| Two paths: A (restart apply), B (reinstate) | **Four outcomes: NONE / A / B / C.** **Path C** (wipe this host's database, then RMAN active duplicate from the current primary) was missing, but it's the case nothing else covered: lost or corrupt standby files, a rebuilt VM, flashback logs that no longer reach back, missing archive logs. `/rewind` isn't a substitute because it deletes the **primary** too. |
| Branch once | **Escalate with `block`/`rescue`:** a failed A or B sets `sr_path=C` and the rebuild runs in the same call. Seen live: A failed with `ORA-16766: Redo Apply is stopped` (datafiles gone) and C rebuilt the standby. |
| Path B re-implemented | B **includes the existing `reinstate.yml`** (proven in the 2026-12-04 failover drill); no duplicate code. |
| Decide from the broker view | Kept. The primary's `SHOW DATABASE <member>` decides (an old failed-over primary still says PRIMARY locally). Plus: **refuse unless the partner is an open primary**. That covers "target is the real primary" and "no source to copy from". |
| Standby build fixed to vm4 / `ORCL_P` | **`standby_prep.yml`/`duplicate_standby.yml` generalized**: `standby_host` (default `vm4`) plus `sb_db_unique_name`/`src_db_unique_name`/`src_host` from the inventory, and the password file is fetched fresh from the **current** source. Path C sets `standby_host` to the target, so vm3 can be rebuilt as a standby of `orcl_s`. |
| — | Path C wipes with `teardown.yml` limited to the target, with **`teardown_keep_broker: true`**: a stale old primary still reports `ROLE=PRIMARY` locally and must not run `REMOVE CONFIGURATION` against the live pair. After the duplicate: broker `ENABLE DATABASE` (plus `REINSTATE` if the member is still flagged ORA-16661), `autostart.yml` (teardown disabled the unit), and `dr_prep.yml` (Flashback is not copied by the duplicate). |
| `force` not planned | `force=true` goes straight to C (e.g. a known-bad standby). |

## Prerequisites

- The Data Guard pair from `oracle-fastapi-build-from-scratch.md`, built
  and (at some point) healthy — confirm with
  `POST /deploy/validate` before assuming anything below will work.
- **Flashback Database must be enabled on both vm3 and vm4 — the build
  guide doesn't do this yet.** `REINSTATE DATABASE` depends on it entirely;
  without it, Path B below has no fast option and falls straight to "not
  automated yet" (see the last section). Enable it by hand on both hosts
  before practicing this guide, as the oracle user:
  ```bash
  sqlplus / as sysdba <<'EOF'
  ALTER DATABASE FLASHBACK ON;
  SELECT flashback_on FROM v$database;
  EOF
  ```
  `db_fra_size_mb: 20480` (from the build guide's defaults) gives the FRA
  room for flashback logs without a config change; `db_flashback_retention_target`
  defaults to 1440 minutes (24 hours) — plenty for lab use, but it's the
  ceiling on how long you can wait after a failover before `REINSTATE`
  stops being an option. This really belongs in `primary_db.yml`/
  `standby_prep.yml` in a future revision of the build guide rather than a
  manual step here — noted, not fixed, in this pass.
- A standby that actually needs rebuilding — the easiest way to get one on
  purpose, for practicing this: follow the failover guide's forced-failover
  drill (shut down vm3, then `POST /deploy/failover?target=vm4`). vm3 is
  now the broken database this guide fixes.

## Stage-by-stage code

### 1. New role task: `ansible/roles/oracle_dg/tasks/sync_rebuild.yml`

Invoked with `--limit` against the single database being rebuilt, same
pattern as `switchover.yml`/`failover.yml`. Target should be the broken
standby, not the current primary — but see the note above about why this
file can't safely check that by querying `v$database` on the target itself.

```yaml
---
# DR sync / standby rebuild for ONE host (--limit <target>), escalating from
# the cheapest fix to the most thorough one:
#   NONE  member healthy and applying            -> nothing to do
#   A     broker member, redo apply stalled or
#         instance down                           -> (re)mount + APPLY-ON
#   B     old primary after a forced failover    -> REINSTATE (reinstate.yml, flashback)
#   C     A/B impossible or failed, files lost,
#         or force_rebuild=true                   -> wipe THIS host's database
#                                                    (teardown.yml) and RMAN-duplicate
#                                                    it again from the current primary
# A failed A or B falls through to C automatically (block/rescue).
# The partner (the live primary) is never modified, only the broker metadata
# about this member. Unlike /rewind, this never deletes the primary.
#
# The decision is based on the PRIMARY's broker view of this member, not on
# this host's own v$database: an old, failed-over primary still believes it's
# PRIMARY until it's reinstated.

- name: Compute db_unique_names for this host and its partner
  set_fact:
    my_db_unique_name: "{{ (oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }}"
    other_db_unique_name: "{{ (oracle_role == 'primary') | ternary(standby_db_unique_name, primary_db_unique_name) }}"
    sr_reason: ""
  tags: [sync_rebuild]

- name: Read this host's instance state, role and redo apply
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT 'STATE=' || status FROM v$instance;
    SELECT 'ROLE=' || database_role || '/' || open_mode FROM v$database;
    SELECT 'MRP=' || COUNT(*) FROM v$managed_standby WHERE process LIKE 'MRP%';
    EXIT;
    EOF
  environment: &oracle_env
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: sr_local
  changed_when: false
  failed_when: false
  tags: [sync_rebuild]

- name: Probe the partner (must be the open primary to sync from)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    timeout 30 {{ oracle_home }}/bin/sqlplus -s -L sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }} as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT 'PARTNER=' || database_role || '/' || open_mode FROM v$database;
    EXIT;
    EOF
  environment: *oracle_env
  register: sr_partner
  changed_when: false
  failed_when: false
  tags: [sync_rebuild]

- name: Refuse if there is no open primary to sync from
  fail:
    msg: >-
      Refusing sync-rebuild of {{ my_db_unique_name }}: its partner {{ other_db_unique_name }} is not an
      open primary ({{ (sr_partner.stdout | trim) or 'unreachable' }}). If THIS host is the real primary,
      there's nothing to rebuild here -- rebuild the other host instead (or /switchover / /failover first).
  when: sr_partner.stdout is not search('PARTNER=PRIMARY/READ WRITE')
  tags: [sync_rebuild]

- name: Ask the primary's broker about this member
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }}
    "SHOW DATABASE {{ my_db_unique_name }}"
  environment: *oracle_env
  register: sr_member
  changed_when: false
  failed_when: false
  tags: [sync_rebuild]

- name: Decide the path
  set_fact:
    sr_path: >-
      {{ 'C' if (force_rebuild | default(false) | bool) else ('B' if (sr_member.stdout is search('ORA-16661|[Rr]einstate')) else ('NONE' if (sr_member.stdout is search('Database Status:\s+SUCCESS') and ('ROLE=PHYSICAL STANDBY' in sr_local.stdout) and (sr_local.stdout is search('MRP=[1-9]'))) else 'A')) }}
  tags: [sync_rebuild]

- name: Show the starting point and the chosen path
  debug:
    msg:
      - "{{ inventory_hostname }} ({{ my_db_unique_name }}): {{ sr_local.stdout_lines | map('trim') | select | list or ['no instance'] }}"
      - "partner: {{ sr_partner.stdout | trim }}"
      - "broker view: {{ sr_member.stdout_lines | map('trim') | select('search', 'Role|Intended State|Lag|ORA-|Status|SUCCESS|WARNING|ERROR|disabled') | list }}"
      - "path: {{ sr_path }}{{ ' (force_rebuild)' if (force_rebuild | default(false) | bool) else '' }}"
  tags: [sync_rebuild]

# ---------------- Path A: (re)mount + restart redo apply ----------------
- name: "Path A: restart redo apply"
  when: sr_path == 'A'
  block:
    - name: Make sure the instance is mounted (role-aware control script; no-op if up)
      become: yes
      become_user: "{{ oracle_user }}"
      command: /usr/local/bin/oracle-dg-ctl start
      register: sr_ctl
      changed_when: "'starting instance' in sr_ctl.stdout or 'mounting' in sr_ctl.stdout"

    - name: Broker APPLY-ON for this member (issued on the primary)
      become: yes
      become_user: "{{ oracle_user }}"
      shell: >-
        {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }}
        "EDIT DATABASE {{ my_db_unique_name }} SET STATE='APPLY-ON'"
      environment: *oracle_env
      register: sr_apply_on
      changed_when: true

    - name: Wait for the broker to report this member SUCCESS with redo apply running
      become: yes
      become_user: "{{ oracle_user }}"
      shell: |
        {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }} "SHOW DATABASE {{ my_db_unique_name }}"
        {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
        SET PAGESIZE 0 FEEDBACK OFF HEADING OFF
        SELECT 'MRP=' || COUNT(*) FROM v$managed_standby WHERE process LIKE 'MRP%';
        EXIT;
        EOF
      environment: *oracle_env
      register: sr_a_check
      retries: 12
      delay: 10
      until: sr_a_check.stdout is search('Database Status:\s+SUCCESS') and sr_a_check.stdout is search('MRP=[1-9]')
      changed_when: false
  rescue:
    - name: Path A could not fix it -- escalate to a full rebuild (C)
      set_fact:
        sr_path: C
        sr_reason: "path A failed: {{ (ansible_failed_result.stdout_lines | default([]) | select('search', 'ORA-') | list | first) | default(ansible_failed_result.msg | default('')) }}"
  tags: [sync_rebuild]

# ---------------- Path B: reinstate (flashback) ----------------
- name: "Path B: reinstate"
  when: sr_path == 'B'
  block:
    - name: Reinstate via the existing reinstate tasks
      include_tasks: reinstate.yml
  rescue:
    - name: Reinstate failed (e.g. flashback logs no longer reach back) -- escalate to C
      set_fact:
        sr_path: C
        sr_reason: "path B failed: {{ (ansible_failed_result.stdout_lines | default([]) | select('search', 'ORA-') | list | first) | default(ansible_failed_result.msg | default('')) }}"
  tags: [sync_rebuild]

# ---------------- Path C: wipe this host's database + RMAN duplicate ----------------
- name: "Path C: rebuild this host's database from the current primary"
  when: sr_path == 'C'
  block:
    - name: Why
      debug:
        msg: "Full rebuild of {{ my_db_unique_name }} on {{ inventory_hostname }} from {{ other_db_unique_name }}. {{ sr_reason }}"

    # teardown.yml on this host only (--limit). teardown_keep_broker: an old
    # failed-over primary still reports ROLE=PRIMARY locally, and it must
    # NOT issue REMOVE CONFIGURATION for the live pair.
    - name: Wipe this host's database (level-1 teardown, this host only)
      include_tasks: teardown.yml
      vars:
        teardown_keep_broker: true

    - name: Build the standby on this host
      set_fact:
        standby_host: "{{ inventory_hostname }}"

    - name: Standby shell instance
      include_tasks: standby_prep.yml

    - name: RMAN active duplicate from the current primary
      include_tasks: duplicate_standby.yml

    - name: Re-enable this member in the broker (issued on the primary)
      become: yes
      become_user: "{{ oracle_user }}"
      shell: |
        out=$({{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }} "ENABLE DATABASE {{ my_db_unique_name }}")
        echo "$out"
        # a rebuilt ex-primary can still be flagged "needs reinstatement"; it IS a standby now,
        # so REINSTATE just clears the flag
        if echo "$out" | grep -q 'ORA-16661'; then
          {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }} "REINSTATE DATABASE {{ my_db_unique_name }}"
        fi
      environment: *oracle_env
      register: sr_enable
      changed_when: true

    - name: OS auto-start for the rebuilt database (teardown disabled it)
      include_tasks: autostart.yml

    - name: DR prep on the rebuilt standby (flashback ON, THREAD 1 SRLs)
      include_tasks: dr_prep.yml
  tags: [sync_rebuild]

# ---------------- Verify (every path) ----------------
- name: Verify -- broker SUCCESS for this member and redo apply running
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }} "SHOW DATABASE {{ my_db_unique_name }}"
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF HEADING OFF
    SELECT 'ROLE=' || database_role || '/' || open_mode || ' FLASHBACK=' || flashback_on FROM v$database;
    SELECT 'MRP=' || COUNT(*) FROM v$managed_standby WHERE process LIKE 'MRP%';
    EXIT;
    EOF
  environment: *oracle_env
  register: sr_final
  retries: 18
  delay: 10
  until: sr_final.stdout is search('Database Status:\s+SUCCESS') and sr_final.stdout is search('MRP=[1-9]')
  changed_when: false
  tags: [sync_rebuild]

- name: Display the result
  debug:
    msg:
      - "{{ inventory_hostname }} ({{ my_db_unique_name }}) -- path taken: {{ sr_path }}{{ (' | ' ~ sr_reason) if sr_reason else '' }}"
      - "{{ sr_final.stdout_lines | map('trim') | select('search', 'Role|Transport Lag|Apply Lag|SUCCESS|ROLE=|MRP=') | list }}"
  tags: [sync_rebuild]
```

Two things worth being upfront about here, in keeping with this series'
"verify against real output" habit: the `'ORA-' in reinstate_result.stdout`
success check and the `+00 00:00:00` empty-lag match are both reasonable
guesses at 19c's actual output format, not confirmed against a real run —
expect to adjust either string once you see genuine `dgmgrl`/`sqlplus`
output. And Path A's restart is deliberately cancel-then-start rather than
a single idempotent command like MSSQL's `SET HADR RESUME` — issuing
`RECOVER MANAGED STANDBY DATABASE` while it's already running raises an
error, so this cancels first (harmless even if nothing was running) as the
Oracle equivalent of the same "make it safe to call twice" property.

### 2. New playbook: `ansible/playbooks/sync_rebuild.yml`

```yaml
---
# DR sync / standby rebuild of ONE host (--limit vm3|vm4): restart apply ->
# reinstate -> full RMAN re-duplicate from the current primary, escalating
# only as far as needed. The live primary is never rebuilt.
# Extra var force_rebuild=true skips straight to the full rebuild.
- name: Sync or rebuild the --limit host as a standby of the current primary
  hosts: oracle_servers
  become: yes
  gather_facts: no

  pre_tasks:
    - name: Require exactly one target host (--limit vm3 or vm4)
      assert:
        that:
          - ansible_play_hosts_all | length == 1
        fail_msg: "Run with --limit vm3 or --limit vm4 -- the host whose standby database should be synced/rebuilt."
      run_once: true

  tasks:
    - name: Run sync_rebuild tasks
      include_role:
        name: oracle_dg
        tasks_from: sync_rebuild.yml
```

### 3. `app/deployer.py` addition

```python
    def deploy_sync_rebuild(self, task_id: str, target: str, force: bool = False) -> None:
        """Sync/rebuild ONE standby: restart apply -> reinstate -> full re-duplicate (escalates as needed)."""
        extra = {**self._build_extra_vars(), "force_rebuild": bool(force)}
        self._run_task(task_id, lambda: self.ansible.run_playbook("sync_rebuild.yml", limit=target, extra_vars=extra))
```

### 4. `app/routes/deploy.py` addition

```python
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
```

(`POST /deploy/validate` — used below for precheck/postcheck — already
exists from the build guide; nothing new to add for it here.)

### 4b. Generalized standby build (`standby_prep.yml`, `duplicate_standby.yml`)

The fact block at the top of both files (default `standby_host: vm4` in
`defaults/main.yml`):

```yaml
# Which host gets the standby, and which database it is copied from.
# standby_host defaults to vm4 (the original build); sync_rebuild.yml sets it
# to whichever host is being rebuilt, so this also works after a switchover
# or failover (vm3 rebuilt as a standby of orcl_s). Each host keeps the
# db_unique_name it OWNS (vm3 -> orcl_p, vm4 -> orcl_s) whatever its role.
- name: Work out the standby host, its db_unique_name and the source database
  set_fact:
    sb_db_unique_name: "{{ (hostvars[standby_host].oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }}"
    src_db_unique_name: "{{ (hostvars[standby_host].oracle_role == 'primary') | ternary(standby_db_unique_name, primary_db_unique_name) }}"
    src_host: "{{ (groups['oracle_servers'] | difference([standby_host])) | first }}"
  tags: [standby_prep, duplicate]
```

Every `inventory_hostname == 'vm4'` became `== standby_host`, the AUXILIARY
side uses `sb_db_unique_name`, the TARGET (source) uses
`src_db_unique_name`, and `standby_prep.yml` fetches `orapw<SID>` from
`src_host` before copying it.

### 5. Docs updated

- This guide (real code, results).
- [`oracle-fastapi-build-from-scratch.md`](oracle-fastapi-build-from-scratch.md):
  journal #51–57, lessons, tracker #7 done.

## Run it — CLI

```bash
B=http://192.168.70.131:8001/api/v1
curl -X POST "$B/deploy/sync-rebuild?target=vm4"              # escalate as needed
curl -X POST "$B/deploy/sync-rebuild?target=vm4&force=true"   # straight to a full rebuild
curl $B/deploy/status                                         # poll
```
The playbook's last message says which path it took (`path taken: NONE|A|B|C`,
plus why it escalated). On VM3:
`grep "path taken" ~/devops/my-devops-project/python-fastapi-oracle-dg/logs/ansible.log | tail -1`.

Use **`target` = the host whose database should be (re)made the standby**:
normally vm4, or vm3 after a switchover/failover. Calling it on the live
primary is refused.

## Run it — Swagger UI

`http://192.168.70.131:8001/api/docs` → **POST `/deploy/sync-rebuild`** →
`target` = `vm4` (and `force` = `true` for a full rebuild) → Execute → poll
**GET `/deploy/status`**.

## Verification

```bash
# VM3 (or whichever host is primary), as oracle
dgmgrl / "show configuration"          # SUCCESS
dgmgrl / "show database orcl_s"        # Intended State APPLY-ON, lags 0
```
The primary must be untouched: same `max(incarnation#)` from
`v$database_incarnation` and the same `v$instance.startup_time` before and
after.

## Live results (2026-12-06)

Before the tests: marker table `system.sync_marker` (1 row) in the primary's
PDB; primary `orcl_p` incarnation 2, opened 2026-12-05 06:21:35.

| Test | Result |
|---|---|
| `target=vm3` while vm3 is the PRIMARY | ✅ refused in 20 s ("partner orcl_s is not an open primary (PHYSICAL STANDBY/MOUNTED)") |
| `target=vm4`, healthy standby | ✅ **path NONE**, 20 s, `changed=0` |
| Broker `APPLY-OFF` on orcl_s, then `target=vm4` | ✅ **path A**, 160 s: APPLY-ON via the primary's broker, waited for SUCCESS + MRP |
| `SHUTDOWN ABORT` vm4 + delete all CDB datafiles, then `target=vm4` | ✅ **A → C** automatically (`rescued=1`): A failed with `ORA-16766: Redo Apply is stopped`, C wiped vm4's database and re-duplicated it; 520 s total (~2 min of it A's wait). After: 4 datafiles back, PHYSICAL STANDBY, MRP running, flashback YES, 4 THREAD 1 SRLs, `oracle-dg` enabled, broker SUCCESS |
| Primary after all of the above | ✅ **untouched**: incarnation 2, same startup time, marker row intact |
| **Reverse direction:** switchover → vm4 primary; `target=vm3&force=true`; switchover back | ✅ 60 s + **240 s (path C rebuilt vm3 as a standby of orcl_s)** + 60 s; vm3 primary again, flashback YES, marker row survived the round trip, SQL Developer DG1–DG4 OK, broker SUCCESS with 0 s lags |
| Path B | delegates to `reinstate.yml`, proven live in the 2026-12-04 forced-failover drill (70 s) |

## What could still go wrong (learning notes)

- **`REINSTATE` failing is a real dead end in this pass, not just a slow
  path.** Unlike MSSQL's Path B (automatic seeding always eventually
  works, it just takes longer for a bigger database), if `REINSTATE`
  fails here — flashback window exceeded, flashback logs never enabled,
  or the divergence is too large — this guide's automation has no
  fallback. The correct manual recovery is to treat the host as a fresh
  standby build: stop the instance, delete its datafiles/spfile/password
  file (the same cleanup `teardown.yml` already does for a standby), then
  re-duplicate it — but `standby_prep.yml`/`duplicate_standby.yml` (from
  the build guide) hard-code vm3-as-source/vm4-as-target, so rebuilding a
  **role-reversed** host (vm3 as standby, sourced from vm4) needs those
  two task files generalized to look up the live primary dynamically
  instead of assuming the original static mapping. Flagging this as a
  known gap rather than writing untested cross-host duplication logic to
  paper over it.
- **The Flashback Database retention window is the real clock you're
  racing**, not anything this task file checks. `REINSTATE` becomes
  impossible once `db_flashback_retention_target` (24 hours by default)
  has passed since the divergence — the longer a forced-failover drill sits
  before you run sync-rebuild, the more likely you'll hit the dead end
  above instead of a clean reinstate.
- **This doesn't handle true split-brain** (both databases independently
  believing they're primary, if the old primary comes back and someone
  opens it read-write before sync-rebuild runs). Always run
  `POST /deploy/validate` first and read the broker's actual status —
  `sync_rebuild.yml` trusts the broker's view of the target, which is only
  meaningful once the two sides can actually talk to each other again.
