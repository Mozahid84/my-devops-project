# Oracle Data Guard Lab Rewind & Teardown — Implementation

> This is the concrete, Oracle-specific implementation of the generic pattern
> sketched in [`oracle-rewind-and-teardown-design.md`](oracle-rewind-and-teardown-design.md).
> That doc is a template shared with the MSSQL/MySQL design docs; this one is
> traced from the actual task files planned in
> [`oracle-fastapi-build-from-scratch.md`](oracle-fastapi-build-from-scratch.md)
> and is meant to be followed step by step, by hand, to implement it — the
> same relationship
> [`mssql-rewind-and-teardown-implementation.md`](mssql-rewind-and-teardown-implementation.md)
> has to the MSSQL build guide.
>
> **Status (2026-12-05): implemented and live-tested** in
> `python-fastapi-oracle-dg/`. There are two levels, like the MSSQL service:
> **level 1** `POST /deploy/teardown` (DG config + both databases, software
> kept), with `POST /deploy/rewind` = teardown + the **same steps as
> `/full-dg`**. **Level 2** is `POST /deploy/reset-baseline` = teardown +
> uninstall (bare VMs; `/u01` and the staged RPM kept), then `/full-dg`
> rebuilds. `GET /deploy/rewind-plan` describes it. Every listing below is
> the real code. Live results are at the end; differences from this plan are
> in [How it ended up](#how-it-ended-up-differences-from-the-plan).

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
>
> **Teardown impact of the RPM:** `uninstall.yml`'s `deinstall` step (Part 3) doesn't fit an
> RPM install. Use `dnf remove -y oracle-database-ee-19c` (optionally also
> `oracle-database-preinstall-19c`), then `umount /opt/oracle`, remove its fstab bind
> entry, and `rm -rf /u01/oracle/*` (plus `/u01/swapfile` and its fstab line, if you
> want a fully bare `/u01`). The staged RPM at `/u01/stage/` sits beside `software/`
> and, like it, must **not** be deleted: it can't be re-downloaded by script.

## Context

`python-fastapi-oracle-dg/` (per the build guide) has no reverse path at
all yet — `POST /deploy/site`, `/standby`, and `/dataguard` only build
forward. Once you've built a pair once and want to retry with a fix, or
just want the lab back to a clean state, the only option today is manual
SSH + `dbca -deleteDatabase` + `deinstall` by hand. This plan adds real
Ansible task files + FastAPI endpoints for that, in the same tree the build
guide creates: `python-fastapi-oracle-dg/ansible/`. There's no AWX/GitLab
equivalent tree for Oracle the way `ansible-mssql-deploy/` diverges from
`python-fastapi-mssql/ansible/` — this is the only Oracle automation that
exists or is planned, so there's no scope question to resolve here the way
the MSSQL plan had to call one out.

Decisions, matching the MSSQL plan's precedent:
- **Safety**: new endpoints fire immediately, same as `install`/`standby`/`dataguard` today — no confirmation gate.
- **`reset-baseline`**: wipes Oracle back to a bare VM only. It does not reinstall — call `POST /deploy/install` (or `/full-dg`) afterward.
- **`software/` is never touched.** Unlike the MSSQL build's `local_backup_dir`/`local_cert_relay_dir` (both fully regenerable from a live database), the Oracle install zip in `python-fastapi-oracle-dg/software/` on the controller (VM1) was manually downloaded from Oracle and can't be re-fetched with a `curl`. Neither `teardown.yml` nor `uninstall.yml` deletes anything under `software/` — only `local_cert_relay_dir` (the password-file relay, trivially regenerable) gets cleared, the same way the MSSQL plan clears its cert relay dir but not, say, the AdventureWorks source `.bak` on the controller (which doesn't exist as a controller-side file in that build in the first place — this is a genuinely new distinction Oracle's teardown has to make that MSSQL's didn't).

The end goal: get the code changes in place, then run a **reset-baseline → full-dg**
cycle as proof the build goes straight through on a genuinely bare VM pair,
the same proof point the MSSQL plan used.

## How it ended up (differences from the plan)

| Plan said | Built / why |
|---|---|
| Broker config removed "from vm3" | Removed from whichever database is **live PRIMARY**: roles may have been swapped by `/switchover` or `/failover`. |
| `dbca -deleteDatabase` on the primary, manual delete on the standby | **Both deleted the same way**: stop → delete files. With OMF, the files are under `oradata/<DB_UNIQUE_NAME>/` and `fast_recovery_area/<DB_UNIQUE_NAME>/`, plus `admin/*`. dbca would also miss the broker files. |
| Remove spfile/pfile/orapw | Also the **broker config files `dr1*.dat`/`dr2*.dat`**, `hc_*.dat`, `lk*`. A rebuilt primary starts with `dg_broker_start=TRUE` and would pick up the old broker configuration. |
| Leave `/etc/oratab` | **Remove the `orcl:` line.** Otherwise dbca refuses to reuse SID `orcl`. `site.yml` (autostart) re-adds it. |
| n/a (no auto-start then) | **Stop + disable `oracle-dg.service`** so a reboot doesn't try to start a deleted database; `site.yml` re-enables it. |
| Listener left running | Stopping the unit also stops the listener, so teardown **starts it again** (the first run showed `listener=0`). |
| `uninstall.yml`: `deinstall` tool | RPM install → **`dnf remove oracle-database-ee-19c`** and `oracle-database-preinstall-19c`, then unmount the `/opt/oracle` bind mount (and fstab), remove the swapfile (and fstab), `/u01/oracle`, the units/script, the oracle user + 7 groups. |
| "software/ is never touched" | Same rule where the RPM really lives: **`/u01/stage/<rpm>` and `/u01` are kept**; a test asserts uninstall never deletes them. |
| `rewind` = teardown + `site.yml -l vm3` (then standby/dataguard by hand) | **`rewind` = teardown + the full `/full-dg` steps** (`site`, `standby`, `dataguard`, `dr_prep`). `full-dg` is idempotent, so the software/OS steps are skipped and only the databases and DG are rebuilt. `/full-dg` gained `dr_prep` (Flashback, THREAD 1 SRLs, `orcl_rw` services), so every rebuild comes back DR-ready. |
| — | `prep.yml` used to overwrite the oracle OS password on every run; now it sets one only if the account has none (`passwd -S` = LK/NP), so a hand-set password survives `rewind`. |
| Diagnostics deleted | Level 1 **keeps `/opt/oracle/diag`** (alert/broker/listener logs) for review; level 2 removes them with `/u01/oracle`. |

## What state actually needs reversing

Traced from the task files planned in the build guide:

| Created by | State | Reversed by |
|---|---|---|
| `prep.yml` | oracle user/groups, `ORACLE_BASE`/`ORACLE_HOME`/inventory/data/FRA/stage directories, kernel params, resource limits, SELinux permissive, THP-disabled grub entry | `uninstall.yml` (new) — directories and the user/groups only; kernel params, limits, SELinux, and grub are deliberately left alone, see below |
| `stage_software.yml` + `install_software.yml` | staged zip + extracted software under `ORACLE_HOME`, central inventory registration, `.bash_profile` env block | `uninstall.yml` (new) |
| `listener.yml` | `listener.ora`/`tnsnames.ora`, running listener process | `uninstall.yml` (new) — `teardown.yml` leaves the listener running, same way MSSQL's `teardown.yml` leaves `mssql-server` running |
| `primary_db.yml` | primary database `orcl` (`db_unique_name=orcl_p`), force logging, standby redo logs, DG transport params, password file relayed to controller | `teardown.yml` (new) |
| `standby_prep.yml` + `duplicate_standby.yml` | standby instance + duplicated database `orcl` (`db_unique_name=orcl_s`), managed recovery running | `teardown.yml` (new) |
| `dataguard_broker.yml` | broker configuration `orcl_dg` (both databases registered) | `teardown.yml` (new) |
| `site.yml` post_tasks | `/tmp/oracle_deployment_<host>.txt` | both |

**Ordering note (why `teardown.yml` removes the broker configuration before
touching either database) — and how this differs from the MSSQL AG's
ordering:** the MSSQL plan drops the Availability Group independently on
*each* replica, because `CLUSTER_TYPE=NONE` leaves no shared state for one
side to clean up on the other's behalf. Oracle's broker configuration is the
opposite shape — `REMOVE CONFIGURATION` is a **single** `dgmgrl` command,
issued once against the primary, that updates broker metadata stored in
*both* databases' control files at once. It only works while both instances
are still reachable (primary `OPEN`, standby at least `MOUNTED`), so it has
to run **before** either database is shut down or deleted — the reverse of
the MSSQL case, where the AG drop has to happen on both nodes precisely
*because* there's no single command that reaches both.

**Why the standby is deleted differently from the primary:** `dbca
-deleteDatabase` assumes an `OPEN`, primary-role database — it doesn't
reliably handle a physical standby sitting in `MOUNTED` state with managed
recovery active. `teardown.yml` therefore uses `dbca -deleteDatabase` on
vm3 (primary, `OPEN`) but does the standby side by hand on vm4: cancel
managed recovery, `SHUTDOWN ABORT` (safe here — everything's about to be
deleted anyway), then remove the standby's datafiles/controlfile/spfile/
password file directly. This is also just what most real-world DG teardown
runbooks do, not an automation shortcut.

**Why `uninstall.yml` doesn't revert kernel params, resource limits,
SELinux, or the THP grub entry:** matching the MSSQL plan's precedent of
leaving the firewalld port-5022 rule alone (re-enabling it is a no-op,
leaving it open is harmless) — these host-level settings are harmless to
leave in place on an Oracle-less VM, and reverting the grub change
specifically would need another reboot to take effect for no real benefit.
If you want a genuinely pristine VM back, that's a manual step, not
something `reset-baseline` attempts.

## File-by-file changes

### 1. New: `python-fastapi-oracle-dg/ansible/roles/oracle_dg/tasks/teardown.yml`

Reverses `dataguard_broker.yml` + `duplicate_standby.yml` + `standby_prep.yml`
+ `primary_db.yml`. Leaves Oracle software and the listener running on both
hosts. Every step is check-then-act or `failed_when: false`, so it's safe to
call on a host that never had a database, or to re-run twice in a row.

```yaml
---
# LEVEL 1 teardown: remove the Data Guard configuration and BOTH databases.
# Keeps: Oracle software (RPM), listener (running), OS prep, /u01, the staged
# RPM, the oracle user. Rebuild with POST /deploy/full-dg (or /rewind, which
# chains teardown + full-dg). Safe to re-run on a host with no database.
#
# Differences from the original plan (oracle-rewind-and-teardown-implementation.md):
# - Roles may have been swapped by switchover/failover, so the broker
#   configuration is removed from whichever database is LIVE primary, not
#   assumed to be vm3.
# - Both databases are removed the same way (stop -> delete files), not dbca on
#   the primary + manual on the standby: OMF layout, broker dr*.dat files and
#   the /etc/oratab line all have to go, or a rebuilt primary reads the old
#   broker config (dg_broker_start=TRUE) and dbca refuses the SID.
# - oracle-dg.service (OS auto-start) is stopped and disabled so a reboot
#   doesn't try to start a deleted database; site.yml re-enables it.
# - Diagnostic logs (/opt/oracle/diag) are KEPT for review; uninstall removes them.

- name: Read the live instance state and role
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT 'STATE=' || i.status || '|ROLE=' || d.database_role FROM v$instance i, v$database d;
    EXIT;
    EOF
  environment: &oracle_env
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: td_state
  changed_when: false
  failed_when: false
  tags: [teardown]

- name: Show what was found
  debug:
    msg: "{{ inventory_hostname }}: {{ (td_state.stdout | trim) if 'STATE=' in td_state.stdout else 'no running instance' }}"
  tags: [teardown]

# One dgmgrl command on the primary updates the broker metadata of both
# members, so it must run while both are still up -- before any shutdown.
# The linear strategy finishes this task on all hosts before the next starts.
- name: Remove the broker configuration (from the live primary)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: >-
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ ((oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name)) | upper }}
    "REMOVE CONFIGURATION"
  environment: *oracle_env
  register: td_broker
  changed_when: "'Removed configuration' in td_broker.stdout"
  failed_when: false
  when: "'ROLE=PRIMARY' in td_state.stdout"
  tags: [teardown]

- name: Stop and disable OS auto-start (oracle-dg.service = SHUTDOWN IMMEDIATE)
  systemd:
    name: oracle-dg.service
    state: stopped
    enabled: no
  failed_when: false
  tags: [teardown]

- name: Make sure no instance is left running (SHUTDOWN ABORT safety net)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SHUTDOWN ABORT;
    EXIT;
    EOF
  environment: *oracle_env
  changed_when: false
  failed_when: false
  tags: [teardown]

- name: Find this database's files in ORACLE_HOME/dbs (spfile, pfile, password file, broker config, locks)
  find:
    paths: "{{ oracle_home }}/dbs"
    patterns:
      - "spfile{{ oracle_sid }}.ora"
      - "init{{ oracle_sid }}.ora"
      - "orapw{{ oracle_sid }}"
      - "dr1*.dat"
      - "dr2*.dat"
      - "hc_{{ oracle_sid }}.dat"
      - "lk*"
      - "snapcf_{{ oracle_sid }}.f"
  register: td_dbs_files
  tags: [teardown]

- name: Find datafiles, FRA and admin (audit) directories
  find:
    paths:
      - "{{ db_data_dir }}"
      - "{{ db_fra_dir }}"
      - "{{ oracle_base }}/admin"
    file_type: any
  register: td_db_dirs
  tags: [teardown]

- name: Delete the database files
  file:
    path: "{{ item }}"
    state: absent
  loop: "{{ (td_dbs_files.files + td_db_dirs.files) | map(attribute='path') | list }}"
  tags: [teardown]

- name: Remove the SID from /etc/oratab (dbca refuses an existing SID)
  lineinfile:
    path: /etc/oratab
    regexp: '^{{ oracle_sid }}:'
    state: absent
  failed_when: false
  tags: [teardown]

- name: Remove the deployment summary
  file:
    path: "/tmp/oracle_deployment_{{ inventory_hostname }}.txt"
    state: absent
  tags: [teardown]

- name: Clear the controller-side password-file relay
  file:
    path: "{{ local_cert_relay_dir }}"
    state: absent
  delegate_to: localhost
  become: false
  run_once: true
  tags: [teardown]

# Stopping oracle-dg.service also stops the listener (oracle-dg-ctl stop does
# both). Level 1 keeps the listener running, like the MSSQL teardown keeps
# mssql-server up (first live run showed listener=0).
- name: Start the listener again (level 1 keeps it running)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/lsnrctl status {{ listener_name }} >/dev/null 2>&1 || {{ oracle_home }}/bin/lsnrctl start {{ listener_name }} >/dev/null
  environment: *oracle_env
  changed_when: false
  tags: [teardown]

- name: Confirm nothing is left
  shell: |
    echo "instances=$(pgrep -c -f '[o]ra_pmon_' || true)"
    echo "oradata=$(ls -A {{ db_data_dir }} 2>/dev/null | wc -l) fra=$(ls -A {{ db_fra_dir }} 2>/dev/null | wc -l)"
    echo "listener=$(pgrep -c -f '[t]nslsnr' || true) software=$(test -x {{ oracle_home }}/bin/sqlplus && echo kept || echo missing)"
  register: td_check
  changed_when: false
  tags: [teardown]

- name: Display teardown result
  debug:
    msg: "{{ inventory_hostname }}: broker={{ 'removed' if (td_broker is changed) else ('n/a' if td_broker is skipped else (td_broker.stdout | default('') | trim)) }} | removed {{ (td_dbs_files.files + td_db_dirs.files) | length }} file(s)/dir(s) | {{ td_check.stdout_lines | join(' | ') }}"
  tags: [teardown]
```

Note what's deliberately absent: nothing under `/u01/stage` or the controller's
`software/`, no `file: state=absent` on `ORACLE_HOME`, and `/opt/oracle/diag` is
kept. Level 1 only removes *database* state; the software is level 2's job.

### 2. New: `python-fastapi-oracle-dg/ansible/roles/oracle_dg/tasks/uninstall.yml`

Deep wipe — Oracle software, the oracle OS user/groups, and every directory
`prep.yml` created. Returns each host to a bare VM.

```yaml
---
# LEVEL 2 (deep wipe), run AFTER teardown.yml (reset-baseline chains them):
# return both hosts to "bare VM + data disk". Rebuild with POST /deploy/full-dg.
#
# Removes: oracle-dg.service + control script, listener, Oracle EE RPM and
#   oracle-database-preinstall-19c, the /opt/oracle bind mount (fstab too),
#   everything under /u01/oracle (software leftovers, inventory, diag logs),
#   the /u01/swapfile (fstab too), the oracle user + its 7 groups, /etc/oratab line.
# KEEPS (deliberately):
#   - /u01 itself and /u01/stage/<rpm>: the 2.7 GB RPM needs an Oracle account
#     to download, so it's never deleted (the original plan's "software/ is
#     never touched" rule, applied to where the RPM actually lives).
#   - CentOS vault repo fix, firewalld 1521, SELinux permissive, THP-off
#     kernel arg, /etc/hosts entries: harmless on an Oracle-less VM, and
#     prep.yml re-applies them idempotently.
#   - The API unit on the controller (it's running this playbook).
# Replaces the zip-era `deinstall` tool: for an RPM install, `dnf remove` is
# the supported uninstall.

- name: Stop and disable oracle-dg.service
  systemd:
    name: oracle-dg.service
    state: stopped
    enabled: no
  failed_when: false
  tags: [uninstall]

- name: Stop the listener and any instance
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/lsnrctl stop {{ listener_name }} >/dev/null 2>&1
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF' >/dev/null 2>&1
    SHUTDOWN ABORT;
    EXIT;
    EOF
    true
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  changed_when: false
  failed_when: false
  tags: [uninstall]

- name: Kill anything still running as oracle (userdel refuses otherwise)
  shell: pkill -9 -u {{ oracle_user }} && echo KILLED || true
  register: td_kill
  changed_when: "'KILLED' in td_kill.stdout"
  tags: [uninstall]

- name: Remove the auto-start unit and control script
  file:
    path: "{{ item }}"
    state: absent
  loop:
    - /etc/systemd/system/oracle-dg.service
    - /usr/local/bin/oracle-dg-ctl
  register: td_units
  tags: [uninstall]

- name: Reload systemd
  systemd:
    daemon_reload: yes
  when: td_units is changed
  tags: [uninstall]

# NOT `dnf remove`: the EE RPM's %preun scriptlet (seen live 2026-12-05)
#   1. runs `chmod -R 777 /tmp` -- strips /tmp's sticky bit on the whole host;
#   2. runs `deinstall -silent -checkonly` as oracle, which failed here
#      ("bash: -p: command not found", missing netca log, "[SEVERE] ...
#      discovering the configuration") -> scriptlet exit 1 -> removal aborted.
# --noscripts skips both. Safe because the next tasks delete /u01/oracle
# (= /opt/oracle) completely anyway, which is all the scriptlet's deinstall
# would have cleaned up.
- name: Remove the Oracle EE RPM without its scriptlets
  shell: |
    if rpm -q {{ oracle_rpm_package }} >/dev/null 2>&1; then
      rpm -e --noscripts {{ oracle_rpm_package }} && echo REMOVED
    fi
  register: td_rpm
  changed_when: "'REMOVED' in td_rpm.stdout"
  tags: [uninstall]

- name: Undo the EE RPM scriptlet's side effects if it ever ran (/tmp sticky bit, deinstall dirs)
  shell: |
    for d in /tmp /tmp/.X11-unix /tmp/.ICE-unix /tmp/.font-unix /tmp/.XIM-unix /tmp/.Test-unix; do
      if [ -d "$d" ] && [ "$(stat -c %a "$d")" != "1777" ]; then chmod 1777 "$d" && echo "FIXED $d"; fi
    done
    for d in /tmp/deinstall_rsp_*; do [ -d "$d" ] && rm -rf "$d" && echo "REMOVED $d"; done
    true
  register: td_tmpfix
  changed_when: "'FIXED' in td_tmpfix.stdout or 'REMOVED' in td_tmpfix.stdout"
  tags: [uninstall]

- name: Remove oracle-database-preinstall-19c (takes its sysctl/limits files with it)
  dnf:
    name: oracle-database-preinstall-19c
    state: absent
  tags: [uninstall]

- name: Unmount the /opt/oracle bind mount and drop it from fstab
  mount:
    path: "{{ oracle_base }}"
    state: absent
  tags: [uninstall]

- name: Turn off and remove the extra swapfile
  shell: |
    if swapon --show=NAME --noheadings | grep -qx '{{ oracle_swapfile }}'; then swapoff {{ oracle_swapfile }} && echo OFF; fi
  register: td_swap
  changed_when: "'OFF' in td_swap.stdout"
  tags: [uninstall]

- name: Drop the swapfile from fstab
  mount:
    src: "{{ oracle_swapfile }}"
    path: none
    fstype: swap
    state: absent
  tags: [uninstall]

- name: Delete Oracle directories and the swapfile (NOT /u01/stage)
  file:
    path: "{{ item }}"
    state: absent
  loop:
    - "{{ oracle_bind_source }}"
    - "{{ oracle_base }}"
    - "{{ oracle_swapfile }}"
  tags: [uninstall]

- name: Remove the oracle OS user and its home
  user:
    name: "{{ oracle_user }}"
    state: absent
    remove: yes
    force: yes
  tags: [uninstall]

- name: Remove the Oracle OS groups
  group:
    name: "{{ item }}"
    state: absent
  loop: "{{ [oracle_group] + oracle_extra_groups }}"
  failed_when: false
  tags: [uninstall]

- name: Remove the SID from /etc/oratab
  lineinfile:
    path: /etc/oratab
    regexp: '^{{ oracle_sid }}:'
    state: absent
  failed_when: false
  tags: [uninstall]

- name: Clear the controller-side password-file relay
  file:
    path: "{{ local_cert_relay_dir }}"
    state: absent
  delegate_to: localhost
  become: false
  run_once: true
  tags: [uninstall]

- name: Confirm the host is bare (and the staged RPM survived)
  shell: |
    echo "rpms=$(rpm -qa | grep -c -E '^oracle-database' || true) user=$(id {{ oracle_user }} >/dev/null 2>&1 && echo present || echo gone)"
    echo "opt_oracle=$(test -e {{ oracle_base }} && echo present || echo gone) u01_oracle=$(test -e {{ oracle_bind_source }} && echo present || echo gone)"
    echo "staged_rpm=$(test -s {{ oracle_stage_dir }}/{{ oracle_rpm_name }} && echo kept || echo MISSING) u01_used=$(df -h {{ u01_mount }} | awk 'NR==2{print $3}')"
  register: un_check
  changed_when: false
  tags: [uninstall]

- name: Display uninstall result
  debug:
    msg: "{{ inventory_hostname }}: {{ un_check.stdout_lines | join(' | ') }}"
  tags: [uninstall]
```

There's no `deinstall` step any more: for an RPM install, `dnf remove` is the
supported uninstall and runs the RPM's own scriptlets while `/opt/oracle` is still
mounted. That's why the unmount comes after the package removal.

### 3. New: `python-fastapi-oracle-dg/ansible/playbooks/teardown.yml`

```yaml
---
# Both hosts. reset-baseline = teardown.yml then uninstall.yml; rewind = teardown.yml then the full-dg sequence.
- name: "LEVEL 1: remove the Data Guard config and both databases (keeps software, listener, OS prep)"
  hosts: oracle_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run teardown tasks
      include_role:
        name: oracle_dg
        tasks_from: teardown.yml
```

Same shape as the MSSQL plan's `teardown.yml` — the connectivity gate makes
it safe to call `/deploy/teardown` against a host where Oracle isn't even
running (e.g. already torn down): it skips instead of erroring. `SELECT 1
FROM dual` works whether the local instance is `OPEN` (vm3) or `MOUNTED`
(vm4, standby) — a mounted standby still accepts a local `sqlplus / as
sysdba` bequeath connection even though it can't serve normal queries.

### 4. New: `python-fastapi-oracle-dg/ansible/playbooks/uninstall.yml`

```yaml
---
# Both hosts. reset-baseline = teardown.yml then uninstall.yml; rewind = teardown.yml then the full-dg sequence.
- name: "LEVEL 2: deep wipe -- remove Oracle software, units, bind mount, swapfile, oracle user (keeps /u01 + staged RPM)"
  hosts: oracle_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run uninstall tasks
      include_role:
        name: oracle_dg
        tasks_from: uninstall.yml
```

No connectivity gate, matching the MSSQL plan's `uninstall.yml` — it's
meant to work even on a host in a half-broken state where a connectivity
check itself might fail.

### 5. Edit: `python-fastapi-oracle-dg/app/deployer.py`

Add these methods to `AnsibleOracleDeployer` (near `deploy_full_dg`), reusing
the existing `SequenceStepError` pattern from `_run_full_dg_sequence`:

```python
    # Ordered steps of the full build. Each playbook skips what's already done
    # (RPM installed, prep applied, spfile present, standby already a standby,
    # broker config present, flashback on, ...), so rerunning it -- or running it
    # after a teardown -- only (re)creates what's missing.
    FULL_DG_STEPS = (
        ("site", "site.yml"),          # prep + RPM + listener + primary DB + DB auto-start unit
        ("standby", "standby.yml"),    # RMAN active duplicate to vm4
        ("dataguard", "dataguard.yml"),  # broker configuration + validate
        ("dr_prep", "dr_prep.yml"),    # flashback, THREAD 1 SRLs, orcl_rw/orclpdb1_rw services
    )

    def _run_steps(self, steps, results: Dict[str, object]) -> Dict[str, object]:
        """Run playbooks in order, stopping at the first failure (SequenceStepError keeps partial results)."""
        for key, playbook in steps:
            results[key] = self.ansible.run_playbook(playbook, extra_vars=self._build_extra_vars())
            if not results[key]["success"]:
                raise SequenceStepError(f"{key} step failed; see results.{key} for details", results)
        return results

    def _run_full_dg_sequence(self) -> Dict[str, object]:
        return self._run_steps(self.FULL_DG_STEPS, {})

    # --- Reverse path: two levels, mirroring python-fastapi-mssql ---
    # Level 1  teardown       : DG config + both databases gone, software kept.
    #          rewind         : teardown, then the SAME full-dg steps (rebuild).
    # Level 2  reset-baseline : teardown + uninstall -> bare VMs (+ /u01, staged RPM).
    #          Rebuild from there with POST /deploy/full-dg.

    def deploy_teardown(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self._run_steps((("teardown", "teardown.yml"),), {}))

    def deploy_rewind(self, task_id: str) -> None:
        self._run_task(task_id, self._run_rewind_sequence)

    def _run_rewind_sequence(self) -> Dict[str, object]:
        return self._run_steps((("teardown", "teardown.yml"),) + self.FULL_DG_STEPS, {})

    def deploy_reset_baseline(self, task_id: str) -> None:
        self._run_task(task_id, self._run_reset_baseline_sequence)

    def _run_reset_baseline_sequence(self) -> Dict[str, object]:
        return self._run_steps((("teardown", "teardown.yml"), ("uninstall", "uninstall.yml")), {})

    def get_rewind_plan(self) -> Dict[str, object]:
        """Static description of the reverse path (not a live check-mode run:
        these are shell/sqlplus/dgmgrl tasks Ansible --check can't simulate)."""
        return {
            "note": "Describes what each endpoint does; not a live dry-run.",
            "teardown": {
                "level": 1,
                "endpoint": "POST /api/v1/deploy/teardown",
                "playbooks": ["teardown.yml"],
                "removes": [
                    "Broker configuration (REMOVE CONFIGURATION from whichever database is live PRIMARY)",
                    "oracle-dg.service stopped + disabled (SHUTDOWN IMMEDIATE, then ABORT safety net)",
                    "Both databases: OMF datafiles/redo/controlfiles (oradata), FRA, admin/adump",
                    "ORACLE_HOME/dbs: spfile, pfile, password file, broker dr1/dr2*.dat, hc/lk files",
                    "/etc/oratab SID line, /tmp summaries, controller password-file relay",
                ],
                "keeps": ["Oracle software (RPM)", "listener (running)", "OS prep", "/u01 + staged RPM",
                          "oracle user (and its password)", "diagnostic logs (/opt/oracle/diag)", "API service"],
            },
            "rewind": {
                "level": "1 + rebuild",
                "endpoint": "POST /api/v1/deploy/rewind",
                "playbooks": ["teardown.yml"] + [p for _, p in self.FULL_DG_STEPS],
                "note": "Rebuild = the same steps as POST /deploy/full-dg; already-done steps (RPM, prep) are skipped.",
            },
            "reset_baseline": {
                "level": 2,
                "endpoint": "POST /api/v1/deploy/reset-baseline",
                "playbooks": ["teardown.yml", "uninstall.yml"],
                "removes": [
                    "Everything teardown removes, plus:",
                    "oracle-dg.service unit + /usr/local/bin/oracle-dg-ctl",
                    "listener, Oracle EE RPM (dnf remove), oracle-database-preinstall-19c",
                    "/opt/oracle bind mount (+ fstab), /u01/oracle (software leftovers, inventory, diag logs)",
                    "/u01/swapfile (+ fstab), oracle user + 7 groups, /etc/oratab line",
                ],
                "keeps": ["/u01 disk and /u01/stage/<rpm> (needs an Oracle account to re-download)",
                          "vault repos, firewalld 1521, SELinux permissive, THP kernel arg, /etc/hosts (prep re-applies)",
                          "the API service on the controller"],
                "then": "POST /api/v1/deploy/full-dg rebuilds from bare",
            },
        }
```

### 6. Edit: `python-fastapi-oracle-dg/app/routes/deploy.py`

Add four routes (same try/except/logging shape as the existing ones):

```python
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
```

### 7. Edit: `python-fastapi-oracle-dg/tests/test_api.py`

Same fixture shape as the MSSQL service's test file (`TestClient(app)` via a
`client` fixture) — add a GET test (no side effects, safe in CI) and a
mocked-sequencing test. **Do not** add a test that calls
`client.post("/api/v1/deploy/teardown")` (or `/rewind`, `/reset-baseline`)
directly, for the same reason the MSSQL suite never does: Starlette's
`TestClient` runs `BackgroundTasks` synchronously inside the request, which
would genuinely shell out to `ansible-playbook` against the real inventory
during `pytest`.

```python
def _fake_runner(calls, fail_on=None):
    def run(playbook_name, **kwargs):
        calls.append(playbook_name)
        return {"success": playbook_name != fail_on, "playbook": playbook_name, "stdout": "", "stderr": ""}
    return run


def test_full_dg_runs_all_four_steps_in_order(monkeypatch):
    from app.deployer import AnsibleOracleDeployer

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls))
    d._run_full_dg_sequence()
    assert calls == ["site.yml", "standby.yml", "dataguard.yml", "dr_prep.yml"]


def test_rewind_is_teardown_then_the_full_dg_steps(monkeypatch):
    from app.deployer import AnsibleOracleDeployer

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls))
    d._run_rewind_sequence()
    assert calls == ["teardown.yml", "site.yml", "standby.yml", "dataguard.yml", "dr_prep.yml"]


@pytest.mark.parametrize("sequence,expected", [
    ("_run_rewind_sequence", ["teardown.yml"]),
    ("_run_reset_baseline_sequence", ["teardown.yml"]),
])
def test_reverse_sequences_stop_when_teardown_fails(monkeypatch, sequence, expected):
    """A failed teardown must never continue into a rebuild or an uninstall."""
    from app.deployer import AnsibleOracleDeployer, SequenceStepError

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls, fail_on="teardown.yml"))
    with pytest.raises(SequenceStepError):
        getattr(d, sequence)()
    assert calls == expected


def test_reset_baseline_is_teardown_then_uninstall_and_no_rebuild(monkeypatch):
    from app.deployer import AnsibleOracleDeployer

    d = AnsibleOracleDeployer(); calls = []
    monkeypatch.setattr(d.ansible, "run_playbook", _fake_runner(calls))
    d._run_reset_baseline_sequence()
    assert calls == ["teardown.yml", "uninstall.yml"]


def test_rewind_plan_endpoint(client):
    plan = client.get("/api/v1/deploy/rewind-plan").json()
    assert plan["teardown"]["level"] == 1 and plan["reset_baseline"]["level"] == 2
    assert plan["rewind"]["playbooks"][0] == "teardown.yml"
    assert any("staged" in k or "rpm" in k.lower() for k in plan["reset_baseline"]["keeps"])


@pytest.mark.parametrize("path", ["/api/v1/deploy/teardown", "/api/v1/deploy/rewind", "/api/v1/deploy/reset-baseline"])
def test_reverse_endpoints_respect_the_409_guard(client, monkeypatch, path):
    from app.routes import deploy as deploy_routes

    monkeypatch.setattr(deploy_routes.deployer, "_history", [])
    deploy_routes.deployer.start_task("site")   # stays queued
    assert client.post(path).status_code == 409


def test_uninstall_never_deletes_the_staged_rpm():
    from pathlib import Path

    text = Path("ansible/roles/oracle_dg/tasks/uninstall.yml").read_text()
    deleted = text.split("Delete Oracle directories and the swapfile")[1].split("- name:")[0]
    assert "oracle_stage_dir" not in deleted and "u01_mount" not in deleted
```

### 8. Docs updated

- [`oracle-fastapi-build-from-scratch.md`](oracle-fastapi-build-from-scratch.md):
  Part 9 points here; build journal, lessons and tracker include the reverse path.
- `GET /deploy/rewind-plan` is the in-API description (what each level removes and keeps).

## Run it (from anywhere that can reach VM3:8001, or Swagger)

```bash
B=http://192.168.70.131:8001/api/v1
curl $B/deploy/rewind-plan | jq                 # what each level removes / keeps

# Level 1: tear down DG + both databases, keep the software
curl -X POST $B/deploy/teardown
# ...or tear down and rebuild in one call (skips software/OS steps already done)
curl -X POST $B/deploy/rewind                   # ~25 min

# Level 2: back to bare VMs (keeps /u01 + /u01/stage/<rpm>), then rebuild from scratch
curl -X POST $B/deploy/reset-baseline           # a few minutes
curl -X POST $B/deploy/full-dg                  # prep + RPM install + DB + standby + DG + DR prep

curl $B/deploy/status                           # poll; or GET /logs/latest?source=ansible
```

Watch on VM3: `tail -F ~/devops/my-devops-project/python-fastapi-oracle-dg/logs/ansible.log`.
Each sequence stops at the first failed step: a failed teardown never
continues into a rebuild or an uninstall. All three endpoints get the
409 guard.

After **level 2**, the oracle OS password is back to `ORACLE_PWD` (the user
was recreated). Set your own again with `sudo passwd oracle`. After
**level 1** it's untouched.

## Verification checklist (live, 2026-12-05)

- [x] `--syntax-check` passes on `teardown.yml`, `uninstall.yml`, `site.yml`, `prep.yml`.
- [x] 33 pytest cases pass, no real `ansible-playbook` spawned by them:
  order of `full-dg`/`rewind`/`reset-baseline`, stop-on-teardown-failure,
  409 guard on all three, `rewind-plan`, uninstall never deletes the staged RPM.
- [x] `GET /rewind-plan` returns the teardown / rewind / reset_baseline sections, no side effects.
- [x] **`POST /rewind`** (2026-12-05 04:23): teardown 48 s (broker removed from
  the live primary, 11–12 files/dirs per host, software kept). The rebuild's
  `site` skipped prep/RPM/listener (31 s), dbca rebuilt the primary, then
  **failed on vm4** (`oracle-dg-ctl status` exit 1 with no instance), and
  the sequence stopped. Fixed (`858dd4a`).
- [x] **`POST /full-dg` to continue** (reuse): site 40 s (dbca skipped,
  primary present), standby 113 s, dataguard 62 s, dr_prep 31 s → **success in
  260 s**.
- [x] Teardown re-run on an empty pair → `changed=0` (idempotent).
- [x] **`POST /reset-baseline` #1**: teardown OK, uninstall failed at `dnf
  remove`: the EE RPM's `%preun` ran `chmod -R 777 /tmp` (restored to 1777 by
  hand) and aborted on `deinstall -checkonly`. Fixed with `rpm -e --noscripts`
  + a `/tmp` safety task (`0dd214e`).
- [x] **`POST /reset-baseline` #2**: success in 60 s. Verified on both VMs:
  no `oracle-database*` RPMs, `id oracle` → no such user, no oracle groups,
  no `/opt/oracle` (mount or dir), fstab clean, no extra swap, no `oracle-dg`
  units, `/tmp` 1777, **`/u01/stage/oracle-database-ee-19c-1.0-1.x86_64.rpm`
  kept**, API service up.
- [x] **`POST /full-dg` from bare VMs**: success in 98 min. site 94 min, of
  which **dbca's seed restore took 1 h 14 min** (`restore complete, elapsed
  time: 01:14:15`; it was about 1 min on earlier builds: VM disk I/O on the
  host at the time, no errors). Then standby 120 s, dataguard 63 s, dr_prep
  32 s, with no manual SSH steps.
- [x] Independent check after the rebuild: broker `SUCCESS` (`orcl_p` primary,
  `orcl_s` physical standby), Ready for Switchover: Yes, **no Insufficient
  SRLs** (THREAD 1 built in), Flashback YES both sides, 4 THREAD 1 SRLs both,
  `oracle-dg.service` enabled on both, transport/apply lag 0, SQL Developer
  DG1–DG4 all OK (DG1/DG2 → `orcl_p` on VM3).
