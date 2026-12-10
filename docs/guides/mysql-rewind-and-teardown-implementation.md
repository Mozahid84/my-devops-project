# MySQL Replication Lab Rewind & Teardown — Implementation

> **Status: built and live-tested on 2026-12-10** on `devops_VM5` /
> `devops_VM6` through `python-fastapi-mysql` (`mysql-api.service`, :8002 on
> VM5). Commit `716269f`, plus a cleanup fix. The code listings are copied
> from the repo.
>
> This is the MySQL version of the two-level reverse path in the other labs:
> [`oracle-rewind-and-teardown-implementation.md`](oracle-rewind-and-teardown-implementation.md)
> and `python-fastapi-mssql`. The generic template is
> [`mysql-rewind-and-teardown-design.md`](mysql-rewind-and-teardown-design.md).

## The three endpoints

| Endpoint | Level | Playbooks | End state | Rebuild |
|---|---|---|---|---|
| `GET /deploy/rewind-plan` | — | none | Static description of what each level removes and keeps | — |
| `POST /deploy/teardown` | 1 | `teardown.yml` | Both servers **freshly installed and secured**: no replication, no `labdb`, no `repl`/`dba` users, empty GTID history, new `server_uuid`, writable | `/full-repl` |
| `POST /deploy/rewind` | 1 + rebuild | `teardown.yml` → `site` → `backup` → `replication` → `validate` | A healthy pair, vm5 → vm6, from a clean history | (included) |
| `POST /deploy/reset-baseline` | 2 | `uninstall.yml` | **Bare VMs**: no MySQL/Percona packages, repos, data, logs, config, credentials, `mysql` user or port 3306 | `/full-repl` |

All three return `409` while another task is running.

**Level 1 keeps:**
- packages and repos
- `/etc/my.cnf.d/lab-replication.cnf`
- firewalld 3306 and the error logs
- the SSH key mesh
- `/root/.my.cnf` (the root password is set back to the same value)
- the API

**Level 2 keeps:**
- the CentOS vault repo edits
- `rsync` and `policycoreutils-python-utils`
- the SSH key mesh
- the API service on VM5 (venv, unit, :8002). It stayed healthy throughout.

## Design: what changed from the plan, and why

| Plan | Built / why |
|---|---|
| Teardown wipes **vm6 only** ("almost all replication state lives on the replica") | **Both** datadirs are re-initialised. After switchovers, failovers and reseeds, either host can be the source, and both carry extra server UUIDs in `gtid_executed`, persisted `read_only` (`mysqld-auto.cnf`), `labdb` and the lab users. Wiping both is the only way back to a known state, and it is direction-agnostic. |
| `mysqld --initialize-insecure`, then `UNINSTALL COMPONENT validate_password` | **The RPM's own first-start path**: an empty datadir plus `systemctl start mysqld` makes `mysqld_pre_systemd` run `--initialize` and log a temporary password. The result matches a fresh install, including the `validate_password` component (verified). The task picks the *new* temporary-password line by counting lines before the start. |
| Root password on the command line (`-p'…'`) | Temporary password via the `TMP_PW` environment variable with `--no-defaults` and `no_log`. The real password only appears inside the `no_log` task. `/root/.my.cnf` is untouched and works again afterwards. |
| — | `RESET BINARY LOGS AND GTIDS` after the bootstrap. `ALTER USER` is binlogged, so without it each server would start with `own_uuid:1`. The assert checks for `gtid_executed=[]`. |
| `local_backup_dir` on the controller | There is none: the seed is streamed. `/backup/xtrabackup` is emptied, not deleted, so `configure.yml` stays `changed=0`. |
| Uninstall removes `mysql80-community-release` | The real packages: every `mysql-community-*` 8.4.10, `percona-xtrabackup-84`, `mysql84-community-release`, `percona-release`. dnf showed nothing else depending on them. |
| — | Uninstall also removes the repo files those packages don't own: `percona-release enable-only` output, and the **`*.repo.bak` copies `percona-release` leaves on removal** (found live). It resets the AppStream `mysql` module, removes the `mysql` user and group (the RPM leaves them), closes 3306, and removes `/root/.my.cnf` and both logs. Then it **verifies** that nothing is left. |
| Reset-baseline = teardown + uninstall | Uninstall only, since it is a superset (the datadir goes too). It doesn't need a working mysqld, so it also works on a broken server. |

**The bug this found in the earlier work.** A fresh or torn-down pair is two
**writable non-replicas**, and `topology.yml` (added for switchover) called
that **split-brain**. So `/teardown` → `/full-repl`, and every first build
from bare since topology was added, would have been refused. The rule is
now that a writable non-replica only counts as a source if it holds the
`repl` account:
- `replication_user.yml` creates the account on the source only.
- It reaches a replica only through the seed, and a replica is read-only.

So a fresh pair falls back to the defaults (vm5 → vm6). A real stale old
primary still has the account, so split-brain is still detected there.

## Code

### `ansible/roles/mysql_repl/tasks/teardown.yml`

```yaml
---
# LEVEL 1 teardown: both servers back to "MySQL freshly installed and
# secured" -- no replication, no lab data, no lab users, empty GTID history.
# Rebuild: POST /deploy/full-repl (or /rewind = this + full-repl).
#
# Symmetric on purpose (the plan wiped only vm6): after switchovers, failovers
# and reseeds either host may be the source, have extra server UUIDs in its
# GTID history, persisted read_only flags (mysqld-auto.cnf) and the lab users.
# Re-initialising BOTH datadirs is the only way back to a known state.
#
# Re-initialisation uses the RPM's own first-start path (mysqld_pre_systemd
# runs mysqld --initialize when the datadir is empty and logs a temporary
# root password to log-error), so the result matches a fresh install --
# including the validate_password component. The root password is then set
# back to mysql_root_password, so /root/.my.cnf keeps working.
#
# KEEPS: packages + repos, /etc/my.cnf.d/lab-replication.cnf, firewalld 3306,
# log files, the SSH key mesh, /root/.my.cnf, the API service.

- name: Stop replication if this server is a replica (ignore if mysqld is down)
  shell: mysql -e "STOP REPLICA;" 2>/dev/null || true
  changed_when: false
  tags: [teardown]

- name: Stop mysqld
  systemd:
    name: mysqld
    state: stopped
  tags: [teardown]

- name: Wipe the datadir (data, users, GTID history, binlogs, persisted settings)
  shell: find {{ data_dir }} -mindepth 1 -delete
  changed_when: true
  tags: [teardown]

- name: Empty the XtraBackup workspace and its log
  shell: |
    find {{ backup_dir }} -mindepth 1 -delete 2>/dev/null || true
    rm -f /tmp/xtrabackup_backup.log
  changed_when: true
  tags: [teardown]

- name: Remember how many temporary-password lines the error log already has
  shell: grep -c 'temporary password' {{ log_dir }}/mysqld.log 2>/dev/null || true
  register: td_pw_lines_before
  changed_when: false
  tags: [teardown]

- name: Start mysqld (the RPM's pre-start script initialises the empty datadir)
  systemd:
    name: mysqld
    state: started
  tags: [teardown]

- name: Wait for MySQL to listen
  wait_for:
    port: "{{ mysql_port }}"
    timeout: 180
  tags: [teardown]

- name: Read the NEW temporary root password
  shell: |
    n=$(grep -c 'temporary password' {{ log_dir }}/mysqld.log || true)
    [ "${n:-0}" -gt "{{ td_pw_lines_before.stdout | default('0', true) | int }}" ] || { echo "no new temporary password in {{ log_dir }}/mysqld.log" >&2; exit 1; }
    grep 'temporary password' {{ log_dir }}/mysqld.log | tail -1 | sed 's/.*root@localhost: //'
  register: td_temp_pw
  changed_when: false
  no_log: true
  tags: [teardown]

- name: Set the root password back to mysql_root_password (keeps /root/.my.cnf valid)
  shell: |
    mysql --no-defaults --connect-expired-password -u root -p"$TMP_PW" \
      -e "ALTER USER 'root'@'localhost' IDENTIFIED BY '{{ mysql_root_password }}';"
  environment:
    TMP_PW: "{{ td_temp_pw.stdout }}"
  no_log: true
  changed_when: true
  tags: [teardown]

# ALTER USER is binlogged with this server's UUID; clear it so both servers
# start with an EMPTY gtid_executed, exactly like a pre-replication install.
- name: Clear the GTID history created by the bootstrap
  shell: mysql -e "RESET BINARY LOGS AND GTIDS;"
  changed_when: true
  tags: [teardown]

- name: Show the torn-down state
  shell: |
    mysql -N -e "SELECT CONCAT('version=', VERSION(), ' server_uuid=', @@server_uuid, ' read_only=', @@read_only, '/', @@super_read_only, ' gtid_executed=[', @@gtid_executed, ']')"
    mysql -N -e "SELECT CONCAT('schemas=', GROUP_CONCAT(schema_name)) FROM information_schema.schemata"
    mysql -N -e "SELECT CONCAT('users=', GROUP_CONCAT(CONCAT(user, '@', host))) FROM mysql.user"
    echo "replica_config_rows=$(mysql -e 'SHOW REPLICA STATUS\G' | grep -c Source_Host)"
  register: td_state
  changed_when: false
  tags: [teardown]

- name: Display
  debug:
    msg: "{{ inventory_hostname }}: {{ td_state.stdout_lines }}"
  tags: [teardown]

- name: Assert a clean, independent server
  assert:
    that:
      - "'gtid_executed=[]' in td_state.stdout"
      - "'labdb' not in td_state.stdout"
      - "'replica_config_rows=0' in td_state.stdout"
      - "'read_only=0/0' in td_state.stdout"
  tags: [teardown]
```

### `ansible/roles/mysql_repl/tasks/uninstall.yml`

```yaml
---
# LEVEL 2 (reset-baseline): MySQL and XtraBackup completely removed, the VM
# back to its pre-install state. A superset of teardown.yml (the datadir goes
# with everything else), so teardown is not run first.
# Rebuild: POST /deploy/full-repl.
#
# KEEPS (generic VM prep, re-applied idempotently by install.yml anyway):
# CentOS vault repo edits, rsync + policycoreutils-python-utils, the devops
# SSH key mesh, and on VM5 the API service (venv, mysql-api.service, :8002).

- name: Stop and disable mysqld (ignore if not installed)
  shell: |
    systemctl stop mysqld 2>/dev/null || true
    systemctl disable mysqld 2>/dev/null || true
  changed_when: false
  tags: [uninstall]

- name: Remove MySQL Community, Percona XtraBackup and both repo packages
  shell: |
    pkgs=$(rpm -qa 'mysql-community-*' '{{ percona_xtrabackup_package }}' 'mysql84-community-release' 'percona-release' | tr '\n' ' ')
    if [ -n "$pkgs" ]; then dnf -y -q remove $pkgs >/dev/null && echo "REMOVED $pkgs"; fi
  register: un_pkgs
  changed_when: "'REMOVED' in un_pkgs.stdout"
  tags: [uninstall]

- name: Remove repo files the repo packages do not own (percona-release enable-only + the .bak copies it leaves on removal, config-manager edits)
  shell: |
    ls /etc/yum.repos.d/percona-*.repo* /etc/yum.repos.d/mysql-community*.repo* 2>/dev/null | xargs -r rm -fv
  register: un_repos
  changed_when: un_repos.stdout != ''
  tags: [uninstall]

- name: Reset the AppStream mysql module (install.yml disables it again)
  shell: |
    if dnf -q module list --disabled mysql 2>/dev/null | grep -q '^mysql'; then dnf -y -q module reset mysql && echo RESET; fi
  register: un_module
  changed_when: "'RESET' in un_module.stdout"
  tags: [uninstall]

- name: Remove data, logs, backups, config and credentials
  file:
    path: "{{ item }}"
    state: absent
  loop:
    - "{{ data_dir }}"
    - "{{ log_dir }}"
    - "{{ backup_dir }}"
    - /etc/my.cnf.d
    - /etc/my.cnf
    - /etc/my.cnf.rpmsave
    - /root/.my.cnf
    - /var/log/mysqld.log
    - /var/log/mysqld.log.rpmsave
    - /var/lib/mysql-files
    - /var/lib/mysql-keyring
    - /run/mysqld
    - /tmp/xtrabackup_backup.log
  tags: [uninstall]

- name: Remove the mysql OS user and group (the RPM leaves them)
  shell: |
    c=0
    if id mysql >/dev/null 2>&1; then userdel mysql && c=1; fi
    if getent group mysql >/dev/null; then groupdel mysql && c=1; fi
    [ "$c" = 1 ] && echo CHANGED || true
  register: un_user
  changed_when: "'CHANGED' in un_user.stdout"
  tags: [uninstall]

- name: Close the MySQL port in firewalld
  ansible.posix.firewalld:
    port: "{{ mysql_port }}/tcp"
    permanent: yes
    immediate: yes
    state: disabled
  failed_when: false
  tags: [uninstall]

- name: Forget the removed unit
  shell: systemctl daemon-reload && systemctl reset-failed mysqld 2>/dev/null; true
  changed_when: false
  tags: [uninstall]

- name: Verify nothing is left
  shell: |
    echo "packages=[$(rpm -qa | grep -iE '^(mysql|percona)' | tr '\n' ' ')]"
    echo "unit=$(systemctl list-unit-files mysqld.service --no-legend 2>/dev/null | awk '{print $1}')"
    for p in {{ data_dir }} {{ log_dir }} {{ backup_dir }} /etc/my.cnf /root/.my.cnf; do [ -e "$p" ] && echo "LEFT $p"; done
    id mysql >/dev/null 2>&1 && echo "LEFT user mysql"
    echo "port3306=$(firewall-cmd --list-ports 2>/dev/null | grep -c '{{ mysql_port }}/tcp')"
    true
  register: un_verify
  changed_when: false
  failed_when: "'LEFT' in un_verify.stdout or 'packages=[]' not in un_verify.stdout"
  tags: [uninstall]

- name: Display
  debug:
    msg: "{{ inventory_hostname }}: {{ un_verify.stdout_lines }}"
  tags: [uninstall]
```

### `ansible/playbooks/teardown.yml` (`uninstall.yml` has the same shape)

```yaml
---
- name: "LEVEL 1 teardown: both servers re-initialised (no replication, data, lab users or GTID history); MySQL stays installed"
  hosts: mysql_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run teardown tasks
      include_role:
        name: mysql_repl
        tasks_from: teardown.yml
```

### `topology.yml` (changed probe and selection)

```yaml
    repl=$(mysql -N -e "SELECT COUNT(*) FROM mysql.user WHERE user='{{ mysql_repl_user }}'")
    echo "STATE=up RO=${ro} SOURCE=${src:-none} REPL=${repl}"
...
         | selectattr('topo_probe.stdout', 'search', 'STATE=up RO=0 SOURCE=none REPL=[1-9]')
```

### API (`app/deployer.py`)

```python
    def deploy_teardown(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("teardown.yml", extra_vars=self._build_extra_vars()))

    def deploy_rewind(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self._run_steps((("teardown", "teardown.yml"),) + self.FULL_REPL_STEPS, {}))

    def deploy_reset_baseline(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("uninstall.yml", extra_vars=self._build_extra_vars()))
```

`get_rewind_plan()` returns the removes/keeps lists shown by
`GET /rewind-plan`. The routes are in `app/routes/deploy.py`. The tests
(34 in total) cover:
- the plan content
- each endpoint's playbook order
- `rewind` stopping when teardown fails
- the topology repl-account rule
- no passwords on command lines

## Run it

```bash
API=http://192.168.70.133:8002/api/v1/deploy
curl -s $API/rewind-plan | jq
curl -X POST $API/teardown          # level 1, ~40 s
curl -X POST $API/full-repl         # rebuild, ~100 s
curl -X POST $API/rewind            # level 1 + rebuild in one call, ~2 min
curl -X POST $API/reset-baseline    # level 2, ~40 s
curl -X POST $API/full-repl         # rebuild from bare VMs, ~2.5 min
curl -s $API/history | jq '.executions[0] | {operation,status,error}'
```

In Swagger (http://192.168.70.133:8002/api/docs), use the same endpoints,
each with no parameters.

## Live results (2026-12-10)

| Step | Result |
|---|---|
| `GET /rewind-plan` | ✅ teardown / rewind (teardown + 4 full-repl playbooks) / reset_baseline |
| `teardown` | ✅ 40 s, both: 8.4.10, new UUIDs, `read_only=0/0`, `gtid_executed=[]`, schemas only `mysql,information_schema,performance_schema,sys`, users only `root` (+ system), `validate_password` installed |
| `teardown` again | ✅ repeatable |
| `full-repl` | ✅ 100 s, `topology: source=vm5` (fresh pair, defaults), one UUID in `gtid_executed` on both, 1 marker row, TLS, lag 0 |
| `rewind` | ✅ 120 s (teardown 38 s, site 40 s, seed 25 s, replication 6 s, validate 4 s) |
| `reset-baseline` | ✅ 40 s: no packages, no unit, port 3306 closed, no `mysql` user, API healthy. ⚠️ `percona-*.repo.bak` left behind, so the glob was widened |
| `reset-baseline` again | ✅ repeatable, `changed=1` (the `.bak` files), repo dir clean |
| **`full-repl` from bare** | ✅ **140 s** (site 97 s with the full package install, seed 19 s). The first bare build since topology detection was added |
| `full-repl` rerun | ✅ `changed=0` (except validate's marker row), mysqld enabled, datadir `mysqld_db_t` |
| Workbench user `dba` from Windows | ✅ both over TLS 1.3 (VM5 `read_only=0`, VM6 `1`) |

## Verification by hand

```bash
# after teardown (each host)
sudo mysql -N -e "SELECT @@server_uuid, @@read_only, @@gtid_executed; SHOW DATABASES; SELECT user,host FROM mysql.user"
# after reset-baseline (each host)
rpm -qa | grep -iE '^(mysql|percona)'; systemctl status mysqld; id mysql; ls /var/lib/mysql /etc/my.cnf; sudo firewall-cmd --list-ports
```

## Notes

- **Workbench during level 1/2:** `dba` doesn't exist until the rebuild
  recreates it, so the saved connections fail until then. After the rebuild
  they work unchanged (same host, user and password).
- **Teardown is always destructive** (`changed` on every run). That's
  deliberate: it is a reset, not a convergence.
- **After a rebuild, vm5 is the source again**, whatever the roles were
  before.
