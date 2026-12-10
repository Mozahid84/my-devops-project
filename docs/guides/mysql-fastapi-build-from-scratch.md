# Building the MySQL 8.4 XtraBackup Replication FastAPI + Ansible Service From Scratch

> `python-fastapi-mysql/`: FastAPI driving its own embedded Ansible tree,
> the same shape as
> [`mssql-fastapi-build-from-scratch.md`](mssql-fastapi-build-from-scratch.md)
> and [`oracle-fastapi-build-from-scratch.md`](oracle-fastapi-build-from-scratch.md).
> It installs MySQL Community Server **8.4.10** and Percona XtraBackup
> **8.4.0-8** on two VMs, seeds the replica with a hot XtraBackup **streamed**
> from the source, and runs GTID auto-position replication over TLS. It
> follows [`mysql-8-4-10-xtrabackup-replication-design.md`](mysql-8-4-10-xtrabackup-replication-design.md).
>
> **Status (2026-12-06): built and live-tested.** `POST /deploy/full-repl`
> ran end to end on `devops_VM5`/`devops_VM6` in 3 minutes. Checked
> independently afterwards:
> - both servers on 8.4.10 with identical `gtid_executed`
> - replica threads running over TLS with GTID auto-position, lag 0
> - replica `super_read_only`
> - SELinux enforcing with the correct labels
>
> A rerun is idempotent: the seed is skipped and `changed=0`. Every listing
> in Parts 3–5 is the real code. The guide's first draft was written before
> any run, and the live run corrected it in several places (see
> [Changes from the original plan](#changes-from-the-original-plan)). Switchover / failover / rejoin / repl-status (journal #10–16,
> [failover guide](mysql-replication-failover-implementation.md)) and
> sync-rebuild (#17–20,
> [sync-rebuild guide](mysql-replication-sync-rebuild-implementation.md)) were
> built and drilled the same day. The reverse path (teardown / rewind /
> reset-baseline, #21–25,
> [rewind guide](mysql-rewind-and-teardown-implementation.md)) followed on
> 2026-12-10, ending with a full rebuild from bare VMs.
> Teardown/rewind is next.

## What you're building

```
curl -> FastAPI (uvicorn on VM5, :8002) -> AnsibleRunner -> ansible-playbook -> vm5 (local) + vm6 (SSH)
```

One FastAPI process on **`devops_VM5` itself**, the source. The code is
pushed from the workstation to GitLab (mirrored to GitHub), cloned onto VM5,
and run there as `mysql-api.service`. That's the Oracle pattern (controller
on VM3): the MySQL lab needs only its own two VMs to be powered on. The
original plan reused VM1. In the inventory `vm5` is
`ansible_connection=local` and only `vm6` is reached over SSH. Port `8002`
(MSSQL 8000, Oracle 8001).

## Prerequisites & lab topology

| VM | Role | Hostname | IP | Sizing |
|---|---|---|---|---|
| MySQL VM 5 | Ansible/FastAPI controller **and** replication source (primary) | `devops_VM5` | `192.168.70.133` | 2 vCPU, 3 GB RAM, 20 GB disk |
| MySQL VM 6 | Replica | `devops_VM6` | `192.168.70.134` | 2 vCPU, 3 GB RAM, 20 GB disk |

- **The VMs are full clones of an early, pre-Oracle VM3**: independent disks,
  `parentCID=ffffffff`. A clone keeps the source's identity, so before
  anything else (2026-12-06), on both VMs:
  - regenerate the **`machine-id`**: `rm /etc/machine-id
    /var/lib/dbus/machine-id; systemd-machine-id-setup`
  - regenerate the **SSH host keys**: `rm /etc/ssh/ssh_host_*; ssh-keygen -A`
  - reboot

  All three VMs (VM3, VM5, VM6) had shared the same values.
- **OS:** CentOS 8.5 (EOL). The repos need `vault.centos.org`; `install.yml`
  does that.
- **SELinux is enforcing** on VM5/VM6 and stays that way. The role labels
  what it creates (log dir, restored datadir, the API's venv).
- **Packages, as verified against the live repos on 2026-12-06:**
  - **MySQL:** `https://repo.mysql.com/mysql84-community-release-el8-3.noarch.rpm`.
    This repo package **enables MySQL 9.7 LTS by default**, so `install.yml`
    enables exactly `mysql-8.4-lts-community` + `mysql-tools-8.4-lts-community`.
    EL8's AppStream `mysql` module must be disabled too, or dnf hides the
    community packages.
  - **XtraBackup:** Percona `percona-release enable-only pxb-84-lts release` →
    `percona-xtrabackup-84` (8.4.0-8). It works with server 8.4.10.
  - The repo also had 8.4.9 and 8.4.11; the build pins `mysql_version: 8.4.10`.
- **Credentials:** root is localhost-only and lives only in a root-only
  `/root/.my.cnf`. A remote lab admin `dba@'192.168.70.%'` exists for GUI
  tools. Passwords come from `.env` (`MYSQL_ROOT_PASSWORD`,
  `MYSQL_REPL_PASSWORD`); they're never written in docs (the GitHub mirror is
  public).

## Part 1 — SSH access (on VM5)

```bash
[ -f ~/.ssh/id_rsa ] || ssh-keygen -q -t rsa -b 4096 -N '' -f ~/.ssh/id_rsa
ssh-copy-id devops@192.168.70.134                    # vm6 (the seed stream runs ssh vm5 -> vm6)
cat ~/.ssh/id_rsa.pub >> ~/.ssh/authorized_keys      # vm5 itself
ssh -o BatchMode=yes devops@192.168.70.134 'hostname && sudo -n true && echo SUDO_OK'
```

## Part 2 — Project skeleton

The project is in the repo. On VM5:

```bash
sudo dnf -y install git python39 python39-pip
git clone https://github.com/Mozahid84/my-devops-project.git ~/devops/my-devops-project
cd ~/devops/my-devops-project/python-fastapi-mysql
mkdir -p logs backups
```

```
python-fastapi-mysql/
├── ansible.cfg, .env.example, requirements.txt, pytest.ini
├── ansible/requirements.yml          # ansible.posix (<2.0 for core 2.13)
├── ansible/inventory/hosts.ini       # vm5 local, vm6 ssh; server_id per host
├── ansible/playbooks/{site,backup,replication,validate,api_service}.yml
├── ansible/roles/mysql_repl/{defaults,handlers,tasks,templates}
├── app/                              # FastAPI (config, deployer, ansible_runner, routes/)
└── tests/test_api.py
```

---

## Part 3 — The Ansible role: `ansible/roles/mysql_repl/`

### `defaults/main.yml`

```yaml
---
# Default variables for the embedded MySQL replication role.
# Verified against the live repos on 2026-12-06 (the guide's 8.0-release +
# subrepo-switch and "pxb-innovation-lts" guesses were wrong):
#   repo.mysql.com: mysql84-community-release-el8-3 (enables 9.7 LTS by default!)
#   repo.percona.com: percona-xtrabackup-84 (8.4.0-x) lives in the pxb-84-lts channel

mysql_version: "8.4.10"
mysql_repo_rpm_url: "https://repo.mysql.com/mysql84-community-release-el8-3.noarch.rpm"
# ...but that package enables MySQL 9.7 LTS by default (found live): install.yml
# enables exactly these repos and disables every other server/tools channel.
mysql_yum_repos:
  - mysql-8.4-lts-community
  - mysql-tools-8.4-lts-community
percona_repo_rpm_url: "https://repo.percona.com/yum/percona-release-latest.noarch.rpm"
percona_channel: "pxb-84-lts"
percona_xtrabackup_package: "percona-xtrabackup-84"

mysql_root_password: "<MYSQL_ROOT_PASSWORD>"   # override via .env MYSQL_ROOT_PASSWORD (the API passes it)
mysql_repl_user: "repl"
mysql_repl_password: "<MYSQL_REPL_PASSWORD>"   # override via .env MYSQL_REPL_PASSWORD
mysql_admin_user: "dba"                          # remote admin for MySQL Workbench etc. (root is localhost-only)
mysql_admin_host: "192.168.70.%"                 # lab subnet only
mysql_admin_password: "{{ mysql_root_password }}"

mysql_port: 3306
data_dir: "/var/lib/mysql"
log_dir: "/var/log/mysql"
backup_dir: "/backup/xtrabackup"

innodb_buffer_pool_size: "512M"   # 3 GB VMs
server_id: 1                       # always overridden per host by the inventory

# Which host is the replication source and which is the replica. Defaults
# describe the original build (vm5 -> vm6); DR operations (switchover,
# failover, sync-rebuild) override them instead of hardcoding host names --
# the lesson from the Oracle standby build.
repl_source_host: "vm5"
repl_replica_host: "vm6"

# Test schema written on the source and checked on the replica by validate.yml
lab_schema: "labdb"
```

`server_id` is deliberately given a throwaway default — every real run
supplies it per-host from inventory (Part 4). It's the same "fixed identity
that outlives a role change" concept as the Oracle guide's `db_unique_name`:
vm5 is always `server_id=1` and vm6 is always `server_id=2`, regardless of
which one is currently accepting writes — MySQL replication topology
doesn't actually change which server_id belongs to which host the way a
promotion might (this build doesn't even implement a promotion/failover
path yet — see the Open Questions at the end).

### `templates/my.cnf.j2`

```ini
# {{ ansible_managed | default('Managed by Ansible') }} -- mysql_repl role
[mysqld]
server-id = {{ server_id }}
port = {{ mysql_port }}
datadir = {{ data_dir }}
socket = /var/lib/mysql/mysql.sock
log-error = {{ log_dir }}/mysqld.log
pid-file = /var/run/mysqld/mysqld.pid
report_host = {{ ansible_host }}

# Binary logging + GTID -- required for XtraBackup seeding + auto-position replication
log_bin = mysql-bin
relay_log = relay-bin
binlog_format = ROW
gtid_mode = ON
enforce_gtid_consistency = ON
log_replica_updates = ON
binlog_expire_logs_seconds = 604800

innodb_buffer_pool_size = {{ innodb_buffer_pool_size }}

bind-address = 0.0.0.0
# read_only / super_read_only are set at runtime (SET PERSIST) by replication.yml,
# so a promotion only has to flip them -- not edit this file.
```

`log_replica_updates` is 8.4's current name for what used to be
`log_slave_updates` — MySQL renamed the master/slave terminology across the
whole product surface starting in 8.0.23 (`CHANGE MASTER TO` →
`CHANGE REPLICATION SOURCE TO`, `START SLAVE` → `START REPLICA`,
`SHOW SLAVE STATUS` → `SHOW REPLICA STATUS`, and so on) — by 8.4 the new
names are the primary ones, not just aliases, so this guide uses them
throughout rather than the terms most existing tutorials online still use.
Rendered onto **both** hosts identically — replication direction is
runtime state (which side is running `START REPLICA`), not something baked
into the config file.

### `tasks/install.yml`

```yaml
---
# OS prep + MySQL Community Server 8.4 + Percona XtraBackup 8.4, then set the
# root password once and store it in a root-only option file
# (/root/.my.cnf) so no later task puts it on a command line.
# Runs on both hosts; every step is idempotent.

- name: Repoint EOL CentOS 8 repos at vault.centos.org
  shell: |
    changed=0
    for f in /etc/yum.repos.d/CentOS-Linux-*.repo; do
      if grep -q '^mirrorlist=' "$f"; then
        sed -i -e 's|^mirrorlist=|#mirrorlist=|' \
               -e 's|^#\?baseurl=http://mirror.centos.org|baseurl=https://vault.centos.org|' "$f"
        changed=1
      fi
    done
    [ "$changed" = 1 ] && dnf -q clean all && echo CHANGED || true
  register: centos_vault
  changed_when: "'CHANGED' in centos_vault.stdout"
  when: ansible_distribution == 'CentOS' and ansible_distribution_major_version == '8'
  tags: [install, repo]

# EL8's AppStream ships its own "mysql" module; while it's enabled, dnf's
# modular filtering hides MySQL's mysql-community-* packages ("No match for
# argument").
- name: Disable the AppStream mysql module
  shell: |
    if dnf -q module list --enabled mysql 2>/dev/null | grep -q '^mysql'; then dnf -y -q module reset mysql; fi
    if ! dnf -q module list --disabled mysql 2>/dev/null | grep -q '^mysql'; then dnf -y -q module disable mysql && echo CHANGED; fi
    true
  register: mysql_module
  changed_when: "'CHANGED' in mysql_module.stdout"
  tags: [install, repo]

- name: Install the MySQL 8.4 LTS repository package
  dnf:
    name: "{{ mysql_repo_rpm_url }}"
    state: present
    disable_gpg_check: yes
  tags: [install, repo]

# The current repo package (mysql84-community-release-el8-3) enables MySQL
# **9.7 LTS** by default and ships the 8.4 LTS repo with enabled=0, so
# "mysql-community-server-8.4.10" was "No package ... available" on the first
# live run (2026-12-06). Enable exactly the 8.4 server + tools repos and
# disable every other MySQL server/tools channel, whatever the repo package's
# default happens to be.
- name: Enable only the MySQL 8.4 LTS server/tools repos
  shell: |
    changed=0
    for r in $(grep -ho '^\[mysql[^]]*\]' /etc/yum.repos.d/mysql-community*.repo | tr -d '[]' \
               | grep -v -E 'debuginfo|source|connectors'); do
      want=0
      for w in {{ mysql_yum_repos | join(' ') }}; do [ "$r" = "$w" ] && want=1; done
      on=$(dnf -q repolist --enabled "$r" 2>/dev/null | grep -c "^$r " || true)
      if [ "$want" = 1 ] && [ "$on" = 0 ]; then dnf config-manager -q --set-enabled "$r"; changed=1; fi
      if [ "$want" = 0 ] && [ "$on" != 0 ]; then dnf config-manager -q --set-disabled "$r"; changed=1; fi
    done
    [ "$changed" = 1 ] && echo CHANGED || true
    dnf -q repolist --enabled | grep -E '^mysql' | awk '{print $1}' | tr '\n' ' '
  register: mysql_repos
  changed_when: "'CHANGED' in mysql_repos.stdout"
  tags: [install, repo]

- name: Install the Percona repository package
  dnf:
    name: "{{ percona_repo_rpm_url }}"
    state: present
    disable_gpg_check: yes
  tags: [install, repo]

- name: Enable the Percona XtraBackup 8.4 LTS channel
  shell: |
    if [ ! -f /etc/yum.repos.d/percona-{{ percona_channel }}-release.repo ]; then
      percona-release enable-only {{ percona_channel }} release >/dev/null && echo CHANGED
    fi
  register: percona_channel_out
  changed_when: "'CHANGED' in percona_channel_out.stdout"
  tags: [install, repo]

- name: Install MySQL Community Server/client {{ mysql_version }}, XtraBackup, rsync
  dnf:
    name:
      - "mysql-community-server-{{ mysql_version }}"
      - "mysql-community-client-{{ mysql_version }}"
      - "{{ percona_xtrabackup_package }}"
      - rsync
      - policycoreutils-python-utils
    state: present
  tags: [install, packages]

- name: Enable and start mysqld (packaged default config for the first start)
  systemd:
    name: mysqld
    enabled: yes
    state: started
  tags: [install, service]

- name: Wait for MySQL to listen
  wait_for:
    port: "{{ mysql_port }}"
    timeout: 120
  tags: [install, service]

- name: Check whether the root option file already exists
  stat:
    path: /root/.my.cnf
  register: root_mycnf
  tags: [install]

# The RPM's first start writes a temporary root password to /var/log/mysqld.log
# (the packaged log location -- before configure.yml moves the log).
- name: Read the temporary root password (first install only)
  shell: |
    grep 'temporary password' /var/log/mysqld.log | tail -1 | sed 's/.*root@localhost: //'
  register: temp_root_password
  changed_when: false
  no_log: true
  when: not root_mycnf.stat.exists
  tags: [install]

- name: Set the real root password (first install only)
  shell: |
    mysql --connect-expired-password -u root -p"$TMP_PW" -e "ALTER USER 'root'@'localhost' IDENTIFIED BY '{{ mysql_root_password }}';"
  environment:
    TMP_PW: "{{ temp_root_password.stdout }}"
  no_log: true
  when: not root_mycnf.stat.exists
  tags: [install]

- name: Write the root-only client option file (mysql, mysqladmin, xtrabackup read [client])
  copy:
    dest: /root/.my.cnf
    owner: root
    group: root
    mode: '0600'
    content: |
      [client]
      user=root
      password="{{ mysql_root_password }}"
  no_log: true
  tags: [install]

- name: Verify MySQL and XtraBackup versions
  shell: |
    mysql -N -e "SELECT CONCAT('mysql=', VERSION())"
    xtrabackup --version 2>&1 | grep -o 'xtrabackup version [^ ]*'
  register: version_check
  changed_when: false
  tags: [install, verify]

- name: Display versions
  debug:
    msg: "{{ inventory_hostname }}: {{ version_check.stdout_lines }}"
  tags: [install, verify]
```

The root password is set once: the temporary password from the first
start → `ALTER USER` with `--connect-expired-password` (the temporary password
is passed through an environment variable, and the task is `no_log`). Then it's
written to a **root-only `/root/.my.cnf`**. Every later task runs plain
`mysql -e …`, and XtraBackup reads the same file (`--defaults-extra-file`), so
the password never appears on a command line, in `ps`, or in Ansible output.
The plan uninstalled `validate_password`. That isn't needed (the lab
passwords satisfy the default policy), so the component stays.

### `tasks/configure.yml`

```yaml
---
# Lab config (server_id, GTID, binlog, log location) + firewall. Both hosts.

- name: Create the log directory (mysqld writes it)
  file:
    path: "{{ log_dir }}"
    state: directory
    owner: mysql
    group: mysql
    mode: '0750'
  tags: [configure, directories]

# XtraBackup runs as root and the seed stream recreates this directory as
# root (0700); owning it mysql:mysql here made every rerun report "changed".
- name: Create the backup directory (root-only, XtraBackup's workspace)
  file:
    path: "{{ backup_dir }}"
    state: directory
    owner: root
    group: root
    mode: '0700'
  tags: [configure, directories]

# SELinux is ENFORCING on these VMs. The policy already maps
# /var/log/mysql(/.*)? to mysqld_log_t, but a freshly created directory keeps
# its parent's label until restorecon -- mysqld then can't open its error log.
- name: Apply SELinux labels to the MySQL log directory
  command: restorecon -R {{ log_dir }}
  register: log_restorecon
  changed_when: log_restorecon.stdout | length > 0
  tags: [configure, selinux]

- name: Make sure /etc/my.cnf includes /etc/my.cnf.d
  lineinfile:
    path: /etc/my.cnf
    line: "!includedir /etc/my.cnf.d"
    create: no
  notify: restart mysqld
  tags: [configure]

- name: Render the lab replication config
  template:
    src: my.cnf.j2
    dest: /etc/my.cnf.d/lab-replication.cnf
    owner: root
    group: root
    mode: '0644'
  notify: restart mysqld
  tags: [configure]

- name: Apply configuration changes now
  meta: flush_handlers
  tags: [configure]

- name: Wait for MySQL after a restart
  wait_for:
    port: "{{ mysql_port }}"
    timeout: 120
  tags: [configure]

- name: Confirm the running settings
  shell: mysql -N -e "SELECT CONCAT('server_id=', @@server_id, ' gtid_mode=', @@gtid_mode, ' log_bin=', @@log_bin, ' uuid=', @@server_uuid)"
  register: running_settings
  changed_when: false
  tags: [configure, verify]

- name: Display running settings
  debug:
    msg: "{{ inventory_hostname }}: {{ running_settings.stdout }}"
  tags: [configure, verify]

- name: Check firewalld status
  command: systemctl is-active firewalld
  register: firewalld_status
  failed_when: false
  changed_when: false
  tags: [configure, firewall]

- name: Open the MySQL port in firewalld
  firewalld:
    port: "{{ mysql_port }}/tcp"
    permanent: yes
    immediate: yes
    state: enabled
  when: firewalld_status.stdout | trim == 'active'
  tags: [configure, firewall]

# SSH key mesh for the seed stream: the SOURCE runs `ssh <replica>`, and after a
# switchover/failover the source is vm6 -- so each host needs its own devops
# key, authorized on the other (only vm5 -> vm6 existed; a reverse reseed
# failed, found live 2026-12-06).
- name: Ensure the devops user has an SSH key
  become: yes
  become_user: "{{ ansible_user }}"
  shell: |
    [ -f ~/.ssh/id_rsa ] && exit 0
    mkdir -p ~/.ssh && chmod 700 ~/.ssh && ssh-keygen -q -t rsa -b 4096 -N '' -f ~/.ssh/id_rsa && echo CREATED
  register: ssh_key
  changed_when: "'CREATED' in ssh_key.stdout"
  tags: [configure, ssh_mesh]

- name: Read each host's public key
  slurp:
    src: "/home/{{ ansible_user }}/.ssh/id_rsa.pub"
  register: ssh_pub
  tags: [configure, ssh_mesh]

- name: Authorize every host's key on every host
  ansible.posix.authorized_key:
    user: "{{ ansible_user }}"
    key: "{{ hostvars[item].ssh_pub.content | b64decode }}"
    state: present
  loop: "{{ ansible_play_hosts_all }}"
  tags: [configure, ssh_mesh]
```

`/etc/my.cnf.d/lab-replication.cnf` is a dedicated file rather than
overwriting the package-provided `/etc/my.cnf` directly — RHEL/OL's MySQL
packaging already includes `/etc/my.cnf.d/*.cnf` via `!includedir` in the
base file, so this is the standard, upgrade-safe way to layer config on
top rather than fighting the package for ownership of one file.

### `tasks/replication_user.yml` (source only)

```yaml
---
# Replication account on the source (it replicates to the replica with the
# seed backup, so after a role swap the new source already has it too).

- name: Create the replication user (idempotent)
  shell: |
    before=$(mysql -N -e "SELECT COUNT(*) FROM mysql.user WHERE user='{{ mysql_repl_user }}' AND host='%'")
    mysql -e "CREATE USER IF NOT EXISTS '{{ mysql_repl_user }}'@'%' IDENTIFIED BY '{{ mysql_repl_password }}';
              GRANT REPLICATION SLAVE ON *.* TO '{{ mysql_repl_user }}'@'%';"
    [ "$before" = "0" ] && echo CREATED || true
  register: repl_user
  changed_when: "'CREATED' in repl_user.stdout"
  no_log: true
  when: inventory_hostname == repl_source_host
  tags: [replication_user]

# root is localhost-only. Remote GUI tools (MySQL Workbench on the Windows
# host) log in as this lab admin, limited to the lab subnet. Created on the
# source; it replicates to the replica like any other DDL.
- name: Create the remote lab admin user for GUI tools (idempotent)
  shell: |
    before=$(mysql -N -e "SELECT COUNT(*) FROM mysql.user WHERE user='{{ mysql_admin_user }}' AND host='{{ mysql_admin_host }}'")
    mysql -e "CREATE USER IF NOT EXISTS '{{ mysql_admin_user }}'@'{{ mysql_admin_host }}' IDENTIFIED BY '{{ mysql_admin_password }}';
              GRANT ALL PRIVILEGES ON *.* TO '{{ mysql_admin_user }}'@'{{ mysql_admin_host }}' WITH GRANT OPTION;"
    [ "$before" = "0" ] && echo CREATED || true
  register: admin_user
  changed_when: "'CREATED' in admin_user.stdout"
  no_log: true
  when: inventory_hostname == repl_source_host
  tags: [replication_user, admin_user]
```

---
### `tasks/backup.yml` (source → replica stream)

```yaml
---
# Seed step 1 of 2: hot XtraBackup of the SOURCE, streamed straight into the
# replica's backup_dir (xtrabackup --stream=xbstream | ssh replica xbstream -x).
#
# Differs from the guide's plan (backup to disk on vm5, then synchronize via
# the controller, then copy): the controller IS vm5 here, the backup files are
# root-only, and streaming is XtraBackup's native way to seed a replica --
# one pass, no intermediate copy on the source.
#
# Skipped when the replica is already replicating from the source and both
# threads are running (so a rerun of full-repl doesn't reseed), unless
# force_reseed=true.

- name: Is the replica already replicating from the source?
  shell: |
    mysql -e "SHOW REPLICA STATUS\G" 2>/dev/null | grep -E "Source_Host|Replica_IO_Running:|Replica_SQL_Running:" || true
  register: seed_state
  changed_when: false
  when: inventory_hostname == repl_replica_host
  tags: [backup, seed]

- name: Decide whether a (re)seed is needed
  set_fact:
    seed_needed: >-
      {{ (force_reseed | default(false) | bool)
         or ('Source_Host: ' ~ hostvars[repl_source_host].ansible_host) not in hostvars[repl_replica_host].seed_state.stdout
         or 'Replica_IO_Running: Yes' not in hostvars[repl_replica_host].seed_state.stdout
         or 'Replica_SQL_Running: Yes' not in hostvars[repl_replica_host].seed_state.stdout }}
  tags: [backup, seed]

- name: Show the seed decision
  debug:
    msg: "seed needed: {{ seed_needed }} (replica {{ repl_replica_host }} <- source {{ repl_source_host }}){{ ' [force_reseed]' if (force_reseed | default(false) | bool) else '' }}"
  run_once: true
  tags: [backup, seed]

- name: Stream a hot XtraBackup of the source into the replica's backup_dir
  # set -e as well as pipefail: without -e the trailing `tail` made the task
  # rc=0 even when ssh failed (vm6 had no key for vm5, found live 2026-12-06).
  shell: |
    set -eo pipefail
    xtrabackup --defaults-extra-file=/root/.my.cnf --backup --stream=xbstream \
      --target-dir={{ backup_dir }} --datadir={{ data_dir }} 2>/tmp/xtrabackup_backup.log \
    | ssh -i /home/{{ ansible_user }}/.ssh/id_rsa -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
        {{ ansible_user }}@{{ hostvars[repl_replica_host].ansible_host }} \
        "sudo rm -rf {{ backup_dir }} && sudo install -d -o root -g root -m 0700 {{ backup_dir }} && sudo xbstream -x -C {{ backup_dir }}"
    tail -3 /tmp/xtrabackup_backup.log
    grep -q 'completed OK!' /tmp/xtrabackup_backup.log
  args:
    executable: /bin/bash
  register: xb_stream
  when: inventory_hostname == repl_source_host and (seed_needed | bool)
  changed_when: true
  tags: [backup, seed]

- name: Show the end of the XtraBackup log
  debug:
    msg: "{{ xb_stream.stdout_lines | default([]) }}"
  when: inventory_hostname == repl_source_host and (seed_needed | bool)
  tags: [backup, seed]
```

`xtrabackup_binlog_info` is the whole reason this build can use GTID
auto-position replication without ever manually reading a binlog file/offset
off the primary — XtraBackup writes the exact GTID set that was `SHOW
MASTER STATUS`-consistent at the moment the backup was taken directly into
this file, as the last field of a single tab-separated line (binlog file,
position, GTID set). `restore.yml` reads it straight off disk.

### `tasks/restore.yml` (replica only)

The plan relayed the backup through the controller (`synchronize` pull from
vm5, then `copy` to vm6). That doesn't fit: the controller **is** vm5, and the
backup files are root-only. `backup.yml` now **streams** the hot backup
straight into the replica: `xtrabackup --backup --stream=xbstream | ssh
replica xbstream -x`. This file prepares and restores it there. Everything is
gated on `seed_needed` (decided in `backup.yml`), so a healthy replica is
never wiped by a rerun.

```yaml
---
# Seed step 2 of 2, on the REPLICA: prepare the streamed backup, replace the
# datadir with it, and set gtid_purged from the backup's GTID position.
# Only runs when backup.yml decided a seed was needed.

- name: Verify the streamed backup arrived
  stat:
    path: "{{ backup_dir }}/xtrabackup_binlog_info"
  register: binlog_info_stat
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

# Only restore a backup the SOURCE streamed successfully in THIS run. Without
# this, a skipped/failed stream left the previous seed in backup_dir and the
# replica was silently rolled back to it (found live 2026-12-06, test T8).
- name: Refuse to restore a backup that was not streamed in this run
  assert:
    that:
      - hostvars[repl_source_host].xb_stream is defined
      - hostvars[repl_source_host].xb_stream is not skipped
      - hostvars[repl_source_host].xb_stream is succeeded
    fail_msg: "No successful XtraBackup stream from {{ repl_source_host }} in this run -- refusing to restore whatever is left in {{ backup_dir }}."
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

- name: Assert the backup's GTID position file is present
  assert:
    that:
      - binlog_info_stat.stat.exists
    fail_msg: "{{ backup_dir }}/xtrabackup_binlog_info missing on {{ inventory_hostname }} -- the stream did not complete."
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

- name: Prepare the backup (apply redo -- makes it consistent)
  shell: xtrabackup --prepare --target-dir={{ backup_dir }} 2>&1 | tail -2
  register: xb_prepare
  failed_when: xb_prepare.rc != 0 or 'completed OK' not in xb_prepare.stdout
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  changed_when: true
  tags: [restore, seed]

- name: Stop mysqld on the replica
  systemd:
    name: mysqld
    state: stopped
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

- name: Empty the datadir (copy-back requires an empty target)
  shell: find {{ data_dir }} -mindepth 1 -delete
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  changed_when: true
  tags: [restore, seed]

- name: Copy the prepared backup into the datadir
  shell: xtrabackup --copy-back --target-dir={{ backup_dir }} --datadir={{ data_dir }} 2>&1 | tail -1
  register: xb_copyback
  failed_when: xb_copyback.rc != 0 or 'completed OK' not in xb_copyback.stdout
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  changed_when: true
  tags: [restore, seed]

# auto.cnf holds server_uuid; a replica must not share the source's UUID.
# SELinux (enforcing): files written by xtrabackup as root don't get
# mysqld_db_t on their own -- without restorecon mysqld can't read them.
# mysqld-auto.cnf (SET PERSIST values) lives in the datadir too, so the seed
# copies the SOURCE's persisted settings -- including read_only=OFF. A reseed
# from a source that had been promoted (SET PERSIST read_only=OFF) produced a
# WRITABLE replica, i.e. two writable servers (found live 2026-12-06). Drop it;
# the replica is fenced read-only right after it starts (below).
- name: Ownership, fresh server_uuid, no inherited persisted settings, SELinux labels
  shell: |
    rm -f {{ data_dir }}/auto.cnf {{ data_dir }}/mysqld-auto.cnf
    chown -R mysql:mysql {{ data_dir }}
    chmod 0751 {{ data_dir }}
    restorecon -R {{ data_dir }}
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  changed_when: true
  tags: [restore, seed, selinux]

- name: Start mysqld with the restored data
  systemd:
    name: mysqld
    state: started
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

- name: Wait for MySQL on the replica
  wait_for:
    port: "{{ mysql_port }}"
    timeout: 120
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

# xtrabackup_binlog_info is "<file>\t<pos>\t<gtid set>"; a GTID set with
# several source UUIDs continues on following lines. Join everything after
# the position (the guide's awk '{print $NF}' only took the last fragment).
- name: Read the GTID set captured at backup time
  shell: |
    awk -F'\t' 'NR==1{for(i=3;i<=NF;i++) printf "%s", $i; next} {printf "%s", $0} END{print ""}' \
      {{ backup_dir }}/xtrabackup_binlog_info | tr -d ' '
  register: captured_gtid_set
  changed_when: false
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

- name: Set gtid_purged to the backup's position
  shell: |
    mysql -e "RESET BINARY LOGS AND GTIDS; SET GLOBAL gtid_purged = '{{ captured_gtid_set.stdout | trim }}';"
    mysql -N -e "SELECT CONCAT('gtid_executed=', @@gtid_executed, ' uuid=', @@server_uuid)"
  register: gtid_set
  when: inventory_hostname == repl_replica_host and (seed_needed | bool) and (captured_gtid_set.stdout | trim) != ''
  changed_when: true
  tags: [restore, seed]

- name: Fence the restored replica read-only right after the GTID position is set (before anything can write)
  shell: mysql -e "SET PERSIST read_only = ON; SET PERSIST super_read_only = ON;"
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  changed_when: true
  tags: [restore, seed]

# Emptied, not removed: configure.yml owns the directory (stays changed=0).
- name: Empty the consumed backup (no stale seed can be restored later)
  shell: find {{ backup_dir }} -mindepth 1 -delete
  changed_when: true
  when: inventory_hostname == repl_replica_host and (seed_needed | bool)
  tags: [restore, seed]

- name: Show the replica's GTID position
  debug:
    msg: "{{ gtid_set.stdout_lines | default(['no seed this run']) }}"
  when: inventory_hostname == repl_replica_host
  tags: [restore, seed]
```

`RESET BINARY LOGS AND GTIDS` is 8.4's name for the old `RESET MASTER`.
The GTID set is read by joining every field after the binlog position,
across lines. A set with several source UUIDs wraps onto further lines, which
the plan's `awk '{print $NF}'` would have cut off. Two things the plan
missed, both needed on these VMs:
- **`rm auto.cnf`**: the replica must get its own `server_uuid`.
- **`restorecon -R` on the datadir**: SELinux is enforcing, and files written
  by XtraBackup as root don't get `mysqld_db_t`, so `mysqld` couldn't read
  them.

### `tasks/replication.yml` (source + replica)

```yaml
---
# Point the replica at the source (GTID auto-position), start it, and make the
# replica read-only / the source writable. Idempotent: skips CHANGE
# REPLICATION SOURCE when the replica already replicates from this source.

- name: Make the source writable (SET PERSIST survives restarts)
  shell: |
    if [ "$(mysql -N -e 'SELECT @@super_read_only + @@read_only')" != "0" ]; then
      mysql -e "SET PERSIST super_read_only = OFF; SET PERSIST read_only = OFF;" && echo CHANGED
    fi
  register: source_rw
  changed_when: "'CHANGED' in source_rw.stdout"
  when: inventory_hostname == repl_source_host
  tags: [replication]

- name: Current replica state
  shell: mysql -e "SHOW REPLICA STATUS\G" | grep -E "Source_Host|Replica_IO_Running:|Replica_SQL_Running:" || true
  register: repl_before
  changed_when: false
  when: inventory_hostname == repl_replica_host
  tags: [replication]

- name: Read both GTID sets
  shell: mysql -N -e "SELECT REPLACE(@@gtid_executed, CHAR(10), '')"
  register: rp_gtid
  changed_when: false
  tags: [replication]

# A replica holding transactions its source never had must not just be pointed
# at that source: replication starts fine, but the two are silently different.
# (Found live 2026-12-06: /replication re-pointed a diverged vm5 and reported
# success.) Same check as rejoin.yml; fix = reseed.
- name: Errant transactions on the replica (in replica, not in source)
  shell: mysql -N -e "SELECT GTID_SUBTRACT('{{ hostvars[repl_replica_host].rp_gtid.stdout | trim }}', '{{ hostvars[repl_source_host].rp_gtid.stdout | trim }}')"
  register: rp_errant
  changed_when: false
  when: inventory_hostname == repl_source_host
  tags: [replication]

- name: Refuse to replicate into a diverged replica
  fail:
    msg: >-
      {{ repl_replica_host }} has errant transactions its source {{ repl_source_host }} never received:
      {{ hostvars[repl_source_host].rp_errant.stdout | trim }}. Reseed it: POST /deploy/backup?force_reseed=true
  when: (hostvars[repl_source_host].rp_errant.stdout | trim) != ''
  run_once: true
  tags: [replication]

# caching_sha2_password (8.4 default) refuses a non-TLS login without the
# source's RSA key: SOURCE_SSL=1 uses the server's auto-generated certs,
# GET_SOURCE_PUBLIC_KEY=1 covers the RSA-key exchange path as well.
- name: Configure the replication source (GTID auto-position, TLS)
  shell: |
    mysql -e "STOP REPLICA;
      CHANGE REPLICATION SOURCE TO
        SOURCE_HOST='{{ hostvars[repl_source_host].ansible_host }}',
        SOURCE_PORT={{ mysql_port }},
        SOURCE_USER='{{ mysql_repl_user }}',
        SOURCE_PASSWORD='{{ mysql_repl_password }}',
        SOURCE_AUTO_POSITION=1,
        SOURCE_SSL=1,
        GET_SOURCE_PUBLIC_KEY=1,
        SOURCE_CONNECT_RETRY=10,
        SOURCE_RETRY_COUNT=8640;
      START REPLICA;"
  no_log: true
  when: >-
    inventory_hostname == repl_replica_host and (
      ('Source_Host: ' ~ hostvars[repl_source_host].ansible_host) not in repl_before.stdout
      or 'Replica_IO_Running: Yes' not in repl_before.stdout
      or 'Replica_SQL_Running: Yes' not in repl_before.stdout)
  changed_when: true
  tags: [replication]

- name: Make the replica read-only (super_read_only also blocks SUPER users)
  shell: |
    if [ "$(mysql -N -e 'SELECT @@super_read_only')" != "1" ]; then
      mysql -e "SET PERSIST read_only = ON; SET PERSIST super_read_only = ON;" && echo CHANGED
    fi
  register: replica_ro
  changed_when: "'CHANGED' in replica_ro.stdout"
  when: inventory_hostname == repl_replica_host
  tags: [replication]

- name: Wait for both replica threads to run
  shell: mysql -e "SHOW REPLICA STATUS\G"
  register: repl_status
  retries: 18
  delay: 5
  until: "'Replica_IO_Running: Yes' in repl_status.stdout and 'Replica_SQL_Running: Yes' in repl_status.stdout"
  changed_when: false
  # sync_rebuild.yml sets repl_wait_strict=false and decides itself (escalation to a reseed):
  # a failed host there must not drop out of the play.
  ignore_errors: "{{ not (repl_wait_strict | default(true) | bool) }}"
  when: inventory_hostname == repl_replica_host
  tags: [replication]

- name: Show the key replica status fields
  debug:
    msg: "{{ repl_status.stdout_lines | map('trim') | select('search', '^(Source_Host|Replica_IO_Running|Replica_SQL_Running|Seconds_Behind_Source|Last_IO_Error|Last_SQL_Error|Auto_Position|Source_SSL_Allowed|Retrieved_Gtid_Set|Executed_Gtid_Set):') | list }}"
  when: inventory_hostname == repl_replica_host
  tags: [replication]
```

`SOURCE_AUTO_POSITION=1` is the payoff of the whole GTID + `gtid_purged`
setup above — with it, MySQL negotiates exactly where to resume replication
from the GTID sets each side already knows about, no `SOURCE_LOG_FILE`/
`SOURCE_LOG_POS` to compute by hand the way non-GTID replication would need.

### `tasks/validate.yml`

End-to-end check, run as the last `full-repl` step and by `POST /deploy/validate`.

```yaml
---
# End-to-end check: write a row on the source, see it arrive on the replica,
# and compare GTID sets, lag and read-only flags. Writes only to lab_schema.

- name: Write a marker row on the source
  shell: |
    mysql -e "CREATE DATABASE IF NOT EXISTS {{ lab_schema }};
      CREATE TABLE IF NOT EXISTS {{ lab_schema }}.repl_check (
        id BIGINT AUTO_INCREMENT PRIMARY KEY, note VARCHAR(100), src VARCHAR(64),
        ts TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6));
      INSERT INTO {{ lab_schema }}.repl_check (note, src) VALUES ('validate', @@hostname);"
    mysql -N -e "SELECT MAX(id) FROM {{ lab_schema }}.repl_check"
  register: marker
  changed_when: true
  when: inventory_hostname == repl_source_host
  tags: [validate]

- name: Wait for the marker row on the replica
  shell: mysql -N -e "SELECT COUNT(*) FROM {{ lab_schema }}.repl_check WHERE id = {{ hostvars[repl_source_host].marker.stdout_lines[-1] }}"
  register: marker_seen
  retries: 12
  delay: 5
  until: marker_seen.stdout | trim == '1'
  changed_when: false
  when: inventory_hostname == repl_replica_host
  tags: [validate]

- name: Collect role, read-only flags, GTID set and lag
  shell: |
    mysql -N -e "SELECT CONCAT('server_id=', @@server_id, ' read_only=', @@read_only, ' super_read_only=', @@super_read_only, ' rows=', (SELECT COUNT(*) FROM {{ lab_schema }}.repl_check))"
    mysql -N -e "SELECT CONCAT('gtid_executed=', REPLACE(@@gtid_executed, '\n', ''))"
    mysql -e "SHOW REPLICA STATUS\G" | grep -E "^ *(Source_Host|Replica_IO_Running|Replica_SQL_Running|Seconds_Behind_Source|Last_IO_Error|Last_SQL_Error):" || echo "  (not a replica)"
  register: summary
  changed_when: false
  tags: [validate]

- name: Display
  debug:
    msg: "{{ inventory_hostname }} ({{ 'SOURCE' if inventory_hostname == repl_source_host else 'REPLICA' }}): {{ summary.stdout_lines | map('trim') | list }}"
  tags: [validate]

- name: Assert the replica is healthy, read-only and in step
  assert:
    that:
      - "'Replica_IO_Running: Yes' in summary.stdout"
      - "'Replica_SQL_Running: Yes' in summary.stdout"
      - "'super_read_only=1' in summary.stdout"
    fail_msg: "Replica {{ inventory_hostname }} is not healthy/read-only -- see the output above."
  when: inventory_hostname == repl_replica_host
  tags: [validate]
```

### `tasks/main.yml`

```yaml
---
# Full role in build order (playbooks normally include individual files).
- name: Install
  include_tasks: install.yml
- name: Configure
  include_tasks: configure.yml
- name: Replication user
  include_tasks: replication_user.yml
- name: Seed -- backup (stream to the replica)
  include_tasks: backup.yml
- name: Seed -- restore on the replica
  include_tasks: restore.yml
- name: Replication
  include_tasks: replication.yml
- name: Validate
  include_tasks: validate.yml
```

### `handlers/main.yml`

```yaml
---
# MySQL replication role handlers

- name: restart mysqld
  systemd:
    name: mysqld
    state: restarted
```

---
## Part 4 — Playbooks, inventory, and `ansible.cfg`

### `ansible/inventory/hosts.ini`

```ini
# Controller = VM5 itself (code cloned onto devops_VM5 and run from there),
# so vm5 uses a local connection and only vm6 goes over SSH -- same layout as
# the Oracle lab on VM3. server_id is a fixed per-host identity (never changes
# with the role); repl_source_host / repl_replica_host decide the direction.
[mysql_servers]
vm5 ansible_host=192.168.70.133 vmware_name=devops_VM5 server_id=1 ansible_connection=local ansible_python_interpreter=/usr/libexec/platform-python
vm6 ansible_host=192.168.70.134 vmware_name=devops_VM6 server_id=2 ansible_connection=ssh

[mysql_servers:vars]
ansible_user=devops
ansible_ssh_private_key_file=/home/devops/.ssh/id_rsa
ansible_port=22
```

Same naming convention as the MSSQL and Oracle inventories — `vmware_name`
carried over for consistency even though nothing in this role needs it yet;
`server_id` is the one genuinely new per-host identity var this role
requires.

### `ansible/playbooks/site.yml`

```yaml
---
- name: "Install + configure MySQL 8.4 and XtraBackup on both hosts, replication user on the source"
  hosts: mysql_servers
  become: yes
  gather_facts: yes

  tasks:
    - name: Run install tasks
      include_role:
        name: mysql_repl
        tasks_from: install.yml
    - name: Run configure tasks
      include_role:
        name: mysql_repl
        tasks_from: configure.yml
    - name: Run topology tasks
      include_role:
        name: mysql_repl
        tasks_from: topology.yml
    - name: Run replication_user tasks
      include_role:
        name: mysql_repl
        tasks_from: replication_user.yml
```

Runs on **both** hosts — `install.yml`/`configure.yml` apply to both;
`replication_user.yml` internally no-ops everywhere except vm5. By the end
of `site.yml`: both hosts have MySQL 8.4 running with GTID/binlog enabled,
and vm5 has a `repl` user granted `REPLICATION SLAVE`.

### `ansible/playbooks/backup.yml`

```yaml
---
- name: "Seed the replica: stream a hot XtraBackup of the source and restore it (skipped if already replicating)"
  hosts: mysql_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run topology tasks (live direction, not the defaults)
      include_role:
        name: mysql_repl
        tasks_from: topology.yml
    - name: Run backup tasks
      include_role:
        name: mysql_repl
        tasks_from: backup.yml
    - name: Run restore tasks
      include_role:
        name: mysql_repl
        tasks_from: restore.yml
```

Both task files run on the whole group; their own `when:` guards
(`repl_source_host` / `repl_replica_host`) do the host-scoping. No task
hardcodes `vm5`/`vm6` (a test enforces it), so the DR guides can flip the
direction by overriding two variables.

### `ansible/playbooks/replication.yml`

```yaml
---
- name: "Start GTID auto-position replication source -> replica"
  hosts: mysql_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run topology tasks (live direction, not the defaults)
      include_role:
        name: mysql_repl
        tasks_from: topology.yml
    - name: Run replication tasks
      include_role:
        name: mysql_repl
        tasks_from: replication.yml
```

### `ansible/playbooks/validate.yml`

```yaml
---
- name: "End-to-end replication check (marker row, GTID, lag, read-only)"
  hosts: mysql_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run topology tasks (live direction, not the defaults)
      include_role:
        name: mysql_repl
        tasks_from: topology.yml
    - name: Run validate tasks
      include_role:
        name: mysql_repl
        tasks_from: validate.yml
```

### `ansible/requirements.yml`

`firewalld` is in `ansible.posix`; 2.x needs ansible-core ≥ 2.15, so it's capped.

```yaml
---
collections:
  # 2.x requires ansible-core >= 2.15; requirements.txt pins ansible-core 2.13 (python 3.9 on EL8)
  - name: ansible.posix
    version: ">=1.5.0,<2.0.0"
```

### `ansible/playbooks/api_service.yml`

`mysql-api.service` on VM5. Run it from the CLI, never through the API, because it restarts the API. SELinux on VM5 is enforcing, so it labels the venv's `bin/` as `bin_t` (otherwise systemd fails with `203/EXEC`), and opens 8002 in firewalld.

```yaml
---
# Run the MySQL FastAPI controller as a systemd service on VM5 so it survives
# reboots (same pattern as python-fastapi-mssql/ansible/playbooks/api_service.yml,
# 2026-12-06): the API starts at boot instead of being started by hand.
#
# Run from the CLI on VM5 -- NOT through the API (it restarts the API process):
#   cd ~/devops/my-devops-project/python-fastapi-mysql
#   .venv/bin/ansible-playbook -i ansible/inventory/hosts.ini ansible/playbooks/api_service.yml
#
# ONE worker on purpose: task history and the 409 concurrency guard live in
# process memory, so `--workers 4` (old run.sh "production" mode) gave four
# separate histories and guards -- /status could contradict itself and two
# workers could start conflicting playbooks.
- name: FastAPI controller as a systemd service (mysql-api.service)
  hosts: vm5
  become: yes
  gather_facts: no

  vars:
    api_user: devops
    api_port: 8002
    api_project_dir: /home/devops/devops/my-devops-project/python-fastapi-mysql

  tasks:
    # SELinux is ENFORCING on VM5/VM6 (as on VM1/VM2) (VM3/VM4 were made permissive by the
    # Oracle prep). systemd (init_t) may not execute files labelled
    # user_home_t, so the unit failed with status=203/EXEC and
    # "avc: denied { execute } ... tcontext=...user_home_t" (2026-12-05).
    # Label the venv's bin/ as bin_t (persistent rule + restorecon) instead
    # of loosening SELinux.
    - name: Ensure semanage is available
      dnf:
        name: policycoreutils-python-utils
        state: present

    - name: Check for the SELinux file-context rule for the venv bin/
      shell: semanage fcontext -l | grep -qF '{{ api_project_dir }}/\.venv/bin(/.*)?'
      register: venv_fcontext
      changed_when: false
      failed_when: false

    - name: Add the rule (venv bin/ -> bin_t)
      command: semanage fcontext -a -t bin_t '{{ api_project_dir }}/\.venv/bin(/.*)?'
      when: venv_fcontext.rc != 0

    - name: Apply the labels
      command: restorecon -R {{ api_project_dir }}/.venv/bin
      register: venv_restorecon
      changed_when: venv_restorecon.stdout | length > 0

    - name: Install the unit
      copy:
        dest: /etc/systemd/system/mysql-api.service
        mode: '0644'
        content: |
          # Managed by Ansible (python-fastapi-mysql/ansible/playbooks/api_service.yml)
          [Unit]
          Description=MySQL replication FastAPI controller (uvicorn :{{ api_port }})
          After=network-online.target mysqld.service
          Wants=network-online.target

          [Service]
          Type=simple
          User={{ api_user }}
          WorkingDirectory={{ api_project_dir }}
          ExecStart={{ api_project_dir }}/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port {{ api_port }}
          Restart=on-failure
          RestartSec=5
          # ansible-playbook runs are children of this process
          TimeoutStopSec=120
          KillMode=mixed

          [Install]
          WantedBy=multi-user.target

    - name: Stop a hand-started uvicorn (it would hold the port)
      shell: |
        if ! systemctl is-active -q mysql-api.service; then
          pkill -f "[u]vicorn app.main:app" && echo STOPPED || true
        fi
      register: manual_uvicorn
      changed_when: "'STOPPED' in manual_uvicorn.stdout"

    - name: Enable and start mysql-api.service
      systemd:
        name: mysql-api.service
        enabled: yes
        state: started
        daemon_reload: yes

    - name: Open the API port in firewalld (Swagger from the Windows host)
      ansible.posix.firewalld:
        port: "{{ api_port }}/tcp"
        permanent: yes
        immediate: yes
        state: enabled

    - name: Wait for the API to answer
      uri:
        url: "http://127.0.0.1:{{ api_port }}/api/v1/health/check"
      register: api_health
      retries: 12
      delay: 5
      until: api_health.status == 200

    - name: Show
      debug:
        msg: "mysql-api.service enabled + active; health {{ api_health.status }}"
```

### `ansible.cfg` (in `python-fastapi-mysql/`, next to `app/`)

```ini
[defaults]
# Run ansible-playbook / uvicorn from python-fastapi-mysql/ so these resolve.
inventory = ./ansible/inventory/hosts.ini
roles_path = ./ansible/roles
collections_path = ./ansible/collections:~/.ansible/collections
log_path = ./logs/ansible.log
host_key_checking = False
interpreter_python = auto_silent
timeout = 30

[ssh_connection]
pipelining = True
```

Identical to the other two services' `ansible.cfg` — persists every run's
output to `logs/ansible.log`, resolves relative to wherever `uvicorn` is
started from, so always launch it from `python-fastapi-mysql/`.

---
## Part 5 — The FastAPI service

This part is the closest parallel of the three DB services to the original
MSSQL one: MySQL's `site` → `backup` → `replication` three-stage sequence
maps almost one-to-one onto MSSQL's `site` → `backup` → `alwayson`, right
down to the same `full-*` combined endpoint shape. Oracle needed a fourth
stage (`standby` split out from `dataguard`) because RMAN duplication and
broker configuration are different enough failure domains to separate; MySQL's
XtraBackup restore and `START REPLICA` are simple enough to combine the way
MSSQL's backup/restore already are.

### `requirements.txt`

```
fastapi==0.109.0
uvicorn[standard]==0.27.0
pydantic==2.5.3
pydantic-settings==2.1.0
paramiko==3.4.0
psutil==5.9.6
python-multipart==0.0.6
ansible-core==2.13.13
pytest==7.4.3
pytest-asyncio==0.21.1
httpx==0.25.2
```

### `app/__init__.py` / `app/routes/__init__.py`

```python
"""App package initialization"""
```

### `app/config.py`

```python
"""Configuration module"""
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
import os


class Settings(BaseSettings):
    """Application settings (override any of them in .env)."""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)

    # Application
    APP_NAME: str = "MySQL Replication Deployment API"
    VERSION: str = "1.0.0"
    DEBUG: bool = os.getenv("DEBUG", "False").lower() == "true"

    # MySQL configuration
    MYSQL_ROOT_PASSWORD: str = os.getenv("MYSQL_ROOT_PASSWORD", "<MYSQL_ROOT_PASSWORD>")
    MYSQL_REPL_PASSWORD: str = os.getenv("MYSQL_REPL_PASSWORD", "<MYSQL_REPL_PASSWORD>")
    MYSQL_VERSION: str = os.getenv("MYSQL_VERSION", "8.4.10")
    MYSQL_PORT: int = int(os.getenv("MYSQL_PORT", "3306"))

    # VMware NAT target addresses
    VM5_HOST: str = os.getenv("VM5_HOST", "192.168.70.133")
    VM6_HOST: str = os.getenv("VM6_HOST", "192.168.70.134")
    VM5_USER: str = os.getenv("VM5_USER", "devops")
    VM6_USER: str = os.getenv("VM6_USER", "devops")

    # SSH configuration (health.py checks these)
    SSH_PORT: int = int(os.getenv("SSH_PORT", "22"))
    SSH_KEY_PATH: str = os.getenv("SSH_KEY_PATH", "~/.ssh/id_rsa")
    SSH_PASSWORD: str = os.getenv("SSH_PASSWORD", "")
    SSH_TIMEOUT: int = int(os.getenv("SSH_TIMEOUT", "30"))

    # Seeding
    BACKUP_DIR: str = os.getenv("BACKUP_DIR", "/backup/xtrabackup")

    # Ansible configuration
    ANSIBLE_INVENTORY: str = os.getenv("ANSIBLE_INVENTORY", "./ansible/inventory/hosts.ini")
    ANSIBLE_PLAYBOOK_DIR: str = os.getenv("ANSIBLE_PLAYBOOK_DIR", "./ansible/playbooks")
    ANSIBLE_CMD: str = os.getenv("ANSIBLE_CMD", "ansible-playbook")
    ANSIBLE_VERBOSE: int = int(os.getenv("ANSIBLE_VERBOSE", "1"))
    ANSIBLE_PRIVATE_KEY_FILE: str = os.getenv("ANSIBLE_PRIVATE_KEY_FILE", "~/.ssh/id_rsa")

    # Logging
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    LOG_DIR: str = os.getenv("LOG_DIR", "./logs")

    # API
    API_TIMEOUT: int = int(os.getenv("API_TIMEOUT", "1800"))  # 30 min per playbook

    @field_validator("DEBUG", mode="before")
    @classmethod
    def parse_debug(cls, value):
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).lower() in {"1", "true", "yes", "on", "debug", "development"}


settings = Settings()
```

`API_TIMEOUT` is the shortest of the three services — no silent installer,
no RMAN active-database duplication over the network, no `dbca`. A hot
XtraBackup snapshot plus copy-back of a lab-sized dataset comfortably fits
in well under 30 minutes.

### `app/ansible_runner.py`

Identical to the MSSQL and Oracle services' file — copy it as-is, nothing
in it is product-specific. See
[`mssql-fastapi-build-from-scratch.md` Part 5](mssql-fastapi-build-from-scratch.md#part-5--the-fastapi-service)
for the full listing.

### `app/deployer.py`

```python
"""Deployment orchestration for the MySQL 8.4 XtraBackup replication lab.

Same skeleton as python-fastapi-oracle-dg (where these patterns were proven
live): atomic 409 guard, non-zero playbook exit = failed task, stop-at-first-
failure sequences carrying partial results, passwords masked by AnsibleRunner.
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime
from typing import Dict, List

from app.ansible_runner import AnsibleRunner
from app.config import settings


logger = logging.getLogger(__name__)


class SequenceStepError(RuntimeError):
    """Raised when one step of a multi-playbook sequence fails, carrying the partial results."""

    def __init__(self, message: str, results: Dict[str, object]) -> None:
        super().__init__(message)
        self.results = results


class TaskConflictError(RuntimeError):
    """Raised by start_task when a host-mutating playbook is already queued/running."""


class AnsibleMysqlDeployer:
    """Deploy MySQL 8.4 + XtraBackup-seeded GTID replication using Ansible playbooks."""

    # Everything except validate changes vm5/vm6. A Swagger double-click sends
    # two requests ~1 s apart -- never run two mutating playbooks at once.
    READ_ONLY_OPERATIONS = ("validate", "repl-status")

    # The full build. Every step is idempotent (packages present, config
    # unchanged, seed skipped while the replica already replicates from the
    # source), so rerunning it -- or running it after a teardown -- only
    # (re)does what's missing.
    FULL_REPL_STEPS = (
        ("site", "site.yml"),                    # install + configure both, replication user on the source
        ("backup_restore", "backup.yml"),        # stream XtraBackup source -> replica, prepare, restore, gtid_purged
        ("replication", "replication.yml"),      # CHANGE REPLICATION SOURCE (GTID, TLS), START REPLICA, read-only replica
        ("validate", "validate.yml"),            # marker row source -> replica, GTID/lag/read-only check
    )

    def __init__(self) -> None:
        self.ansible = AnsibleRunner()
        self._history: List[Dict] = []
        self._lock = threading.Lock()

    # ---------------- task bookkeeping ----------------

    def start_task(self, operation: str) -> str:
        """Register a task; refuse (TaskConflictError) if it would overlap a mutating one.
        Check and insert happen under one lock acquisition."""
        task_id = str(uuid.uuid4())
        with self._lock:
            if operation not in self.READ_ONLY_OPERATIONS:
                for task in self._history:
                    if task["status"] in ("queued", "running") and task["operation"] not in self.READ_ONLY_OPERATIONS:
                        raise TaskConflictError(
                            f"'{task['operation']}' (task {task['task_id']}) is still {task['status']} -- "
                            f"wait for it to finish (GET /api/v1/deploy/status) before starting '{operation}'."
                        )
            self._history.insert(0, {
                "task_id": task_id,
                "operation": operation,
                "status": "queued",
                "started_at": datetime.now().isoformat(),
                "completed_at": None,
                "results": None,
                "error": None,
            })
        return task_id

    def get_history(self) -> List[Dict]:
        with self._lock:
            return list(self._history)

    def _update(self, task_id: str, **changes) -> None:
        with self._lock:
            task = next(item for item in self._history if item["task_id"] == task_id)
            task.update(changes)

    def _run_task(self, task_id: str, action) -> None:
        self._update(task_id, status="running")
        operation = next((t["operation"] for t in self.get_history() if t["task_id"] == task_id), "?")
        logger.info(f"Task {task_id} ({operation}) running")
        try:
            result = action()
            # run_playbook() returns normally on a non-zero exit -- that's still a failure.
            if isinstance(result, dict) and result.get("success") is False:
                error = f"{result.get('playbook')} exited with rc={result.get('return_code')}"
                fatal = [line for line in str(result.get("stdout", "")).splitlines() if "fatal:" in line or "FAILED!" in line]
                if fatal:
                    error += f": {fatal[-1][:500]}"
                logger.error(f"Task {task_id} ({operation}) failed -- {error}")
                self._update(task_id, status="failed", completed_at=datetime.now().isoformat(), error=error, results=result)
                return
            logger.info(f"Task {task_id} ({operation}) succeeded")
            self._update(task_id, status="success", completed_at=datetime.now().isoformat(), results=result)
        except Exception as exc:
            logger.exception(f"Deployment task {task_id} ({operation}) failed")
            self._update(task_id, status="failed", completed_at=datetime.now().isoformat(),
                         error=str(exc), results=getattr(exc, "results", None))

    def _run_steps(self, steps, results: Dict[str, object], extra: Dict[str, object] | None = None) -> Dict[str, object]:
        """Run playbooks in order, stopping at the first failure (SequenceStepError keeps partial results)."""
        for key, playbook in steps:
            results[key] = self.ansible.run_playbook(playbook, extra_vars={**self._build_extra_vars(), **(extra or {})})
            if not results[key]["success"]:
                raise SequenceStepError(f"{key} step failed; see results.{key} for details", results)
        return results

    # ---------------- build ----------------

    def deploy_site(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("site.yml", extra_vars=self._build_extra_vars()))

    def deploy_backup_restore(self, task_id: str, force_reseed: bool = False) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "backup.yml", extra_vars={**self._build_extra_vars(), "force_reseed": bool(force_reseed)}))

    def deploy_replication(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("replication.yml", extra_vars=self._build_extra_vars()))

    def deploy_validate(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("validate.yml", extra_vars=self._build_extra_vars()))

    def deploy_full_repl(self, task_id: str) -> None:
        self._run_task(task_id, self._run_full_repl_sequence)

    def _run_full_repl_sequence(self) -> Dict[str, object]:
        return self._run_steps(self.FULL_REPL_STEPS, {})

    # ---------------- DR (mysql-replication-failover-implementation.md) ----------------
    # target = the host that should END UP as the source (switchover/failover)
    # or be brought back as a replica (rejoin). Direction-agnostic; the
    # playbooks read the live topology, never assume vm5 is the source.

    def deploy_repl_status(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("repl_status.yml", extra_vars=self._build_extra_vars()))

    def deploy_switchover(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "switchover.yml", extra_vars={**self._build_extra_vars(), "switchover_target": target}))

    def deploy_failover(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "failover.yml", extra_vars={**self._build_extra_vars(), "failover_target": target}))

    def deploy_rejoin(self, task_id: str, target: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "rejoin.yml", extra_vars={**self._build_extra_vars(), "rejoin_target": target}))

    def deploy_sync_rebuild(self, task_id: str, target: str, force_reseed: bool = False) -> None:
        # rebuild_force_reseed, not force_reseed: an extra-var named force_reseed
        # would beat the playbook's own include vars for the reseed step.
        self._run_task(task_id, lambda: self.ansible.run_playbook(
            "sync_rebuild.yml", extra_vars={**self._build_extra_vars(), "rebuild_target": target,
                                            "rebuild_force_reseed": bool(force_reseed)}))

    # ---------------- reverse path (mysql-rewind-and-teardown-implementation.md) ----------------
    # Two levels, like python-fastapi-oracle-dg / -mssql:
    #   1 /teardown        both servers re-initialised, MySQL stays installed
    #     /rewind          teardown + the full-repl steps
    #   2 /reset-baseline  uninstall: MySQL + XtraBackup removed (a superset of teardown)

    def get_rewind_plan(self) -> Dict[str, object]:
        """Static description of the reverse path (not a dry-run)."""
        return {
            "note": "Describes what each endpoint does; not a live dry-run.",
            "teardown": {
                "level": 1,
                "endpoint": "POST /api/v1/deploy/teardown",
                "playbooks": ["teardown.yml"],
                "removes": [
                    "Replication on whichever host is the replica (config, relay logs)",
                    "Both datadirs wiped and re-initialised by the RPM's first-start script: "
                    "labdb, repl and dba users, binlogs, GTID history (gtid_executed empty), "
                    "persisted settings (read_only), server_uuid (new)",
                    "XtraBackup workspace (/backup/xtrabackup contents) and /tmp/xtrabackup_backup.log",
                ],
                "keeps": ["MySQL 8.4.10 + XtraBackup packages and repos", "lab config /etc/my.cnf.d/lab-replication.cnf",
                          "root password (re-set, so /root/.my.cnf still works)", "firewalld 3306", "error logs",
                          "SSH key mesh", "API service"],
                "note": "MySQL Workbench can't log in as dba until the rebuild recreates it.",
            },
            "rewind": {
                "level": "1 + rebuild",
                "endpoint": "POST /api/v1/deploy/rewind",
                "playbooks": ["teardown.yml"] + [p for _, p in self.FULL_REPL_STEPS],
                "note": "Rebuild = the same steps as POST /deploy/full-repl; vm5 becomes the source again.",
            },
            "reset_baseline": {
                "level": 2,
                "endpoint": "POST /api/v1/deploy/reset-baseline",
                "playbooks": ["uninstall.yml"],
                "removes": [
                    "Everything teardown removes, plus:",
                    "mysql-community-* 8.4.10, percona-xtrabackup-84, mysql84-community-release, percona-release",
                    "MySQL/Percona repo files; AppStream mysql module reset",
                    "/var/lib/mysql, /var/log/mysql, /backup/xtrabackup, /etc/my.cnf(.d), /root/.my.cnf, /var/log/mysqld.log",
                    "mysql OS user + group, firewalld 3306",
                ],
                "keeps": ["CentOS vault repo edits", "rsync, policycoreutils-python-utils", "SSH key mesh",
                          "the API service on VM5 (venv, mysql-api.service, :8002)"],
                "then": "POST /api/v1/deploy/full-repl rebuilds from bare",
            },
        }

    def deploy_teardown(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("teardown.yml", extra_vars=self._build_extra_vars()))

    def deploy_rewind(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self._run_steps((("teardown", "teardown.yml"),) + self.FULL_REPL_STEPS, {}))

    def deploy_reset_baseline(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("uninstall.yml", extra_vars=self._build_extra_vars()))

    # ---------------- info ----------------

    def get_hosts(self) -> Dict:
        return {
            "hosts": [
                {"name": "vm5", "host": settings.VM5_HOST, "user": settings.VM5_USER, "port": settings.SSH_PORT, "role": "primary (source)"},
                {"name": "vm6", "host": settings.VM6_HOST, "user": settings.VM6_USER, "port": settings.SSH_PORT, "role": "replica"},
            ]
        }

    def resolve_hosts(self) -> Dict:
        import socket

        results = {}
        for hostname in [settings.VM5_HOST, settings.VM6_HOST]:
            try:
                results[hostname] = {"address": socket.gethostbyname(hostname), "resolved": True}
            except OSError as exc:
                results[hostname] = {"resolved": False, "error": str(exc)}
        return results

    def ping_hosts(self) -> Dict:
        import socket

        results = []
        for host in [settings.VM5_HOST, settings.VM6_HOST]:
            for port, label in ((settings.SSH_PORT, "ssh"), (settings.MYSQL_PORT, "mysql")):
                try:
                    with socket.create_connection((host, port), timeout=5):
                        results.append({"host": host, "port": port, "service": label, "status": "reachable"})
                except Exception as exc:
                    results.append({"host": host, "port": port, "service": label, "status": "unreachable", "error": str(exc)})
        ssh_ok = all(r["status"] == "reachable" for r in results if r["service"] == "ssh")
        return {"status": "success" if ssh_ok else "failed", "results": results}

    def _build_extra_vars(self) -> Dict[str, object]:
        # *password* keys are masked in /status and /history by AnsibleRunner
        return {
            "mysql_root_password": settings.MYSQL_ROOT_PASSWORD,
            "mysql_repl_password": settings.MYSQL_REPL_PASSWORD,
            "mysql_version": settings.MYSQL_VERSION,
            "mysql_port": settings.MYSQL_PORT,
            "backup_dir": settings.BACKUP_DIR,
        }
```

Same `SequenceStepError` shape as the other two services — a failed `site`
step stops before `backup_restore`, a failed `backup_restore` stops before
`replication` ever tries to point a replica at a database that was never
actually restored.

---
### `app/routes/deploy.py`

```python
"""Deployment routes -- MySQL 8.4 + XtraBackup GTID replication (vm5 source, vm6 replica)."""
from fastapi import APIRouter, BackgroundTasks, HTTPException, status
import logging

from app.config import settings
from app.deployer import AnsibleMysqlDeployer, TaskConflictError

logger = logging.getLogger(__name__)
router = APIRouter()
deployer = AnsibleMysqlDeployer()


def _start(operation: str, runner, *args, playbook: str, message: str, minutes: int, **body_extra):
    """Register the task (409 if another mutating task is queued/running) and queue the runner."""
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
        "estimated_duration_minutes": minutes,
        "instructions": "Poll GET /api/v1/deploy/status or /history; live output: GET /api/v1/logs/latest?source=ansible",
        **body_extra,
    }


@router.get("/status")
async def get_deployment_status():
    """Latest task status."""
    history = deployer.get_history()
    latest = history[0] if history else None
    return {
        "status": latest["status"] if latest else "ready",
        "latest_task": latest,
        "engine": "ansible",
        "mysql_version": settings.MYSQL_VERSION,
        "vm5": settings.VM5_HOST,
        "vm6": settings.VM6_HOST,
    }


@router.post("/install")
async def deploy_install(background_tasks: BackgroundTasks):
    """site.yml: install + configure MySQL 8.4 and XtraBackup on vm5 + vm6, replication user on the source."""
    logger.info("Received deployment request - Install (site.yml)")
    task_id, body = _start("site", None, playbook="site.yml", message="MySQL install/configure started", minutes=10)
    background_tasks.add_task(deployer.deploy_site, task_id)
    return body


@router.post("/backup")
async def deploy_backup_restore(background_tasks: BackgroundTasks, force_reseed: bool = False):
    """backup.yml: stream a hot XtraBackup of vm5 into vm6, prepare and restore it, set gtid_purged.
    Skipped while vm6 already replicates from vm5, unless force_reseed=true."""
    logger.info(f"Received deployment request - Backup/restore (force_reseed={force_reseed})")
    task_id, body = _start("backup-restore", None, playbook="backup.yml",
                           message="XtraBackup seed of the replica started", minutes=5, force_reseed=force_reseed)
    background_tasks.add_task(deployer.deploy_backup_restore, task_id, force_reseed)
    return body


@router.post("/replication")
async def deploy_replication(background_tasks: BackgroundTasks):
    """replication.yml: GTID auto-position replication vm5 -> vm6 (TLS), replica read-only."""
    logger.info("Received deployment request - Replication")
    task_id, body = _start("replication", None, playbook="replication.yml", message="Replication setup started", minutes=2)
    background_tasks.add_task(deployer.deploy_replication, task_id)
    return body


@router.post("/validate")
async def deploy_validate(background_tasks: BackgroundTasks):
    """validate.yml: marker row on the source must appear on the replica; GTID, lag, read-only check."""
    logger.info("Received deployment request - Validate")
    task_id, body = _start("validate", None, playbook="validate.yml", message="Replication validation started", minutes=1)
    background_tasks.add_task(deployer.deploy_validate, task_id)
    return body


@router.post("/full-repl")
async def deploy_full_repl(background_tasks: BackgroundTasks):
    """The whole build in order (site, backup/restore, replication, validate). Idempotent:
    steps already done are skipped, so it also resumes after a failure."""
    logger.info("Received deployment request - Full replication workflow")
    task_id, body = _start("full-repl", None, playbook="site.yml, backup.yml, replication.yml, validate.yml",
                           message="Full MySQL replication build started", minutes=20,
                           playbooks=[p for _, p in deployer.FULL_REPL_STEPS])
    background_tasks.add_task(deployer.deploy_full_repl, task_id)
    return body


@router.get("/history")
async def get_deployment_history():
    history = deployer.get_history()
    return {"status": "success", "count": len(history), "executions": history}


@router.get("/hosts")
async def get_target_hosts():
    return {
        "status": "success",
        "inventory": deployer.get_hosts(),
        "dns": deployer.resolve_hosts(),
        "ansible_inventory": settings.ANSIBLE_INVENTORY,
        "ansible_playbooks": settings.ANSIBLE_PLAYBOOK_DIR,
    }


@router.post("/ping")
async def ping_target_hosts():
    """TCP reachability of SSH (22) and MySQL (3306) on vm5/vm6."""
    return deployer.ping_hosts()



# ---------------------------------------------------------------------------
# DR -- switchover / failover / rejoin (docs/guides/mysql-replication-failover-implementation.md)
# ---------------------------------------------------------------------------

_TARGETS = ("vm5", "vm6")


def _check_target(target: str) -> None:
    if target not in _TARGETS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="target must be 'vm5' or 'vm6'")


@router.post("/repl-status")
async def deploy_repl_status(background_tasks: BackgroundTasks):
    """Read-only snapshot: live topology, read-only flags, GTID sets, replica threads. Changes nothing."""
    task_id, body = _start("repl-status", None, playbook="repl_status.yml", message="Replication status started", minutes=1)
    background_tasks.add_task(deployer.deploy_repl_status, task_id)
    return body


@router.post("/switchover")
async def deploy_switchover(background_tasks: BackgroundTasks, target: str):
    """PLANNED role swap so `target` (vm5 or vm6) becomes the source -- zero data loss.
    Locks the old source, waits until the target has applied its exact GTID set, promotes the
    target, re-points the old source as a replica (TLS, auto-position) and validates.
    Switch back = the same call with the other target."""
    _check_target(target)
    logger.info(f"Received deployment request - Switchover to {target}")
    task_id, body = _start(f"switchover-{target}", None, playbook="switchover.yml",
                           message=f"Switchover to {target} started", minutes=2, target=target)
    background_tasks.add_task(deployer.deploy_switchover, task_id, target)
    return body


@router.post("/failover")
async def deploy_failover(background_tasks: BackgroundTasks, target: str):
    """FORCED promotion of `target` when the current source is DOWN. Refuses if the old source
    still answers as writable (split-brain guard). Unshipped transactions on the old source are
    lost. Afterwards bring the old source back with /rejoin -- never just start it."""
    _check_target(target)
    logger.info(f"Received deployment request - Failover to {target}")
    task_id, body = _start(f"failover-{target}", None, playbook="failover.yml",
                           message=f"Failover to {target} started", minutes=2, target=target)
    background_tasks.add_task(deployer.deploy_failover, task_id, target)
    return body


@router.post("/rejoin")
async def deploy_rejoin(background_tasks: BackgroundTasks, target: str):
    """Fence `target` (read-only) and bring it back as a replica of the current source, if it has
    no errant transactions; otherwise it stays fenced and you reseed with /backup?force_reseed=true."""
    _check_target(target)
    logger.info(f"Received deployment request - Rejoin {target}")
    task_id, body = _start(f"rejoin-{target}", None, playbook="rejoin.yml",
                           message=f"Rejoin of {target} started", minutes=2, target=target)
    background_tasks.add_task(deployer.deploy_rejoin, task_id, target)
    return body


@router.post("/sync-rebuild")
async def deploy_sync_rebuild(background_tasks: BackgroundTasks, target: str, force_reseed: bool = False):
    """DR sync/rebuild: make `target` an in-sync replica of the current source with the cheapest SAFE repair.
    NONE already in sync | A threads stopped -> START REPLICA | B not replicating (e.g. old primary after a
    failover) -> fence + re-point, no data copied | C XtraBackup reseed when the target has errant GTIDs, the
    source purged binlogs it needs, the SQL thread hit data drift, mysqld won't start, or force_reseed=true.
    A/B escalate to C automatically if they fail. Ends with validate."""
    _check_target(target)
    logger.info(f"Received deployment request - Sync/rebuild {target} (force_reseed={force_reseed})")
    task_id, body = _start(f"sync-rebuild-{target}", None, playbook="sync_rebuild.yml",
                           message=f"Sync/rebuild of {target} started", minutes=5, target=target, force_reseed=force_reseed)
    background_tasks.add_task(deployer.deploy_sync_rebuild, task_id, target, force_reseed)
    return body



# ---------------------------------------------------------------------------
# Reverse path -- two levels (docs/guides/mysql-rewind-and-teardown-implementation.md)
# ---------------------------------------------------------------------------

@router.get("/rewind-plan")
async def get_rewind_plan():
    """What /teardown, /rewind and /reset-baseline remove and keep (static, read-only)."""
    return deployer.get_rewind_plan()


@router.post("/teardown")
async def deploy_teardown(background_tasks: BackgroundTasks):
    """LEVEL 1: both servers re-initialised -- no replication, lab data, lab users or GTID history.
    MySQL stays installed and root keeps its password. Rebuild: /full-repl."""
    logger.info("Received deployment request - Teardown (level 1)")
    task_id, body = _start("teardown", None, playbook="teardown.yml",
                           message="Teardown started (both servers re-initialised)", minutes=2)
    background_tasks.add_task(deployer.deploy_teardown, task_id)
    return body


@router.post("/rewind")
async def deploy_rewind(background_tasks: BackgroundTasks):
    """LEVEL 1 + rebuild: teardown, then the /full-repl steps (site, backup, replication, validate)."""
    logger.info("Received deployment request - Rewind (teardown + full-repl)")
    task_id, body = _start("rewind", None, playbook="teardown.yml + full-repl steps",
                           message="Rewind started: teardown, then rebuild via the full-repl steps", minutes=5)
    background_tasks.add_task(deployer.deploy_rewind, task_id)
    return body


@router.post("/reset-baseline")
async def deploy_reset_baseline(background_tasks: BackgroundTasks):
    """LEVEL 2: MySQL + XtraBackup uninstalled, both VMs back to pre-install (the API on VM5 stays).
    Does not rebuild: call /full-repl afterwards."""
    logger.info("Received deployment request - Reset baseline (level 2)")
    task_id, body = _start("reset-baseline", None, playbook="uninstall.yml",
                           message="Reset to bare VMs started (uninstall)", minutes=3)
    background_tasks.add_task(deployer.deploy_reset_baseline, task_id)
    return body
```

Four write endpoints — `install`, `backup`, `replication`, plus the
combined `full-repl` — the exact same count and shape as MSSQL's
`install`/`backup`/`alwayson`/`full-ag`.

### `app/routes/health.py` and `app/routes/logs.py`

Copy both files verbatim from the MSSQL or Oracle service — neither is
product-specific. See
[`mssql-fastapi-build-from-scratch.md` Part 5](mssql-fastapi-build-from-scratch.md#part-5--the-fastapi-service)
for the listing. Same caveat applies here too: `health.py`'s
`GET /api/v1/health/ready` checks for Paramiko/an SSH key, not MySQL or
Ansible reachability — use `GET /api/v1/deploy/hosts` and
`POST /api/v1/deploy/ping` for a real readiness signal.

### `app/main.py`

```python
"""
MySQL 8.4 XtraBackup Replication FastAPI Deployment Service
Main application entry point
"""

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
import logging
from pathlib import Path

# Import routers
from app.routes import deploy, health, logs
from app.config import settings

# Logging configuration
Path(settings.LOG_DIR).mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    handlers=[
        logging.FileHandler(Path(settings.LOG_DIR) / "app.log"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# Create FastAPI app
app = FastAPI(
    title="MySQL Replication Deployment API",
    description="FastAPI service for MySQL 8.4 + Percona XtraBackup GTID replication automation using embedded Ansible playbooks",
    version="1.0.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
)

# Include routers
app.include_router(deploy.router, prefix="/api/v1/deploy", tags=["deployment"])
app.include_router(health.router, prefix="/api/v1/health", tags=["health"])
app.include_router(logs.router, prefix="/api/v1/logs", tags=["logs"])


@app.get("/", tags=["root"])
async def root():
    """Root endpoint - API information"""
    return {
        "service": "MySQL Replication Deployment API",
        "version": "1.0.0",
        "status": "running",
        "docs": "/api/docs",
        "endpoints": {
            "deploy": "/api/v1/deploy",
            "health": "/api/v1/health",
            "logs": "/api/v1/logs",
        },
    }


@app.get("/api/v1/", tags=["api"])
async def api_root():
    """API v1 root"""
    return {
        "version": "1.0.0",
        "endpoints": {
            "deploy": "/api/v1/deploy",
            "health": "/api/v1/health",
            "logs": "/api/v1/logs",
        },
    }


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Global exception handler"""
    logger.error(f"Unhandled exception: {exc}")
    return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"detail": str(exc)})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002, log_level="info")
```

Port `8002` (MSSQL 8000, Oracle 8001). In practice it runs as
`mysql-api.service` on VM5 (`api_service.yml`).

### `.env.example` (copy to `.env`)

```bash
DEBUG=False
LOG_LEVEL=INFO

MYSQL_ROOT_PASSWORD=<MYSQL_ROOT_PASSWORD>
MYSQL_REPL_PASSWORD=<MYSQL_REPL_PASSWORD>
MYSQL_VERSION=8.4.10
MYSQL_PORT=3306

VM5_HOST=192.168.70.133
VM6_HOST=192.168.70.134
VM5_USER=devops
VM6_USER=devops

SSH_PORT=22
SSH_KEY_PATH=/home/devops/.ssh/id_rsa
SSH_TIMEOUT=30

ANSIBLE_INVENTORY=./ansible/inventory/hosts.ini
ANSIBLE_PLAYBOOK_DIR=./ansible/playbooks
ANSIBLE_CMD=ansible-playbook
ANSIBLE_PRIVATE_KEY_FILE=/home/devops/.ssh/id_rsa
ANSIBLE_VERBOSE=1

BACKUP_DIR=/backup/xtrabackup

API_TIMEOUT=1800
```

Change both passwords before any real use — `MYSQL_ROOT_PASSWORD` and
`MYSQL_REPL_PASSWORD` are the two secrets this build creates.

---
## Part 6 — Install and run (on VM5)

```bash
cd ~/devops/my-devops-project/python-fastapi-mysql
python3.9 -m venv .venv
.venv/bin/pip install --upgrade pip && .venv/bin/pip install -r requirements.txt
.venv/bin/ansible-galaxy collection install -r ansible/requirements.yml -p ./ansible/collections
cp .env.example .env                       # set MYSQL_ROOT_PASSWORD / MYSQL_REPL_PASSWORD for anything beyond the lab
.venv/bin/python -m pytest -q              # 10 passed
.venv/bin/ansible all -m ping -o           # vm5 SUCCESS (local), vm6 SUCCESS (ssh)
.venv/bin/ansible-playbook ansible/playbooks/api_service.yml   # mysql-api.service + firewalld 8002
curl http://192.168.70.133:8002/api/v1/health/check
```

## Part 7 — Build it: the CLI way

```bash
B=http://192.168.70.133:8002/api/v1
curl -X POST $B/deploy/ping            # ssh + mysql ports on both VMs
curl -X POST $B/deploy/full-repl       # site -> backup (seed) -> replication -> validate  (~3 min first time)
curl $B/deploy/status                  # poll; live output: GET $B/logs/latest?source=ansible
```
Step by step: `POST /deploy/install`, `/backup` (`?force_reseed=true` to
reseed a healthy replica), `/replication`, `/validate`. A second mutating
call while one runs → **409**.

**Verify independently** (on vm6, as devops):
```bash
sudo mysql -e "SHOW REPLICA STATUS\G" | grep -E "Replica_IO_Running:|Replica_SQL_Running:|Seconds_Behind_Source|Source_SSL_Allowed"
sudo mysql -N -e "SELECT @@super_read_only, @@gtid_executed"     # compare gtid_executed with vm5
```

## Part 8 — Build it: the Swagger UI way

`http://192.168.70.133:8002/api/docs` → **POST `/deploy/full-repl`** → Try
it out → Execute → poll **GET `/deploy/status`**. `health` and `logs` are
read-only.

## Part 9 — Rerun it

`full-repl` is **idempotent** (verified 2026-12-06):
- `site` reports `changed=0`.
- **The seed is skipped** while the replica already replicates from the
  source with both threads running (`seed needed: False`).
- `CHANGE REPLICATION SOURCE` is skipped when already pointing at the source.
- Only `validate` writes (its marker row).

The rerun took 40 s instead of 180 s. The plan expected the opposite ("safe
on a bare pair, destructive on a healthy one"); the seed gate fixed that. To
deliberately rebuild the replica, use `POST /deploy/backup?force_reseed=true`.
Teardown/rewind/reset-baseline:
[`mysql-rewind-and-teardown-implementation.md`](mysql-rewind-and-teardown-implementation.md)
(next to build).

---

## Changes from the original plan

| Plan | Built / why |
|---|---|
| Controller on VM1 | **VM5** (local connection), like Oracle on VM3; `mysql-api.service` on :8002 |
| `mysql80-community-release` + `yum-config-manager` subrepo switch | `mysql84-community-release-el8-3`, **but it enables 9.7 LTS by default**, so it enables exactly the 8.4 server/tools repos and disables the rest. Plus `dnf module disable mysql` (AppStream hides community packages otherwise) |
| `percona-release setup pxb-innovation-lts` | `percona-release enable-only pxb-84-lts release`; `percona-xtrabackup-84` 8.4.0-8 works with 8.4.10 |
| Root password on every command line | Root-only `/root/.my.cnf`; tasks `no_log`; XtraBackup reads the same file; API output masks `*password*` |
| Uninstall `validate_password` | Kept (lab passwords satisfy the policy) |
| Backup to disk on vm5 → `synchronize` to the controller → `copy` to vm6 | **Streamed** `xtrabackup --stream=xbstream \| ssh vm6 xbstream -x`: one pass, works with controller = source, root-only files |
| Restore always wipes vm6 | **Seed gate**: skipped while vm6 replicates from vm5 (`force_reseed=true` overrides). This makes `full-repl` idempotent |
| `awk '{print $NF}'` for the GTID set | Joins every field after the position (multi-line sets) |
| — | `rm auto.cnf` (fresh `server_uuid`) and `restorecon -R` on the datadir (SELinux enforcing) |
| `CHANGE REPLICATION SOURCE … SOURCE_AUTO_POSITION=1` | + `SOURCE_SSL=1, GET_SOURCE_PUBLIC_KEY=1` (caching_sha2_password needs TLS or the RSA key), retry settings; skipped when already configured |
| Replica writable | `SET PERSIST read_only/super_read_only = ON` on the replica, OFF on the source (a promotion only flips them) |
| `inventory_hostname == 'vm5'/'vm6'` throughout | `repl_source_host` / `repl_replica_host` (default vm5/vm6), so the DR guides can reverse the direction |
| No end-to-end check | `validate.yml` / `POST /deploy/validate`: marker row source → replica, GTID/lag/read-only asserts |
| No remote access for GUI tools | `dba@'192.168.70.%'` (created on the source, replicated) for MySQL Workbench; root stays localhost-only |
| Hand-started uvicorn | `mysql-api.service` + SELinux `bin_t` for the venv + firewalld 8002 |
| Switchover/failover (separate guide) built here too | `topology.yml` (live source detection, split-brain refusal) runs first in site/backup/replication/validate; `switchover`/`failover`/`rejoin`/`repl-status` endpoints. See [`mysql-replication-failover-implementation.md`](mysql-replication-failover-implementation.md) |
| Seed stream only vm5 → vm6 | SSH key **mesh** (each host's devops key on every host), so a reseed also works vm6 → vm5; stream fails loudly (`set -eo pipefail`, `completed OK!`) |
| Sync-rebuild guide: reconnect only, reseed of a role-reversed host "not implemented" | `/sync-rebuild` chooses NONE/A/B/C from GTID arithmetic and replica status, reseeds in either direction, escalates A/B → C. See [`mysql-replication-sync-rebuild-implementation.md`](mysql-replication-sync-rebuild-implementation.md) |
| Rewind/teardown plan: wipe vm6 only, `--initialize-insecure`, passwords on command lines | Both datadirs re-initialised via the RPM first-start path; reset-baseline = uninstall (superset). See [`mysql-rewind-and-teardown-implementation.md`](mysql-rewind-and-teardown-implementation.md) |
| Restore keeps the datadir's config files | Also deletes `mysqld-auto.cnf` (the source's SET PERSIST values) and fences the replica read-only |
| App layer from the plan | Ported from `python-fastapi-oracle-dg`: atomic 409 guard, failed status on rc≠0, masking, `logs/latest?source=ansible`, `ansible-playbook` found beside the venv's python |

## Build journal

### 2026-12-06

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 1 | Assessed VM5/VM6: full clones of an early VM3 (independent disks), hostnames/IPs/`/etc/hosts` correct, CentOS 8.5, 3 GB RAM, 20 GB disk, SELinux enforcing, no MySQL. **Same `machine-id` and SSH host keys as VM3** (and each other). Repos on the dead mirrorlist. Checked the live repos: MySQL 8.4.9/8.4.10/8.4.11 in the 8.4 LTS repo, XtraBackup `percona-xtrabackup-84` 8.4.0-8 in `pxb-84-lts`. | | n/a |
| 2 | User decisions: controller on VM5, MySQL 8.4.10, RAM stays 3 GB. Regenerated machine-id + SSH host keys, vault repos, rebooted both. | ✅ unique ids | n/a |
| 3 | Built `python-fastapi-mysql/` from this guide with the fixes above; 9 tests | | `96229d5` |
| 4 | VM5 controller: git, python39, key → vm6 + itself, clone, venv, ansible.posix, `ansible all -m ping` OK; `mysql-api.service` (SELinux `bin_t`, firewalld 8002), Swagger reachable from Windows | ✅ | `00866ed` |
| 5 | `full-repl` #1: **YAML parse error**: an unquoted `shell:` line containing `root@localhost: ` (`: ` = mapping). `--syntax-check` didn't catch it (it only loads statically included files). Fixed, plus a test that parses every Ansible YAML file. | ❌ → fixed | `8264d2f` |
| 6 | `full-repl` #2: **"No package mysql-community-server-8.4.10 available"**: the 8.4 repo package enables **9.7 LTS** by default and ships the 8.4 repo disabled. Enable exactly the 8.4 server/tools repos. | ❌ → fixed | `89ee1bd` |
| 7 | `full-repl` #3: **success in 180 s** (site 148 s, seed 13 s, replication 2 s, validate 1 s). Verified independently: 8.4.10 both, server_id 1/2 and different UUIDs, **identical `gtid_executed`**, IO/SQL Yes, lag 0, `Source_SSL_Allowed: Yes`, `Auto_Position: 1`, replica `super_read_only=1`, `mysqld` enabled, datadir `mysqld_db_t` | ✅ | n/a |
| 8 | Rerun: 40 s, **seed skipped**; one leftover "changed" (backup dir owner flip-flop, mysql vs root) fixed → `site.yml` `changed=0` on both | ✅ idempotent | `f71f86f` |
| 9 | `dba@'192.168.70.%'` for MySQL Workbench; tested from Windows: both servers over **TLS 1.3**, VM5 writable, VM6 read-only | ✅ | `3158368` |
| 10 | Built switchover / failover / rejoin / repl-status + `topology.yml` (details in the failover guide). The parse-all-YAML test caught a flow-list `that: [x in groups['…']]` before the first run. 18 tests | ✅ | `b56ab0c` |
| 11 | `repl-status` detected vm5 as the source; `failover?target=vm6` with vm5 healthy was **refused** (split-brain guard) | ✅ | n/a |
| 12 | `switchover?target=vm6` (~20 s): vm6 writable, vm5 replica over TLS, lag 0, same GTIDs. `full-repl` afterwards **kept vm6 as the source** (topology). Switched back to vm5 | ✅ | n/a |
| 13 | Drill: 2 markers, `SIGKILL` + `stop` mysqld on vm5, `failover?target=vm6`: 7/7 rows on vm6, last marker included. Restarted vm5 came back **writable**, and `repl-status` refused with split-brain. `rejoin?target=vm5` fenced it and re-pointed it at vm6 | ✅ | n/a |
| 14 | Errant write on vm5, then `rejoin`: **refused** (errant GTID `…:24`). The reseed vm6 → vm5 **silently streamed nothing** (no vm6 → vm5 SSH key; rc 0 because `pipefail` without `-e`); the next assert caught it. `/replication` then re-pointed the diverged vm5 and **reported success**. Fixed: stream fails loudly, SSH key mesh, errant-GTID guard in `replication.yml` (20 tests) | ❌ → fixed | `5a1ad8a` |
| 15 | Reverse reseed worked, **but vm5 came back writable**: `mysqld-auto.cnf` was copied from the promoted vm6. Split-brain refusal on the next step. Fixed: restore removes `mysqld-auto.cnf` and fences the replica (21 tests) | ❌ → fixed | `961686e` |
| 16 | Rejoin vm5, reverse reseed again (stayed read-only), replication, `switchover?target=vm5`, `validate`: vm5 source `0/0`, vm6 `1/1`, 11 rows both, errant row gone, identical GTIDs, TLS, lag 0 | ✅ | n/a |
| 17 | Built `/sync-rebuild?target=[&force_reseed]`: NONE / A start threads / B re-point / C XtraBackup reseed (errant GTIDs, purged-binlog gap, SQL drift, dead datadir, forced), with A/B → C escalation. 25 tests | ✅ | `e3dc47f` |
| 18 | Live T1–T7: NONE (healthy), A (`STOP REPLICA`), C on SQL error 1032 (drift made with `sql_log_bin=0`), C on purged gap (`PURGE BINARY LOGS TO`), C on dead datadir (`mysql.ibd` moved away), B on the old primary after a real failover (started while still down, fenced, no copy), C on errant GTIDs (reverse reseed vm6 → vm5). All verified independently | ✅ | n/a |
| 19 | T8, binlog file deleted from disk so path A fails at run time: **escalation race**. The `rescue` set the flag on vm5 *after* vm6 had already decided "no reseed", so vm6 skipped the stream and **vm5 restored the stale T7 seed** left in `/backup/xtrabackup` (rolled back to old data). Fixed: lockstep probe instead of `rescue`; restore refuses a backup not streamed in this run and empties `backup_dir` afterwards. 27 tests | ❌ → fixed | `630c244` |
| 20 | T8b after the fix: A, then 1236 "Could not open log file", then ESCALATING to C, fresh stream, 29 = 29 rows. Cleaned vm6's binlog index (`PURGE BINARY LOGS TO`), `switchover?target=vm5`, `full-repl` rerun `changed=0`: vm5 source, vm6 replica, 31 = 31 rows, identical GTIDs | ✅ | n/a |

### 2026-12-10

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 21 | User added the two MySQL Workbench 26.10 connections | ✅ | n/a |
| 22 | Built the reverse path: `/teardown` (level 1: both datadirs re-initialised via the RPM first-start path, root re-secured, `RESET BINARY LOGS AND GTIDS`), `/rewind` (teardown + full-repl steps), `/reset-baseline` (level 2: uninstall), `/rewind-plan`. Found while designing: **`topology.yml` would call a fresh/torn-down pair split-brain** (two writable non-replicas), so teardown → full-repl and any build from bare would refuse. A source must now also hold the `repl` account. 34 tests | ✅ | `716269f` |
| 23 | `teardown` ×2 (40 s each): empty GTIDs, new UUIDs, only system schemas and root, `validate_password` back. `full-repl` 100 s (fresh pair, defaults). `rewind` 120 s | ✅ | n/a |
| 24 | `reset-baseline` 40 s: packages/unit/user/3306 gone, API healthy. `percona-release` left `*.repo.bak` files, so the glob was widened; rerun clean | ⚠️ → fixed | (cleanup commit) |
| 25 | **`full-repl` from bare 140 s** (the first bare build since topology detection). Rerun `changed=0`, `dba` TLS 1.3 login to both from Windows | ✅ | n/a |

## Current state snapshot (2026-12-10, after reset-baseline → full-repl)

| Item | VM5 `devops_VM5` 192.168.70.133 | VM6 `devops_VM6` 192.168.70.134 |
|---|---|---|
| Role | controller + **source (primary)** | **replica** |
| MySQL / XtraBackup | 8.4.10 / 8.4.0-8 | 8.4.10 / 8.4.0-8 |
| server_id / read-only | 1 / `read_only=0` | 2 / `super_read_only=1` |
| Replication | — | GTID auto-position from 192.168.70.133, TLS, lag 0 |
| server_uuid | `6d35bf3e…` (fresh install 2026-12-10) | `918005de…` (seeded from vm5) |
| DR + reverse endpoints | `switchover` / `failover` / `rejoin` / `sync-rebuild` / `repl-status` / `teardown` / `rewind` / `reset-baseline` live-tested both directions | |
| Services | `mysqld` enabled, `mysql-api.service` :8002 | `mysqld` enabled |
| SELinux / firewall | enforcing / 3306, 8002 | enforcing / 3306 |
| Config | `/etc/my.cnf.d/lab-replication.cnf`, root creds `/root/.my.cnf` (0600) | same |
| Logs | `/var/log/mysql/mysqld.log`, `…/python-fastapi-mysql/logs/{ansible,app}.log`, `journalctl -u mysql-api` | `/var/log/mysql/mysqld.log` |

## Lessons learned (MySQL-specific; the cross-lab ones are in the Oracle guide)

- **Check a cloned VM's identity first.** A full clone keeps the
  `machine-id` and SSH host keys. Regenerate them before the VM joins
  anything.
- **Repo packages change their defaults.** `mysql84-community-release-el8-3`
  enables **9.7 LTS**, despite the name. Enable the exact repo IDs you want
  and disable the rest, rather than trusting the default. Also disable
  EL8's AppStream `mysql` module.
- **XtraBackup 8.4.0-8 works with MySQL 8.4.10** (`completed OK` on backup,
  prepare and copy-back). Pin MySQL anyway, so the server can't get ahead
  of XtraBackup.
- **Stream the seed** (`--stream=xbstream | ssh … xbstream -x`). It avoids
  disk copies on the source and relaying through a controller, and it works
  when the controller is the source.
- **A restored datadir needs `restorecon` under SELinux**, and `auto.cnf`
  removed for a unique `server_uuid`.
- **8.4 replication needs TLS or the source's RSA key** for the default
  `caching_sha2_password` (`SOURCE_SSL=1`, `GET_SOURCE_PUBLIC_KEY=1`).
- **Gate destructive steps on observed state** (the seed gate). That's what
  made `full-repl` idempotent, where the plan predicted it would be
  destructive.
- **`--syntax-check` doesn't parse `include_role`/`include_tasks` targets.**
  A test that loads every YAML file catches what it misses (an unquoted
  `: ` in a one-line `shell:`).
- **Keep root off command lines:** a root-only `/root/.my.cnf` serves
  `mysql`, `mysqladmin` and XtraBackup.
- **Two tasks that both "own" a path must agree on owner and mode**, or every
  rerun reports changed (the backup dir).
- **Detect the topology; don't trust inventory defaults.** After a switchover,
  "vm5 is the source" is wrong. Every playbook reads the live servers
  (writable and not a replica = source) and refuses on two writable servers.
- **Switchover = lock, then exact GTID wait** (`WAIT_FOR_EXECUTED_GTID_SET` on
  the old source's final set), not `Seconds_Behind_Source=0`. Use `rescue` to
  unlock if the promotion never happened.
- **A failed source comes back writable** (`read_only=0` is persisted). Never
  just start it: `/rejoin` fences it first, then checks for errant GTIDs.
- **`GTID_SUBTRACT(replica, source)` must be empty before *any* re-point.**
  Replication starts fine on diverged data and reports success.
- **`mysqld-auto.cnf` lives in the datadir**, so a physical seed carries the
  source's `SET PERSIST` values (`read_only=OFF`). Delete it with `auto.cnf`.
- **`set -o pipefail` alone doesn't fail a multi-line `shell:`**; the last
  command's exit code wins. Use `set -eo pipefail` and assert on the tool's
  own success line (`completed OK!`).
- **Direction-agnostic code needs direction-agnostic plumbing.** The seed
  stream runs `ssh <replica>` *from the source*, so every host needs a key
  for every other host (key mesh), not just controller → vm6.
- **Let GTID arithmetic choose the repair.** `GTID_SUBTRACT(target, source)`
  finds errant transactions. `GTID_SUBTRACT(source.gtid_purged, target)`
  finds the "source threw away what the target still needs" gap *before*
  replication fails with 1236. Add SQL-thread errors (drift) and "mysqld
  won't start", and the cheapest safe repair follows.
- **Never `rescue` when other hosts depend on the outcome.** Under the
  linear strategy a host running rescue tasks and the other hosts are not
  kept in step. The source read the escalation flag before the target had
  set it. Make the attempt non-fatal, then probe and decide in lockstep.
- **A restore must prove its backup is from this run.** A leftover seed in
  `backup_dir` was restored silently and rolled the replica back. Check that
  the source's stream task succeeded in this run, and empty the directory
  after restoring.
- **Extra-vars beat `include_tasks` vars.** An API parameter named like a
  role variable (`force_reseed`) would override the playbook's own
  `force_reseed: true`. Give it its own name (`rebuild_force_reseed`).
- **MySQL 8.4 removed `SHOW MASTER STATUS`.** Use `SHOW BINARY LOG STATUS`.
  `PURGE BINARY LOGS BEFORE NOW()` can skip a log rotated the same second;
  `PURGE BINARY LOGS TO '<file>'` is exact and also cleans index entries for
  files deleted by hand.
- **A "source" needs evidence, not just writability.** Two writable
  non-replicas is split-brain only if both have *been* sources. A fresh or
  torn-down pair looks identical except for the replication account, so
  topology requires it. Test the reverse path against every guard added for
  the forward path.
- **Reset with the vendor's own first-start path.** Empty the datadir, then
  `systemctl start mysqld`: `mysqld_pre_systemd` initialises it exactly like
  a fresh install (temporary password, `validate_password`). Then
  `RESET BINARY LOGS AND GTIDS`, because the bootstrap `ALTER USER` is
  binlogged.
- **Uninstall leaves things behind.** `percona-release` writes `*.repo.bak`
  files on removal, and the RPM keeps the `mysql` user and group. Verify
  "nothing left" in the playbook itself.
- **Drill with real crashes:** `systemctl kill -s SIGKILL mysqld` then
  `systemctl stop` (otherwise `Restart=on-failure` brings it back), and
  write markers right before the crash to measure data loss.

## Open items / tracker

| # | Item | Status |
|---|---|---|
| 1 | Switchover / failover / rejoin / repl-status (per `mysql-replication-failover-implementation.md`) | ✅ 2026-12-06, drill passed both directions (`b56ab0c`, `5a1ad8a`, `961686e`) |
| 2 | Sync-rebuild per `mysql-replication-sync-rebuild-implementation.md` | ✅ 2026-12-06: `/sync-rebuild?target=` NONE/A/B/C + escalation, 8 live scenarios (`e3dc47f`, `630c244`) |
| 3 | Teardown / rewind / reset-baseline per `mysql-rewind-and-teardown-implementation.md` | ✅ 2026-12-10: both levels, then reset-baseline → full-repl from bare (`716269f`) |
| 4 | MySQL Workbench connections on the Windows host (Workbench 26.10) | ✅ 2026-12-10, added by the user ("VM5 source (primary)", "VM6 source (secondary)"). Names are role-based but roles swap after a switchover: `@@read_only=0` = source |
| 5 | Optional: 4 GB RAM like the other VMs (user chose to keep 3 GB) | — |

## MySQL Workbench (Windows host)

The remote login is **`dba`** (password = `MYSQL_ROOT_PASSWORD` from `.env`),
allowed from `192.168.70.%`, with TLS available.

MySQL Workbench **26.10** has a new home screen, so the old "MySQL
Connections ⊕" tile is gone. Workbench ships no connections of its own, so
add them once:
1. On the home screen, click **+** next to **Database Connections**.
2. Fill in:
   - **Caption** `VM5 (192.168.70.133)`
   - **Host** `192.168.70.133`
   - **Port** `3306`
   - **User** `dba`

   Enter the password when asked, optionally storing it. Then Test
   Connection → Save.
3. Do the same for `VM6 (192.168.70.134)`.

Don't name the connections "source" and "replica": the roles swap with
`/switchover`. The writable one (`SELECT @@read_only` = 0) is the source.

Server → **Server Status** shows the version and buffer pool. On VM6, run
`SHOW REPLICA STATUS` in a query tab. VM6 is `super_read_only`, so writes
there fail by design.

## Logs to tail

| Log | Host | Command (as devops) | What for |
|---|---|---|---|
| MySQL error log | VM5 / VM6 | `sudo tail -F /var/log/mysql/mysqld.log` | startup, replica I/O/SQL thread start/stop and errors, TLS |
| Ansible run log | VM5 | `tail -F ~/devops/my-devops-project/python-fastapi-mysql/logs/ansible.log` | every playbook run (both hosts) |
| API events | VM5 | `…/python-fastapi-mysql/logs/app.log`, `sudo journalctl -u mysql-api -f` | task running/succeeded/failed, HTTP access |
| XtraBackup (last seed) | VM5 | `sudo cat /tmp/xtrabackup_backup.log` | backup side of the stream (`completed OK!`) |
| First-install log | VM5 / VM6 | `sudo cat /var/log/mysqld.log` | the packaged log, holding the temporary root password line (before the log moved) |
| OS / SELinux | VM5 / VM6 | `sudo tail -F /var/log/messages`, `sudo ausearch -m AVC -ts recent` | denials if a label is wrong |
