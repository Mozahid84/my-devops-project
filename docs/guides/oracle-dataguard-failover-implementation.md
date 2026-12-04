# Oracle Data Guard Failover — Implementation Guide

> Extends the working Data Guard pair from
> [`oracle-fastapi-build-from-scratch.md`](oracle-fastapi-build-from-scratch.md)
> with a real disaster-recovery role-transition path: switch vm4 to primary
> (planned, no data loss) or fail over to it (forced, primary unreachable),
> and switch/fail back to vm3 later the same way. Grounded in the actual DG
> config already running (`MaxPerformance`/`ASYNC` transport, broker-managed,
> no Fast-Start Failover), not the generic
> [`oracle-dataguard-failover-design.md`](oracle-dataguard-failover-design.md)
> template it's named after — that doc sketches an "Observer"/automatic
> failover concept that isn't configured in this lab. This guide builds what
> actually applies here, the same relationship
> [`mssql-dr-failover-implementation.md`](mssql-dr-failover-implementation.md)
> has to its own generic design template.
>
> Same caveat as the rest of this doc series: **a plan to review, not a
> record of a working build** — nothing here has run against `devops_VM3`/
> `devops_VM4` yet.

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

> **Status (2026-12-04): implemented and live-tested** in
> `python-fastapi-oracle-dg/`. Endpoints: `POST /deploy/dr-prep`,
> `/switchover?target=`, `/failover?target=`, `/reinstate?target=`.
> **Switchover was verified both ways on the real pair:** vm3→vm4 in
> 2 min 40 s, redo then flowed vm4→vm3 with zero lag, and vm4→vm3 again in
> 4 min 30 s, with broker `SUCCESS` each time (70 s once the VM4 listener
> fix was in). The failover **split-brain guard** was verified, and the
> **forced failover → reinstate drill passed** (failover 40 s, reinstate 70 s,
> zero data loss), including reboots of both VMs mid-drill (OS auto-start).
> Every code listing below is regenerated from the real files. Differences
> from the original plan and the live findings are in
> [Live results and lessons](#live-results-and-lessons-2026-12-04).

## Design thinking

**Why switchover and failover are two separate playbooks, not one endpoint
with a `mode=` flag.** The MSSQL failover guide added a single
`failover.yml` that branches on `failover_mode: planned|forced`, because
both operations are the same DDL verb family (`ALTER AVAILABILITY GROUP ...
FAILOVER` / `... FORCE_FAILOVER_ALLOW_DATA_LOSS`). Oracle's broker already
treats these as two distinct, named commands — `SWITCHOVER TO <db>` and
`FAILOVER TO <db>` — with meaningfully different preconditions (switchover
validates readiness first and refuses if it isn't safe; failover doesn't,
because by definition you're calling it when the primary can't be asked).
Mirroring that with two task files/playbooks/endpoints is more honest than
folding them into one parameter the way the MSSQL guide could, because
there genuinely isn't a shared code path here worth deduplicating.

**Why `db_unique_name` is computed from a fixed per-host label, and why
that's not the same thing as "current role."** Every database in this pair
has a `db_unique_name` assigned once, permanently, at creation time —
`orcl_p` for the database that lives on vm3, `orcl_s` for the one on vm4 —
and that name **never changes**, even after a switchover or failover swaps
which one is actually `PRIMARY`. The inventory's `oracle_role=primary`/
`standby` hostvar (from the build guide) is really a label for *which
db_unique_name this host owns*, fixed at build time — not a live status
field. Both task files below compute `my_db_unique_name` from that label
via `primary_db_unique_name`/`standby_db_unique_name`, but every actual
role decision (is this host already `PRIMARY`? is it safe to switch?) comes
from a live query (`v$database.database_role`, `dgmgrl VALIDATE DATABASE`)
— never from the inventory label. Trusting the label for anything but "what
TNS alias does this host answer to" is exactly the kind of assumption that
breaks the second time you fail over.

**Why there's no TNS/SCAN listener step, unlike a production DG setup.**
Same gap the MSSQL guide flags for its AG listener: nothing in
`oracle-fastapi-build-from-scratch.md` created one, and there's no client
application in this lab to redirect transparently. Whoever calls this API
has to know which host is currently primary — `POST /deploy/validate`
(below) is that check. In production, Oracle clients typically get this for
free from `tnsnames.ora` entries that already list both addresses with
`FAILOVER=on`, or from FAN/TAF — neither is configured here.

**Why there's no new status playbook, unlike the MSSQL guide.** The MSSQL
failover guide had to add `ag_status.yml` from scratch. This one doesn't
need to: `oracle-fastapi-build-from-scratch.md`'s `validate.yml` (and
`POST /deploy/validate`) already does exactly this — role, open mode,
apply/transport lag, full broker configuration status — because it was
written anticipating this exact guide (see that doc's note under Part 4).
Precheck and postcheck below both just call the endpoint that already
exists.

**Why the endpoint takes `target` explicitly instead of inferring
direction.** Same reasoning as the MSSQL guide: in a real DR scenario the
current primary might be exactly the thing that's unreachable, so nothing
can safely poll it to figure out "the other one." The caller has to say
which host should end up primary; `switchover`/`failover` just make it so.

**Why failback needs no separate endpoint.** Both endpoints are
direction-agnostic — `target` just names whichever host should become
primary. Switching back from vm4 to vm3 later is the identical call with
`target=vm3`, once vm3 is healthy and reachable (see the sync-rebuild guide
for reinstating it after a *forced* failover specifically — a switchover
never needs that, since the broker reconfigures the old primary as a
standby automatically as part of the same operation).

## Prerequisites

The Data Guard pair from `oracle-fastapi-build-from-scratch.md` must
already be built and healthy — confirm with:
```bash
curl -X POST http://localhost:8001/api/v1/deploy/validate
tail -f logs/ansible.log
```
Expect the broker configuration to report `SUCCESS` on both `orcl_p` and
`orcl_s`, with `apply lag` at `0 seconds`. This guide only adds a
role-transition path on top of that.

## Stage-by-stage code

### 0. New role task: `ansible/roles/oracle_dg/tasks/dr_prep.yml` (added during the build)

Not in the original plan. The live preflight on 2026-12-04 (`VALIDATE
DATABASE orcl_s`) showed two gaps:
- **`Flashback Database Status: Off` on both sides.** Without it, a
  failed-over primary can't be reinstated.
- **`Insufficient SRLs` in both directions.** The build had added standby
  redo logs without `THREAD 1`, so they sat in thread 0.

`POST /deploy/dr-prep` (playbook `dr_prep.yml`, both hosts) fixes both, and
a rerun is a no-op. `primary_db.yml` now adds SRLs with `THREAD 1`, so new
builds don't need the SRL part.

```yaml
---
# One-off hardening before role transitions. Runs on BOTH hosts, safe to rerun.
#
# 1. Standby redo logs (SRLs) as THREAD 1. The build originally added SRLs
#    without a THREAD clause, so they sat in thread 0 and the 19c broker's
#    VALIDATE DATABASE reported "Insufficient SRLs" for both directions
#    (seen live 2026-12-04). Unassigned thread-0 SRLs are dropped and
#    re-added as THREAD 1 until there are standby_redo_log_count of them.
# 2. Flashback Database ON. Without it, a primary that was failed over FROM
#    can't be REINSTATEd and needs a full re-duplication (standby.yml).
#
# On the standby both changes need redo apply stopped (and
# standby_file_management=MANUAL for the SRL DDL), so apply is paused via the
# broker and always restored, even if a step fails.

- name: Compute this host's db_unique_name
  set_fact:
    my_db_unique_name: "{{ (oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }}"
  tags: [dr_prep]

- name: Read this database's live role and flashback status
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT d.database_role || '|' || d.flashback_on
           || '|' || (SELECT COUNT(*) FROM v$standby_log WHERE thread# = 0 AND status = 'UNASSIGNED')
           || '|' || (SELECT COUNT(*) FROM v$standby_log WHERE thread# = 1)
    FROM v$database d;
    EXIT;
    EOF
  environment: &oracle_env
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: dr_state
  changed_when: false
  failed_when: "dr_state.stdout.count('|') != 3"
  tags: [dr_prep]

# dr_state.stdout = "ROLE|FLASHBACK|THREAD0_SRLS|THREAD1_SRLS".
# Flashback is tested on the raw string, not via set_fact: set_fact turned
# "YES" into boolean True, so `my_flashback != 'YES'` was always true and
# FLASHBACK ON reran (ORA-38713) on a database that already had it (seen live
# 2026-12-04). Counts are cast with |int.
- name: Record live role and what still needs doing
  set_fact:
    my_live_role: "{{ (dr_state.stdout | trim).split('|')[0] }}"
    srl_thread0: "{{ (dr_state.stdout | trim).split('|')[2] | int }}"
    srl_thread1: "{{ (dr_state.stdout | trim).split('|')[3] | int }}"
  tags: [dr_prep]

# Only enter maintenance (which pauses apply on the standby) when something
# is actually missing, so a rerun is a true no-op.
- name: SRL + flashback maintenance (apply paused on the standby)
  when: >-
    dr_state.stdout is not search('^[^|]*[|]YES[|]')
    or (srl_thread0 | int) > 0
    or (srl_thread1 | int) < (standby_redo_log_count | int)
  block:
    # Broker state changes issued on a standby are FORWARDED to the primary.
    # With OS auth ("/") the change went through but dgmgrl printed only
    # "Connected" after ~45 s, with no "Succeeded" (seen live 2026-12-04). So
    # connect with SYS + password, and judge by the outcome (MRP gone), not by
    # the message text.
    - name: Pause redo apply on the standby (broker APPLY-OFF)
      become: yes
      become_user: "{{ oracle_user }}"
      shell: >-
        {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ my_db_unique_name | upper }}
        "EDIT DATABASE {{ my_db_unique_name }} SET STATE='APPLY-OFF'"
      environment: *oracle_env
      register: apply_off
      changed_when: true
      when: my_live_role == 'PHYSICAL STANDBY'

    - name: Wait until redo apply (MRP) has stopped
      become: yes
      become_user: "{{ oracle_user }}"
      shell: |
        {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
        SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
        SELECT 'MRP=' || COUNT(*) FROM v$managed_standby WHERE process LIKE 'MRP%';
        EXIT;
        EOF
      environment: *oracle_env
      register: mrp_off
      retries: 12
      delay: 5
      until: "'MRP=0' in mrp_off.stdout"
      changed_when: false
      when: my_live_role == 'PHYSICAL STANDBY'

    - name: Recreate unassigned thread-0 standby redo logs as THREAD 1
      become: yes
      become_user: "{{ oracle_user }}"
      shell: |
        {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
        WHENEVER SQLERROR EXIT FAILURE
        SET SERVEROUTPUT ON FEEDBACK OFF
        {% if my_live_role == 'PHYSICAL STANDBY' %}
        ALTER SYSTEM SET standby_file_management=MANUAL SCOPE=MEMORY;
        {% endif %}
        DECLARE
          want    CONSTANT PLS_INTEGER := {{ standby_redo_log_count }};
          have    PLS_INTEGER;
          nextg   PLS_INTEGER;
          changed BOOLEAN := FALSE;
        BEGIN
          FOR r IN (SELECT group# FROM v$standby_log WHERE thread# = 0 AND status = 'UNASSIGNED') LOOP
            EXECUTE IMMEDIATE 'ALTER DATABASE DROP STANDBY LOGFILE GROUP ' || r.group#;
            changed := TRUE;
          END LOOP;
          SELECT COUNT(*) INTO have FROM v$standby_log WHERE thread# = 1;
          SELECT GREATEST(NVL(MAX(g), 0), 10) INTO nextg
            FROM (SELECT group# g FROM v$standby_log UNION ALL SELECT group# FROM v$log);
          WHILE have < want LOOP
            nextg := nextg + 1;
            EXECUTE IMMEDIATE 'ALTER DATABASE ADD STANDBY LOGFILE THREAD 1 GROUP ' || nextg
                              || ' SIZE {{ redo_log_size_mb }}M';
            have := have + 1;
            changed := TRUE;
          END LOOP;
          DBMS_OUTPUT.PUT_LINE(CASE WHEN changed THEN 'SRL_CHANGED' ELSE 'SRL_OK' END || ' thread1_srls=' || have);
        END;
        /
        EXIT;
        EOF
      environment: *oracle_env
      register: srl_fix
      changed_when: "'SRL_CHANGED' in srl_fix.stdout"

    - name: Enable Flashback Database
      become: yes
      become_user: "{{ oracle_user }}"
      shell: |
        {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
        WHENEVER SQLERROR EXIT FAILURE
        ALTER DATABASE FLASHBACK ON;
        EXIT;
        EOF
      environment: *oracle_env
      register: flashback_on
      failed_when: flashback_on.rc != 0 and 'ORA-38713' not in flashback_on.stdout   # ORA-38713 = already on
      when: dr_state.stdout is not search('^[^|]*[|]YES[|]')

  always:
    - name: Restore standby_file_management=AUTO on the standby
      become: yes
      become_user: "{{ oracle_user }}"
      shell: |
        {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
        ALTER SYSTEM SET standby_file_management=AUTO SCOPE=MEMORY;
        EXIT;
        EOF
      environment: *oracle_env
      changed_when: false
      when: my_live_role == 'PHYSICAL STANDBY'

    - name: Resume redo apply on the standby (broker APPLY-ON)
      become: yes
      become_user: "{{ oracle_user }}"
      shell: >-
        {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ my_db_unique_name | upper }}
        "EDIT DATABASE {{ my_db_unique_name }} SET STATE='APPLY-ON'"
      environment: *oracle_env
      register: apply_on
      changed_when: true
      when: my_live_role == 'PHYSICAL STANDBY'

    - name: Wait until redo apply (MRP) is running again
      become: yes
      become_user: "{{ oracle_user }}"
      shell: |
        {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
        SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
        SELECT 'MRP=' || COUNT(*) FROM v$managed_standby WHERE process LIKE 'MRP%';
        EXIT;
        EOF
      environment: *oracle_env
      register: mrp_on
      retries: 12
      delay: 5
      until: "'MRP=1' in mrp_on.stdout"
      changed_when: false
      when: my_live_role == 'PHYSICAL STANDBY'
  tags: [dr_prep]

- name: Show the result
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT 'flashback_on=' || flashback_on FROM v$database;
    SELECT 'srls thread ' || thread# || ': ' || COUNT(*) FROM v$standby_log GROUP BY thread#;
    EXIT;
    EOF
  environment: *oracle_env
  register: dr_result
  changed_when: false
  tags: [dr_prep]

- name: Display DR prep result
  debug:
    msg: "{{ my_db_unique_name }} ({{ my_live_role }}): {{ dr_result.stdout_lines | map('trim') | select | list }} | {{ srl_fix.stdout | default('') | trim }}"
  tags: [dr_prep]

# Role-based services orcl_rw / orclpdb1_rw that run only on the current
# primary, so SQL Developer / clients follow switchovers and failovers.
- name: Role-based read-write services
  include_tasks: rw_service.yml
  tags: [dr_prep, rw_service]
```

Two live lessons are baked into it:
1. **A broker `EDIT DATABASE … SET STATE` issued on a standby is forwarded
   to the primary.** With OS auth (`dgmgrl /`) the change went through, but
   dgmgrl printed only `Connected` after about 45 s, so a check for
   "Succeeded" failed. It now connects with SYS + password and verifies the
   **outcome** (MRP gone / back) via `v$managed_standby`.
2. **`set_fact` turned `"YES"` into boolean `True`.** So
   `my_flashback != 'YES'` was always true, and `FLASHBACK ON` reran with
   ORA-38713. Flashback is now tested on the raw query string, ORA-38713 is
   tolerated, and the whole maintenance block runs only when something is
   missing.

### 1. New role task: `ansible/roles/oracle_dg/tasks/switchover.yml`

Invoked with `--limit` against the single host being promoted — every task
here runs only on that host, same pattern the MSSQL guide's `failover.yml`
uses with `-l vm1`/`-l vm2`.

```yaml
---
# Planned Data Guard switchover: zero data loss. The broker must report the
# target "Ready for Switchover: Yes" first. Invoked with --limit <target>,
# the host whose database should END UP primary.
#
# oracle_role (inventory) only says which db_unique_name a host OWNS
# (vm3 -> orcl_p, vm4 -> orcl_s, fixed at creation). Every role decision
# comes from a live query, never from that label.
#
# The broker connection uses SYS + password, not OS auth ("/"): during a
# switchover the broker restarts the old primary through its static
# _DGMGRL listener service, which needs real credentials (VALIDATE showed
# ORA-01017 for that check under OS auth).

- name: Compute db_unique_names for this host and its partner
  set_fact:
    my_db_unique_name: "{{ (oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }}"
    other_db_unique_name: "{{ (oracle_role == 'primary') | ternary(standby_db_unique_name, primary_db_unique_name) }}"
  tags: [switchover]

- name: Verify the local instance answers
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT database_role FROM v$database;
    EXIT;
    EOF
  environment: &oracle_env
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: current_role
  retries: 5
  delay: 5
  until: current_role.rc == 0 and ('PRIMARY' in current_role.stdout or 'STANDBY' in current_role.stdout)
  changed_when: false
  tags: [switchover]

- name: Nothing to do if the target is already primary
  debug:
    msg: "{{ my_db_unique_name }} on {{ inventory_hostname }} is already PRIMARY -- no switchover needed."
  when: (current_role.stdout | trim) == 'PRIMARY'
  tags: [switchover]

- name: Stop here when already primary
  meta: end_host
  when: (current_role.stdout | trim) == 'PRIMARY'

- name: Validate switchover readiness via the broker
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ my_db_unique_name | upper }}
    "VALIDATE DATABASE {{ my_db_unique_name }}"
  environment: *oracle_env
  register: validate_check
  changed_when: false
  tags: [switchover]

- name: Refuse unless the broker says the target is ready
  fail:
    msg: >-
      Refusing switchover: VALIDATE DATABASE {{ my_db_unique_name }} did not report
      "Ready for Switchover: Yes". Broker output: {{ validate_check.stdout }}
  when: validate_check.stdout is not search('Ready for Switchover:\s+Yes')
  tags: [switchover]

- name: Perform the switchover (broker restarts both databases)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ my_db_unique_name | upper }}
    "SWITCHOVER TO {{ my_db_unique_name }}"
  environment: *oracle_env
  register: switchover_result
  failed_when: "'Switchover succeeded' not in switchover_result.stdout"
  changed_when: true
  tags: [switchover]

- name: Wait for the target to report PRIMARY
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT database_role || ' ' || open_mode FROM v$database;
    EXIT;
    EOF
  environment: *oracle_env
  register: post_role
  retries: 12
  delay: 10
  until: post_role.stdout is search('^\s*PRIMARY READ WRITE')
  changed_when: false
  tags: [switchover]

# Right after the switch the broker can briefly show WARNING (e.g. the new
# standby still starting apply), so poll for SUCCESS instead of checking once.
- name: Wait for the broker configuration to report SUCCESS
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ my_db_unique_name | upper }}
    "SHOW CONFIGURATION"
  environment: *oracle_env
  register: post_config
  retries: 30
  delay: 10
  until: post_config.stdout is search('Configuration Status:\s+SUCCESS')
  changed_when: false
  tags: [switchover]

- name: Display result
  debug:
    msg:
      - "{{ switchover_result.stdout_lines | select('search', 'succeeded|new primary') | list }}"
      - "{{ my_db_unique_name }} is now {{ post_role.stdout | trim }}; {{ other_db_unique_name }} is the standby"
      - "{{ post_config.stdout_lines | map('trim') | select | list }}"
  tags: [switchover]
```

**Confirmed live (2026-12-04):** 19.3 `VALIDATE DATABASE` prints
`Ready for Switchover:  Yes` (two spaces). The task matches it with the
regex `Ready for Switchover:\s+Yes`, so spacing changes between patch
levels don't matter. The same goes for `Switchover succeeded, new primary is
"orcl_s"`, which is what `failed_when` checks (dgmgrl can exit 0 even when
a command fails, so the return code alone isn't trusted).

Note what this file does **not** do to the old primary: nothing. Unlike a
task-file-level "old primary cleanup" step, `SWITCHOVER TO` is a single
broker operation that reconfigures **both** databases as part of the same
command — the old primary comes back as a healthy standby automatically,
no separate Ansible task required.

### 2. New role task: `ansible/roles/oracle_dg/tasks/failover.yml`

Invoked with `--limit` against the surviving standby being promoted. No
`VALIDATE DATABASE` precondition here — by definition, you're calling this
because the current primary can't be reached to ask.

```yaml
---
# Forced Data Guard failover: for when the current primary is GONE.
# Under MaxPerformance (ASYNC) any redo the old primary hadn't shipped is lost.
# Invoked with --limit <target>, the surviving standby to promote.
#
# Split-brain guard (not in the original plan): if the partner database is
# still reachable and open READ WRITE as PRIMARY, this refuses. Promoting a
# standby while the old primary still takes writes gives two primaries.
# Use /switchover for a planned role change. For a failover DRILL, take the
# primary down first (e.g. SHUTDOWN ABORT on it).
#
# Afterwards the old primary is "reinstate required": bring it back with
# reinstate.yml (needs Flashback Database ON, see dr_prep.yml).

- name: Compute db_unique_names for this host and its partner
  set_fact:
    my_db_unique_name: "{{ (oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }}"
    other_db_unique_name: "{{ (oracle_role == 'primary') | ternary(standby_db_unique_name, primary_db_unique_name) }}"
  tags: [failover]

- name: Check the local (target) role
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT database_role FROM v$database;
    EXIT;
    EOF
  environment: &oracle_env
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: current_role
  retries: 5
  delay: 5
  until: current_role.rc == 0 and ('PRIMARY' in current_role.stdout or 'STANDBY' in current_role.stdout)
  changed_when: false
  tags: [failover]

- name: Nothing to do if the target is already primary
  debug:
    msg: "{{ my_db_unique_name }} on {{ inventory_hostname }} is already PRIMARY -- no failover needed."
  when: (current_role.stdout | trim) == 'PRIMARY'
  tags: [failover]

- name: Stop here when already primary
  meta: end_host
  when: (current_role.stdout | trim) == 'PRIMARY'

# -L: try the logon once, never prompt. A down primary gives ORA-01034 /
# ORA-12514 / ORA-12541 here, which is exactly the "safe to fail over" case.
- name: Probe the partner database (split-brain guard)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    timeout 30 {{ oracle_home }}/bin/sqlplus -s -L sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }} as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT 'PARTNER=' || database_role || '/' || open_mode FROM v$database;
    EXIT;
    EOF
  environment: *oracle_env
  register: partner_probe
  failed_when: false
  changed_when: false
  tags: [failover]

- name: Refuse while the old primary is still up and open
  fail:
    msg: >-
      Refusing FAILOVER TO {{ my_db_unique_name }}: the partner {{ other_db_unique_name }}
      is still reachable as an open primary ({{ partner_probe.stdout | trim }}).
      That would create two primaries. Use POST /deploy/switchover for a planned
      role change. For a failover drill, stop the primary first (on its host, as
      oracle: sqlplus / as sysdba, SHUTDOWN ABORT) and call /failover again.
  when: partner_probe.stdout is search('PARTNER=PRIMARY/READ WRITE')
  tags: [failover]

- name: Show the partner probe result
  debug:
    msg: "Partner {{ other_db_unique_name }} probe: {{ (partner_probe.stdout | trim) or (partner_probe.stderr | trim) or 'unreachable' }}"
  tags: [failover]

- name: Warn that this operation can lose unshipped redo
  debug:
    msg: >-
      Proceeding with FAILOVER TO {{ my_db_unique_name }}. MaxPerformance (ASYNC)
      transport means redo not yet shipped from {{ other_db_unique_name }} is lost.
  tags: [failover]

- name: Perform the failover
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ my_db_unique_name | upper }}
    "FAILOVER TO {{ my_db_unique_name }}"
  environment: *oracle_env
  register: failover_result
  failed_when: "'Failover succeeded' not in failover_result.stdout"
  changed_when: true
  tags: [failover]

- name: Wait for the target to report PRIMARY READ WRITE
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT database_role || ' ' || open_mode FROM v$database;
    EXIT;
    EOF
  environment: *oracle_env
  register: post_role
  retries: 12
  delay: 10
  until: post_role.stdout is search('^\s*PRIMARY READ WRITE')
  changed_when: false
  tags: [failover]

- name: Broker view after failover (old primary should need reinstatement)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ my_db_unique_name | upper }}
    "SHOW CONFIGURATION"
  environment: *oracle_env
  register: post_config
  changed_when: false
  failed_when: false
  tags: [failover]

- name: Display result
  debug:
    msg:
      - "{{ failover_result.stdout_lines | select('search', 'succeeded|new primary') | list }}"
      - "{{ my_db_unique_name }} is now {{ post_role.stdout | trim }}"
      - "{{ post_config.stdout_lines | map('trim') | select | list }}"
      - "Next: once {{ other_db_unique_name }}'s host is back, POST /deploy/reinstate?target=<its host>"
  tags: [failover]
```

It still does nothing to the old primary itself. After a forced failover,
the old primary (once reachable again) shows in `SHOW CONFIGURATION` as
needing reinstatement (ORA-16661). That's now handled by **`reinstate.yml` /
`POST /deploy/reinstate`** (section 2b below), which needs Flashback
Database ON from before the failover (section 0, `dr_prep`). Without
flashback, the fallback is a full `standby.yml` re-duplication, which is
the sync-rebuild guide's job.

**Split-brain guard (added):** the original plan would promote the standby
even while the old primary was still up and open, giving two primaries.
The task now probes the partner over its TNS alias first and refuses if it
answers `PRIMARY/READ WRITE`. Tested live: `POST /failover?target=vm4`
with VM3 healthy → `failed` in 10 s with "Refusing FAILOVER TO orcl_s …",
and the broker config is unchanged.

### 2b. New role task: `ansible/roles/oracle_dg/tasks/reinstate.yml` (added during the build)

Brings the old primary back after a forced failover:
`POST /deploy/reinstate?target=<its host>`. If needed it starts the
instance `MOUNT` (after a failover the broker blocks it from opening,
ORA-16649). It then asks the **new** primary's broker to `REINSTATE
DATABASE`, which flashes it back to the failover SCN and converts it to a
physical standby, and waits for `SUCCESS`.

```yaml
---
# Bring a database that was failed over FROM back into the configuration as
# a physical standby. Invoked with --limit <host to reinstate>.
#
# Needs Flashback Database ON on that database from BEFORE the failover
# (dr_prep.yml). Without it REINSTATE fails and the only way back is a fresh
# RMAN duplicate (standby.yml after wiping the old database).
#
# After a failover, the broker blocks the old primary from opening
# (ORA-16649), so it's started MOUNT here. REINSTATE is issued while
# connected to the NEW primary (the partner), which owns the configuration.

- name: Compute db_unique_names for this host and its partner
  set_fact:
    my_db_unique_name: "{{ (oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }}"
    other_db_unique_name: "{{ (oracle_role == 'primary') | ternary(standby_db_unique_name, primary_db_unique_name) }}"
  tags: [reinstate]

- name: Check the local instance state
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT 'STATE=' || status FROM v$instance;
    EXIT;
    EOF
  environment: &oracle_env
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: instance_state
  changed_when: false
  failed_when: false
  tags: [reinstate]

- name: Start the instance MOUNT if it is down (or only NOMOUNT)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    {% if 'STATE=STARTED' in instance_state.stdout %}
    ALTER DATABASE MOUNT;
    {% else %}
    STARTUP MOUNT;
    {% endif %}
    EXIT;
    EOF
  environment: *oracle_env
  when: "'STATE=MOUNTED' not in instance_state.stdout and 'STATE=OPEN' not in instance_state.stdout"
  tags: [reinstate]

- name: Ask the new primary's broker about this database
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }}
    "SHOW DATABASE {{ my_db_unique_name }}"
  environment: *oracle_env
  register: member_status
  changed_when: false
  failed_when: false
  retries: 6
  delay: 10
  until: member_status.stdout is search('Database Status|ORA-16661|ORA-16795')
  tags: [reinstate]

- name: Reinstate this database as a standby
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }}
    "REINSTATE DATABASE {{ my_db_unique_name }}"
  environment: *oracle_env
  register: reinstate_result
  failed_when: reinstate_result.stdout is not search('Reinstatement of database .* succeeded')
  changed_when: true
  when: member_status.stdout is search('ORA-16661|[Rr]einstate')
  tags: [reinstate]

- name: Wait for the broker configuration to report SUCCESS
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ other_db_unique_name | upper }}
    "SHOW CONFIGURATION"
  environment: *oracle_env
  register: post_config
  retries: 30
  delay: 10
  until: post_config.stdout is search('Configuration Status:\s+SUCCESS')
  changed_when: false
  tags: [reinstate]

- name: Display result
  debug:
    msg:
      - "{{ (reinstate_result.stdout_lines | default(['no reinstatement needed'])) | select('search', 'succeeded|einstat') | list }}"
      - "{{ post_config.stdout_lines | map('trim') | select | list }}"
  tags: [reinstate]
```

Playbooks `dr_prep.yml` (both hosts) and `reinstate.yml` (single-target
assert, like switchover/failover) follow the same shape as 3 and 4 below.

### 2c. New role task: `ansible/roles/oracle_dg/tasks/rw_service.yml` (added for SQL Developer / clients)

Included at the end of `dr_prep.yml`. It creates **role-based services**
`orcl_rw` (CDB) and `orclpdb1_rw` (PDB) that run only on the current primary,
so one connect string listing both hosts always reaches the primary. See
"SQL Developer during a switchover/failover" below. It depends on dynamic
listener registration working on **both** hosts, which needed the
`LISTENER_ORCL` template fix (see Live results).

```yaml
---
# Role-based "read-write" services that follow the primary.
#   {{ rw_service_name }}      in CDB$ROOT  (e.g. orcl_rw)
#   {{ pdb_rw_service_name }}  in the PDB   (e.g. orclpdb1_rw)
# They run ONLY on whichever database is currently PRIMARY, so a client
# connect string that lists BOTH hosts (FAILOVER=on) always lands on the
# primary, before and after a switchover or failover. No static listener
# entries for these names: if the standby's listener statically knew them,
# connections could land on the mounted standby.
#
# Runs only where the live role is PRIMARY. The services, triggers and
# PDB saved state are dictionary objects, so redo carries them to the standby
# and they're already there when it becomes primary.

- name: Read the live role
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT 'ROLE=' || database_role FROM v$database;
    EXIT;
    EOF
  environment: &oracle_env
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: rw_role
  changed_when: false
  tags: [rw_service]

- name: Create the role-based services, triggers and PDB saved state (primary only)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    WHENEVER SQLERROR EXIT FAILURE
    SET SERVEROUTPUT ON FEEDBACK OFF
    -- CDB root service (ORA-44303 = already exists)
    BEGIN
      DBMS_SERVICE.CREATE_SERVICE(service_name => '{{ rw_service_name }}', network_name => '{{ rw_service_name }}');
      DBMS_OUTPUT.PUT_LINE('RW_CHANGED created {{ rw_service_name }}');
    EXCEPTION WHEN OTHERS THEN IF SQLCODE != -44303 THEN RAISE; END IF;
    END;
    /
    -- Start/stop by role, on open and on every role change. On a new primary
    -- also open the PDBs (their own startup trigger then starts the PDB service).
    CREATE OR REPLACE TRIGGER sys.dg_rw_service_startup AFTER STARTUP ON DATABASE
    BEGIN
      IF SYS_CONTEXT('USERENV', 'DATABASE_ROLE') = 'PRIMARY' THEN
        DBMS_SERVICE.START_SERVICE('{{ rw_service_name }}');
      END IF;
    EXCEPTION WHEN OTHERS THEN NULL;
    END;
    /
    CREATE OR REPLACE TRIGGER sys.dg_rw_service_rolechange AFTER DB_ROLE_CHANGE ON DATABASE
    BEGIN
      IF SYS_CONTEXT('USERENV', 'DATABASE_ROLE') = 'PRIMARY' THEN
        BEGIN EXECUTE IMMEDIATE 'ALTER PLUGGABLE DATABASE ALL OPEN'; EXCEPTION WHEN OTHERS THEN NULL; END;
        DBMS_SERVICE.START_SERVICE('{{ rw_service_name }}');
      ELSE
        DBMS_SERVICE.STOP_SERVICE('{{ rw_service_name }}');
      END IF;
    EXCEPTION WHEN OTHERS THEN NULL;
    END;
    /
    -- Start it now (ORA-44305 = already running)
    BEGIN DBMS_SERVICE.START_SERVICE('{{ rw_service_name }}');
    EXCEPTION WHEN OTHERS THEN IF SQLCODE != -44305 THEN RAISE; END IF;
    END;
    /
    -- PDB service + PDB-level startup trigger
    ALTER SESSION SET CONTAINER = {{ oracle_pdb_name }};
    BEGIN
      DBMS_SERVICE.CREATE_SERVICE(service_name => '{{ pdb_rw_service_name }}', network_name => '{{ pdb_rw_service_name }}');
      DBMS_OUTPUT.PUT_LINE('RW_CHANGED created {{ pdb_rw_service_name }}');
    EXCEPTION WHEN OTHERS THEN IF SQLCODE != -44303 THEN RAISE; END IF;
    END;
    /
    CREATE OR REPLACE TRIGGER sys.dg_rw_service_pdb_startup AFTER STARTUP ON DATABASE
    BEGIN
      IF SYS_CONTEXT('USERENV', 'DATABASE_ROLE') = 'PRIMARY' THEN
        DBMS_SERVICE.START_SERVICE('{{ pdb_rw_service_name }}');
      END IF;
    EXCEPTION WHEN OTHERS THEN NULL;
    END;
    /
    BEGIN DBMS_SERVICE.START_SERVICE('{{ pdb_rw_service_name }}');
    EXCEPTION WHEN OTHERS THEN IF SQLCODE != -44305 THEN RAISE; END IF;
    END;
    /
    ALTER SESSION SET CONTAINER = CDB$ROOT;
    -- reopen the PDB automatically after any restart (saved state replicates too)
    ALTER PLUGGABLE DATABASE {{ oracle_pdb_name }} SAVE STATE;
    EXIT;
    EOF
  environment: *oracle_env
  register: rw_setup
  changed_when: "'RW_CHANGED' in rw_setup.stdout"
  when: "'ROLE=PRIMARY' in rw_role.stdout"
  tags: [rw_service]

- name: Show which services the primary now offers
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF LINESIZE 300
    SELECT 'active services: ' || LISTAGG(name || '(con ' || con_id || ')', ',') WITHIN GROUP (ORDER BY name)
    FROM v$active_services WHERE name IN ('{{ rw_service_name }}', '{{ pdb_rw_service_name }}');
    EXIT;
    EOF
  environment: *oracle_env
  register: rw_services
  changed_when: false
  when: "'ROLE=PRIMARY' in rw_role.stdout"
  tags: [rw_service]

- name: Display role-based services
  debug:
    msg: "{{ inventory_hostname }} {{ (rw_role.stdout | trim) }}: {{ (rw_services.stdout | default('standby -- services not started here (by design)')) | trim }}"
  tags: [rw_service]
```

### 3. New playbook: `ansible/playbooks/switchover.yml`

```yaml
---
# Always called with --limit <vm3|vm4> by the API; refuses to run unscoped.
- name: Planned Data Guard switchover to the --limit host (zero data loss)
  hosts: oracle_servers
  become: yes
  gather_facts: no

  pre_tasks:
    - name: Require exactly one target host (--limit vm3 or vm4)
      assert:
        that:
          - ansible_play_hosts_all | length == 1
        fail_msg: "Run with --limit vm3 or --limit vm4 -- this playbook acts on the single host that should end up primary (or be reinstated)."
      run_once: true

  tasks:
    - name: Run switchover tasks
      include_role:
        name: oracle_dg
        tasks_from: switchover.yml
```

### 4. New playbook: `ansible/playbooks/failover.yml`

```yaml
---
# Always called with --limit <vm3|vm4> by the API; refuses to run unscoped.
- name: Forced Data Guard failover to the --limit host (old primary must be down)
  hosts: oracle_servers
  become: yes
  gather_facts: no

  pre_tasks:
    - name: Require exactly one target host (--limit vm3 or vm4)
      assert:
        that:
          - ansible_play_hosts_all | length == 1
        fail_msg: "Run with --limit vm3 or --limit vm4 -- this playbook acts on the single host that should end up primary (or be reinstated)."
      run_once: true

  tasks:
    - name: Run failover tasks
      include_role:
        name: oracle_dg
        tasks_from: failover.yml
```

`hosts: oracle_servers` plus `--limit <target>` from the deployer (below)
scopes each playbook to a single host. **Added:** a `pre_tasks` assert
refuses an unscoped run (`ansible_play_hosts_all | length == 1`), so
running `ansible-playbook switchover.yml` by hand without `-l` can't act on
both hosts. `gather_facts: no`, because nothing uses facts and it saves a
round trip.

### 5. `app/deployer.py` additions

Add these two methods to `AnsibleOracleDeployer` (no new status method
needed — `deploy_validate` already exists from the build guide and is
reused directly, both here and by the routes below):

```python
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
```

### 6. `app/routes/deploy.py` additions

```python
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
```

`target` is a plain query parameter: a text field in Swagger's "Try it
out". All four routes go through `deployer.start_task`, so they get the
**409 guard** from the build: no transition can start while any other
mutating task (install, standby, another transition, …) is queued or
running. Status: `GET /deploy/status`, `GET /logs/latest?source=ansible`,
or `POST /deploy/validate`.

### 7. Docs updated

- This doc: listings regenerated from the real files; status, run steps,
  live results.
- [`oracle-fastapi-build-from-scratch.md`](oracle-fastapi-build-from-scratch.md):
  build journal, lessons learned and the open-items tracker now include the
  failover work; `primary_db.yml` listing shows `THREAD 1` SRLs.

## Run it — CLI (from anywhere that can reach VM3:8001)

```bash
B=http://192.168.70.131:8001/api/v1
# 0. once: flashback + THREAD 1 SRLs on both sides (no-op if already done)
curl -X POST $B/deploy/dr-prep
# precheck (or just: dgmgrl / "show configuration" on VM3 as oracle)
curl -X POST $B/deploy/validate

# 1. planned switchover: vm4 becomes primary, vm3 becomes standby
curl -X POST "$B/deploy/switchover?target=vm4"
curl $B/deploy/status        # wait for "success" (~3 min)

# 2. switch back
curl -X POST "$B/deploy/switchover?target=vm3"
```

Each call returns a `task_id` straight away. Poll `GET /deploy/status` or
watch `GET /logs/latest?source=ansible`. A second click while one is
running → HTTP 409.

## Run it — forced failover drill (vm3 primary "dies", vm4 takes over, vm3 is reinstated)

**Done live on 2026-12-04, all steps passed.** See Live results. With OS
auto-start installed, a rebooted host comes back in the right mode by
itself: OPEN as primary, MOUNT as standby, blocked as "needs reinstate"
if it was failed over from.

Prerequisite: `/dr-prep` has run (Flashback ON both sides). Otherwise step
4 can't work.

```bash
# 1. on VM3, simulate the primary crashing (database only; the VM, controller
#    and API keep running):
sudo -iu oracle
sqlplus / as sysdba
SHUTDOWN ABORT
exit

# 2. promote the standby (the split-brain guard now sees the partner down and allows it)
curl -X POST "$B/deploy/failover?target=vm4"
#    -> vm4 PRIMARY READ WRITE; SHOW CONFIGURATION lists orcl_p as needing reinstatement

# 3. (optional) write something on the new primary, to see it arrive on vm3 after reinstate

# 4. bring vm3's database back as the standby (flashback to the failover SCN + convert)
curl -X POST "$B/deploy/reinstate?target=vm3"
#    -> broker SUCCESS: orcl_s primary, orcl_p physical standby

# 5. back to the original layout
curl -X POST "$B/deploy/switchover?target=vm3"
```

Under MaxPerformance (ASYNC), any redo VM3 hadn't shipped when it was
aborted is lost. That's the point of the drill.

## Run it — Swagger UI

`http://192.168.70.131:8001/api/docs` → **deployment**:
1. **POST `/deploy/dr-prep`** → Execute (once).
2. **POST `/deploy/switchover`** → `target` = `vm4` → Execute. Poll
   **GET `/deploy/status`** until `success`.
3. Same with `target` = `vm3` to switch back.
4. Failover drill: SHUTDOWN ABORT on VM3 (above), then **POST
   `/deploy/failover`** `target=vm4`, then **POST `/deploy/reinstate`**
   `target=vm3`, then **switchover** `target=vm3`.

## Logs to watch during a role transition

Open these **before** clicking. The full reference (every log on VM3 and
VM4, with purpose) is in
[`oracle-fastapi-build-from-scratch.md` → Log files](oracle-fastapi-build-from-scratch.md#log-files-where-how-to-view-and-what-for).

| Where | Command (as `devops`) | What you'll see during a switchover / failover / reinstate |
|---|---|---|
| VM3 | `tail -F ~/devops/my-devops-project/python-fastapi-oracle-dg/logs/ansible.log` | The playbook's tasks: VALIDATE → SWITCHOVER (one long task, output at the end) → wait PRIMARY → wait SUCCESS (retries) |
| VM3 | `sudo tail -F /opt/oracle/diag/rdbms/orcl_p/orcl/trace/drcorcl.log` | Broker steps on `orcl_p`: "Switchover to … in progress", conversion to standby/primary, restart, health checks |
| VM4 | `sudo tail -F /opt/oracle/diag/rdbms/orcl_s/orcl/trace/drcorcl.log` | The other half of the same broker operation |
| VM3 | `sudo tail -F /opt/oracle/diag/rdbms/orcl_p/orcl/trace/alert_orcl.log` | `ALTER DATABASE COMMIT TO SWITCHOVER`, "End-Of-REDO", shutdown/restart, `MRP0` starting (when becoming standby) or "Opening database" / PDB open (when becoming primary), `dg_rw_service` effects (services) |
| VM4 | `sudo tail -F /opt/oracle/diag/rdbms/orcl_s/orcl/trace/alert_orcl.log` | Mirror image of the above; for a **failover**: "Terminal Recovery", "Failover succeeded"; for **reinstate**: "FLASHBACK DATABASE TO SCN", "Convert to physical standby" (on the old primary) |
| both | `sudo -iu oracle lsnrctl status \| grep -E "^Service\|READY"` | After the switch, `orcl_rw`/`orclpdb1_rw` READY only on the new primary (allow up to about 1 minute) |
| VM3 | `tail -F …/python-fastapi-oracle-dg/logs/app.log` | `Task … (switchover-vm4) running` → `succeeded` / `failed -- <reason>` |

## SQL Developer during a switchover/failover

`tools/sqldeveloper/dg_connections.json` (re-import it; see the build
guide's SQL Developer section):
- **DG1 / DG2** (`orcl_rw` / `orclpdb1_rw`, both hosts, `FAILOVER=on`):
  **follow the primary.** Verified 2026-12-04:
  - VM3 primary → `orcl_p … devops_VM3`
  - after `switchover?target=vm4` → `orcl_s PRIMARY … devops_VM4`
  - after switching back → `orcl_p … devops_VM3`

  The connection strings never change.
- **DG3 / DG4**: VM3 / VM4 by host, `UR=A`, so they work whether that
  database is primary or mounted standby.
- **During the switch**, open DG1/DG2 sessions are disconnected; reconnect
  after the API reports success. For up to about 1 minute after a role
  change, DG1/DG2 can get ORA-12514 while the new primary registers its
  services. A mounted standby only answers `v$` views.
- `dg_status.sql`: F5 on DG1 (the primary) and on the standby's host
  connection (DG4 while VM3 is primary, DG3 after a switchover).

## Verification

```bash
# on either DB host, as oracle (OS auth; no password needed)
dgmgrl / "show configuration"
dgmgrl / "validate database orcl_s"     # or orcl_p, whichever is the standby
sqlplus / as sysdba
SELECT db_unique_name, database_role, open_mode, flashback_on FROM v$database;
```
SQL Developer: see "SQL Developer during a switchover/failover" above.

## Live results and lessons (2026-12-04)

| Test | Result |
|---|---|
| Preflight `VALIDATE DATABASE orcl_s` | Ready for Switchover: Yes; **Flashback Off** both; **Insufficient SRLs** both directions (thread-0 SRLs) → `dr_prep` added |
| `VALIDATE STATIC CONNECT IDENTIFIER FOR ALL` (SYS) | both `_DGMGRL` identifiers OK (with OS auth it shows ORA-01017; the broker needs a real password to restart instances) |
| `/dr-prep` run 1 | vm3 OK (flashback YES, 4 THREAD 1 SRLs); vm4 failed: OS-auth broker edit forwarded silently → fixed (SYS connect + MRP check) |
| `/dr-prep` run 2 | vm4 OK; vm3 hit the `set_fact` `"YES"`→bool trap → ORA-38713 → fixed |
| `/dr-prep` run 3 | ✅ both `changed=0`, 10 s, no apply pause |
| `/switchover?target=vm4` | ✅ 160 s: "Switchover succeeded, new primary is orcl_s"; then `SWITCH LOGFILE` on vm4 → vm3 MRP0 applying seq 15, lag 0 |
| `/switchover?target=vm3` | ✅ 270 s, of which ~60 s was the broker settling WARNING→SUCCESS (hence the 30×10 s poll) |
| `/failover?target=vm4` with vm3 up | ✅ refused in 10 s (split-brain guard), config unchanged |
| `/dr-prep` with `rw_service` | ✅ `orcl_rw(con 1)`, `orclpdb1_rw(con 3)` active on vm3 only |
| SQL Developer connections after `switchover?target=vm4` | ❌ DG1/DG2 ORA-12514 on vm4. VM4 had **never registered dynamically** (`local_listener=LISTENER_ORCL` didn't resolve there). Fixed: alias in `tnsnames.ora` on every host + re-set `local_listener` + `ALTER SYSTEM REGISTER` (`network.yml`) |
| …after the fix (vm4 primary) | ✅ DG1/DG2 → `orcl_s PRIMARY devops_VM4`; DG3/DG4 OK |
| `/switchover?target=vm3` after the listener fix | ✅ **70 s** (was 270 s); DG1/DG2 → `orcl_p devops_VM3` |
| Drill: `SHUTDOWN ABORT` on vm3 (primary) → `/failover?target=vm4` | ✅ **40 s**; guard saw ORA-01034 (partner down) and allowed it; broker: `orcl_p` ORA-16661 needs reinstatement |
| Data check on the new primary | ✅ **zero data loss**: the row committed seconds before the abort (no log switch) was there |
| Reboot vm4 while primary | ✅ `oracle-dg.service` opened it in about 1 min; rw services re-registered |
| `/reinstate?target=vm3` | ✅ **70 s**: "Reinstatement of database orcl_p succeeded" (flashback + convert) |
| Reboot vm3 while standby (+ API host) | ✅ mounted, MRP back about 25 s later, API back |
| `/switchover?target=vm3` | ✅ 60 s; row written on vm4 during the outage present on vm3; SQL Developer DG1/DG2 followed every move |

Lessons:
- Use **SYS + password** for broker commands that restart instances or
  change state (`SWITCHOVER`, `FAILOVER`, `REINSTATE`, `EDIT … STATE`).
  OS auth is fine for read-only `SHOW`/`VALIDATE` on the local host.
- **Judge dgmgrl by its output or by the database state, not by the exit
  code.** It returns 0 even when a command didn't do what you asked.
- **After a switchover the broker needs about 1 minute** before `SHOW
  CONFIGURATION` goes from WARNING to SUCCESS. Poll; don't assert once.
- **Standby redo logs need an explicit `THREAD 1`** in 19c, or the broker
  reports Insufficient SRLs.
- **Turn on Flashback before you need it.** Reinstatement after a failover
  depends on flashback logs from before the failover.
- **The drill in numbers:** failover 40 s, reinstate 70 s, switchback 60 s.
  ASYNC RPO was zero, because real-time transport had already shipped the
  last commit. Sequence/identity caches are lost on failover, so expect
  gaps.
- After a failover, the old primary must not just be started: the broker
  blocks it from opening (ORA-16649) until `REINSTATE`. The OS auto-start
  script treats that as expected.
- **Dynamic registration must work on both hosts**, or role-based services
  (and anything else non-static) vanish after a switchover.
  `lsnrctl status` should show `READY` entries on the standby's host too.
  The broker's slow WARNING→SUCCESS settle (about 60 s) mostly went away
  once VM4 registered properly (switchover 270 s → 70 s).
- `set_fact` can coerce `"YES"`/`"NO"`/`"true"` strings to booleans. Compare
  against raw output or cast deliberately.

## What this lab's DR setup doesn't cover

Worth knowing as you build this, not because it needs fixing right now:
- **No Fast-Start Failover.** No Observer process is configured, so
  nothing detects an outage and fails over automatically — this guide's
  endpoints are the entire mechanism, the direct Oracle equivalent of the
  MSSQL lab having no cluster manager. Production DG setups add FSFO with
  a third host running the Observer for exactly this reason.
- **No TNS/SCAN-level client redirection.** Callers must know which host
  is currently primary (`POST /deploy/validate`) — there's no single
  connect string that transparently follows the primary role.
- **No monitoring/alerting** triggers any of this automatically. You are
  the monitoring in this lab.
