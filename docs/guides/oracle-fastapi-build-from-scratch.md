# Building the Oracle 19c Data Guard FastAPI + Ansible Service From Scratch

> A from-zero build of `python-fastapi-oracle-dg/`, a service that mirrors the
> shape of the working MSSQL service
> ([`mssql-fastapi-build-from-scratch.md`](mssql-fastapi-build-from-scratch.md)):
> FastAPI driving its own embedded Ansible tree, this time installing Oracle
> 19c on two VMs, creating a primary database, duplicating it to a physical
> standby, and wiring the pair into a Data Guard configuration managed by the
> broker (`dgmgrl`). It follows the phases laid out in
> [`oracle-19c-dataguard-design.md`](oracle-19c-dataguard-design.md).
>
> **Status (2026-12-04): built and healthy.** The code below is real; it lives in
> `python-fastapi-oracle-dg/` and every listing in Parts 3–5 is that code.
> The full pipeline (`prep` → `install` → `standby` → `dataguard`) ran on
> `devops_VM3`/`devops_VM4` between 2026-11-29 and 2026-12-03. The broker
> reports `SUCCESS` with zero transport/apply lag. 21 bugs were found and
> fixed on the way. Role transitions (switchover both ways, failover with a
> split-brain guard, reinstate) were added and tested 2026-12-04, including a
> forced-failover drill with zero data loss, and OS auto-start after reboot. See [Build journal](#build-journal-chronological-with-commits),
> [Lessons learned](#lessons-learned) and [Open items](#open-items--tracker)
> at the end for the full history and what's next.

## What you're building

```
curl -> FastAPI (uvicorn on VM3) -> AnsibleRunner (subprocess) -> ansible-playbook -> vm3 (local) + vm4 (SSH)
```

One FastAPI process on **`devops_VM3` itself**. The code is pushed from the
workstation to GitLab (mirrored to GitHub), cloned onto VM3, and run from
there. VM3 is therefore both the Ansible controller and the Data Guard
primary: the inventory gives `vm3` `ansible_connection=local`, and only
`vm4` is reached over SSH. That's the same "controller doubles as a target"
shape as VM1 in the MSSQL build. The original plan reused VM1 as a
controller-only box. That was dropped so the Oracle lab only needs the two
Oracle VMs powered on.

`python-fastapi-oracle-dg/` sits alongside `python-fastapi-mssql/` in the
same repo. It's a new, independent project that doesn't touch
`python-fastapi-mssql/` or `ansible-mssql-deploy/`. It listens on port `8001`,
so it can run beside the MSSQL service's `8000` if you ever run both on the
same host.

## Prerequisites & lab topology

| VM | Role | Hostname | IP | Sizing (minimum-resource lab) |
|---|---|---|---|---|
| Oracle VM 3 | Ansible/FastAPI controller **and** DG primary | `devops_VM3` | `192.168.70.131` | 2 vCPU, 4 GB RAM, 20 GB OS disk + **40 GB `/u01` disk** |
| Oracle VM 4 | DG physical standby | `devops_VM4` | `192.168.70.132` | 2 vCPU, 4 GB RAM, 20 GB OS disk + **40 GB `/u01` disk** |

- **OS:** CentOS Linux 8.5.2111. It's end-of-life: `mirrorlist.centos.org`
  no longer resolves, so every `dnf` call fails with *"Cannot prepare
  internal mirrorlist"* until the repos point at `vault.centos.org`.
  `prep.yml` does that automatically. To bootstrap the controller by hand
  before Ansible exists (Part 6), run:
  ```bash
  sudo sed -i -e 's|^mirrorlist=|#mirrorlist=|' \
              -e 's|^#\?baseurl=http://mirror.centos.org|baseurl=https://vault.centos.org|' \
              /etc/yum.repos.d/CentOS-Linux-*.repo
  sudo dnf clean all && sudo dnf makecache
  ```
- **Users:** `devops` with passwordless sudo on both VMs. VM3's own key
  (`~devops/.ssh/id_rsa`) must be authorized on VM4 (Part 1).
- **Sizing: deliberately minimal, for learning.** Oracle's guide asks for
  8 GB+ RAM. This lab runs on **4 GB per VM** with `db_total_memory_mb: 1536`
  (SGA+PGA) for `dbca`. `prep.yml` adds a 2 GB swapfile on `/u01`, giving
  4 GB swap in total, about equal to RAM, which is the preinstall
  check's expectation. The OS disk has only about 13 GB free, which isn't
  enough: the RPM unpacks about 7 GB, the staged RPM is 2.7 GB, and the
  database plus FRA need more. So each VM gets a dedicated 40 GB disk at `/u01`.
  - *How the VMs were resized (2026-11-29):* the VMware GUI threw errors on
    resizing because both VMs ran from a snapshot child disk
    (`devops_VM3-000001.vmdk`) with `snapshot.needConsolidate = "TRUE"` in
    the `.vmsd` and an empty snapshot list. A half-finished snapshot delete
    leaves a disk that VMware refuses to expand. Instead of expanding it,
    a **new** disk was added with the VMs powered off:
    ```powershell
    # per VM (backup the .vmx first)
    & "C:\Program Files (x86)\VMware\VMware Workstation\vmware-vdiskmanager.exe" `
        -c -s 40GB -a lsilogic -t 1 "D:\VMware VMs\devops_VM3\devops_VM3-u01.vmdk"
    # then in devops_VM3.vmx:
    #   memsize = "4096"
    #   nvme0:1.fileName = "devops_VM3-u01.vmdk"
    #   nvme0:1.present = "TRUE"
    ```
    In the guest, the disk was formatted and mounted by label:
    `parted -s /dev/nvme0n2 mklabel gpt mkpart u01 xfs 1MiB 100%`,
    `mkfs.xfs -L u01 /dev/nvme0n2p1`, and
    `LABEL=u01 /u01 xfs defaults 0 0` in `/etc/fstab`. (`prep.yml` asserts `/u01`
    is mounted but doesn't partition disks.) Consolidating the pending
    snapshot in the GUI (*VM → Snapshot → Snapshot Manager*, or consolidate)
    is still worth doing at some point, but this build doesn't need it.
- **Oracle installation media: the RPM, not the zip.** The build uses
  `oracle-database-ee-19c-1.0-1.x86_64.rpm` (2.7 GB, from Oracle Software
  Delivery Cloud / oracle.com; it needs an Oracle account, so the download
  can't be scripted). The original plan used `LINUX.X64_193000_db_home.zip`
  with `runInstaller`. The RPM was chosen because it was already downloaded,
  and because it removes the response file, `orainstRoot.sh` and `root.sh`.
  Consequences:
  1. The RPM requires `oracle-database-preinstall-19c`, which `prep.yml`
     installs straight from `yum.oracle.com`. It creates the `oracle` user,
     the `oinstall/dba/oper/backupdba/dgdba/kmdba/racdba` groups, sysctl
     settings and limits.
  2. The RPM is **not relocatable**. It always installs to
     `ORACLE_BASE=/opt/oracle`, `ORACLE_HOME=/opt/oracle/product/19c/dbhome_1`
     and inventory `/opt/oracle/oraInventory`. `prep.yml` bind-mounts
     `/u01/oracle` onto `/opt/oracle` first, so the software and datafiles
     physically live on the 40 GB disk.
  3. Staging: put the RPM either directly at `/u01/stage/` on each VM (what
     was done here: uploaded from the workstation over SFTP in about a minute)
     or in `python-fastapi-oracle-dg/software/` on the controller.
     `install_software.yml` uses a host-staged copy if one exists, and
     otherwise relays it from the controller.
  4. Base 19.3 predates EL8, so `CV_ASSUME_DISTID=OL7` is set for `dbca` and
     in the `oracle` user's profile.

## Part 1 — Verify SSH access

On **VM3**, as `devops`, create a key and authorize it on VM4. Do this once.
VM3 talks to itself through `ansible_connection=local`, so it doesn't need
its own key:

```bash
[ -f ~/.ssh/id_rsa ] || ssh-keygen -q -t rsa -b 4096 -N '' -f ~/.ssh/id_rsa
ssh-copy-id devops@192.168.70.132           # password once
ssh -o BatchMode=yes devops@192.168.70.132 'hostname && sudo -n true && echo SUDO_OK'
```

This should print `devops_VM4` and `SUDO_OK`. After Part 6, `ansible all -m
ping -o` should return `pong` for both `vm3` and `vm4`.

## Part 2 — Project skeleton

The project is already in the repo. On VM3:

```bash
mkdir -p ~/devops && cd ~/devops
git clone https://github.com/Mozahid84/my-devops-project.git   # GitHub mirror is public; GitLab needs credentials
cd my-devops-project/python-fastapi-oracle-dg
mkdir -p logs software backups/oracle_dg_relay   # gitignored, so a fresh clone doesn't have them
```

Layout:

```
python-fastapi-oracle-dg/
├── ansible.cfg                 # inventory, roles_path, collections_path, log_path
├── .env.example                # copy to .env
├── requirements.txt
├── ansible/
│   ├── requirements.yml        # ansible.posix (<2.0 for ansible-core 2.13)
│   ├── inventory/hosts.ini
│   ├── playbooks/{prep,site,standby,dataguard,validate}.yml
│   └── roles/oracle_dg/{defaults,handlers,tasks,templates}
├── app/                        # FastAPI (config, deployer, ansible_runner, routes/)
├── tests/test_api.py
├── software/                   # optional controller-side RPM (gitignored)
├── backups/oracle_dg_relay/    # password-file relay vm3 -> controller -> vm4
└── logs/                       # ansible.log, app.log
```

`templates/` holds the Jinja2 files. The MSSQL role never needed templates
because `sqlcmd -Q "..."` inlines everything. Oracle wants real
`listener.ora`, `tnsnames.ora` and init files on disk. With the RPM there's
no `db_install.rsp`.

---

## Part 3 — The Ansible role: `ansible/roles/oracle_dg/`

### `defaults/main.yml`

```yaml
---
# Default variables for embedded Oracle Data Guard role
#
# Install method: Oracle's 19c RPM (oracle-database-ee-19c-1.0-1.x86_64.rpm),
# NOT the LINUX.X64_193000_db_home.zip + runInstaller path. The RPM is not
# relocatable -- it always installs under /opt/oracle -- so prep.yml bind-mounts
# /u01/oracle (the dedicated 40 GB data disk) onto /opt/oracle first, keeping
# software + datafiles off the small root filesystem.

oracle_version: "19.3.0.0.0"
oracle_rpm_name: "oracle-database-ee-19c-1.0-1.x86_64.rpm"
oracle_rpm_package: "oracle-database-ee-19c"
oracle_preinstall_rpm_url: "https://yum.oracle.com/repo/OracleLinux/OL8/appstream/x86_64/getPackage/oracle-database-preinstall-19c-1.0-2.el8.x86_64.rpm"
local_software_dir: "./software"          # controller-side; deployer passes an absolute path
oracle_stage_dir: "/u01/stage"

u01_mount: "/u01"
oracle_bind_source: "/u01/oracle"          # physical location of everything under /opt/oracle
oracle_swapfile: "/u01/swapfile"           # extra swap so total swap >= RAM (Oracle prereq)
oracle_swapfile_mb: 2048

oracle_user: "oracle"
oracle_group: "oinstall"
oracle_extra_groups:                       # all created by oracle-database-preinstall-19c
  - dba
  - oper
  - backupdba
  - dgdba
  - kmdba
  - racdba
oracle_base: "/opt/oracle"                 # fixed by the RPM
oracle_home: "/opt/oracle/product/19c/dbhome_1"   # fixed by the RPM
oracle_inventory_dir: "/opt/oracle/oraInventory"  # fixed by the RPM

db_name: "orcl"
primary_db_unique_name: "orcl_p"
standby_db_unique_name: "orcl_s"
oracle_sid: "orcl"
oracle_pdb_name: "orclpdb1"
listener_name: "LISTENER"
listener_port: 1521

oracle_pwd: "OracleStr0ng!Passw0rd"          # SYS/SYSTEM password, also DG broker password
oracle_os_password: "{{ oracle_pwd }}"       # Linux password of the oracle OS user (lab: same value)
character_set: "AL32UTF8"
db_storage_type: "FS"                          # filesystem storage, not ASM -- simplest for a 2-node lab
db_data_dir: "/opt/oracle/oradata"
db_fra_dir: "/opt/oracle/fast_recovery_area"
db_fra_size_mb: 10240                           # 40 GB disk: ~7 GB software + ~4 GB DB + FRA
redo_log_size_mb: 200
db_total_memory_mb: 1536                        # SGA+PGA; minimum-resource lab on 4 GB VMs
standby_redo_log_count: 4                       # primary's own log count + 1, standard DG sizing rule

dg_config_name: "orcl_dg"
standby_host: "vm4"                              # host the standby is built on (sync_rebuild.yml overrides it)
rw_service_name: "{{ db_name }}_rw"                 # CDB service that runs only on the current primary (rw_service.yml)
pdb_rw_service_name: "{{ oracle_pdb_name }}_rw"     # same, inside the PDB
dg_protection_mode: "MaxPerformance"            # async, no dedicated network -- see design doc
local_cert_relay_dir: "./backups/oracle_dg_relay"   # password file + tnsnames relay, same pattern as MSSQL AG certs

# OS auto-start (autostart.yml)
api_host: "vm3"                                  # controller host that runs the FastAPI service
api_port: 8001
api_user: "devops"
api_project_dir: "/home/devops/devops/my-devops-project/python-fastapi-oracle-dg"
manage_api_service: false                        # true only from playbooks/autostart.yml (CLI); never via the API itself

# Extra packages on top of what oracle-database-preinstall-19c pulls in.
oracle_required_packages:
  - unzip
  - zip
  - net-tools
  - sysstat
  - policycoreutils-python-utils
```

`db_storage_type: FS` keeps this lab on plain filesystem storage rather than
ASM — matches the design doc's "keep it simple for clarity" choice and means
no extra ASM instance/diskgroup setup on either VM. `dg_protection_mode:
MaxPerformance` is async redo shipping — the only mode that doesn't require
`SYNC` transport and doesn't stall primary commits if the standby or network
blips, appropriate for a lab with a single network path between VM3 and VM4.

### `tasks/prep.yml`

```yaml
---
# OS-level prep for the RPM-based Oracle 19c install. Runs on both vm3 and vm4.
#
# oracle-database-preinstall-19c does the heavy lifting the zip-based design
# did by hand (oracle user, oinstall/dba/oper/backupdba/dgdba/kmdba/racdba
# groups, sysctl kernel params, /etc/security/limits.d) -- so this file only
# adds what the preinstall RPM doesn't: storage layout, swap, name resolution,
# THP, firewall and SELinux.

# CentOS 8 is EOL: mirrorlist.centos.org no longer resolves, so every dnf
# call fails with "Cannot prepare internal mirrorlist". Point the stock repos
# at vault.centos.org (8.5.2111 is the final release there).
- name: Repoint EOL CentOS 8 repos at vault.centos.org
  shell: |
    set -e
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
  tags: [prep, packages]

- name: Assert the dedicated /u01 data disk is mounted
  command: findmnt -n {{ u01_mount }}
  changed_when: false
  register: u01_mounted
  failed_when: u01_mounted.rc != 0
  tags: [prep, storage]

# No mode/owner here: once bind-mounted, /u01/oracle and /opt/oracle are the
# same inode, and the oracle-ownership task further down would fight a mode
# set here on every rerun (both showed "changed" on a second run).
- name: Create the physical Oracle directory on /u01 and the /opt/oracle mount point
  file:
    path: "{{ item }}"
    state: directory
  loop:
    - "{{ oracle_bind_source }}"
    - "{{ oracle_base }}"
  tags: [prep, storage]

# The Oracle RPM is not relocatable (always /opt/oracle) and the root FS on
# these VMs is only ~18 GB, so put /opt/oracle physically on the 40 GB /u01
# disk via a bind mount. x-systemd.requires-mounts-for orders it after /u01.
- name: Bind-mount /u01/oracle onto /opt/oracle (persistent)
  mount:
    src: "{{ oracle_bind_source }}"
    path: "{{ oracle_base }}"
    fstype: none
    opts: "bind,x-systemd.requires-mounts-for={{ u01_mount }}"
    state: mounted
  tags: [prep, storage]

- name: Check for the extra swapfile
  stat:
    path: "{{ oracle_swapfile }}"
  register: swapfile_stat
  tags: [prep, swap]

- name: Create the extra swapfile (Oracle wants swap >= RAM on small hosts)
  shell: |
    set -e
    dd if=/dev/zero of={{ oracle_swapfile }} bs=1M count={{ oracle_swapfile_mb }} status=none
    chmod 600 {{ oracle_swapfile }}
    mkswap {{ oracle_swapfile }}
  when: not swapfile_stat.stat.exists
  tags: [prep, swap]

- name: Register the swapfile in fstab
  mount:
    src: "{{ oracle_swapfile }}"
    path: none
    fstype: swap
    opts: sw
    state: present
  tags: [prep, swap]

- name: Enable the swapfile now
  shell: swapon --show=NAME --noheadings | grep -qx '{{ oracle_swapfile }}' || swapon {{ oracle_swapfile }}
  changed_when: false
  tags: [prep, swap]

- name: Make both Data Guard hosts resolvable by name on each other
  lineinfile:
    path: /etc/hosts
    regexp: '^{{ hostvars[item].ansible_host | regex_escape }}\s'
    line: "{{ hostvars[item].ansible_host }} {{ hostvars[item].vmware_name }}"
  loop: "{{ groups['oracle_servers'] }}"
  tags: [prep, network]

- name: Install the Oracle 19c preinstall RPM (user, groups, sysctl, limits, deps)
  dnf:
    name: "{{ oracle_preinstall_rpm_url }}"
    state: present
    disable_gpg_check: yes
  tags: [prep, packages]

- name: Install extra OS packages
  dnf:
    name: "{{ oracle_required_packages }}"
    state: present
  tags: [prep, packages]

- name: Ensure the oracle user is in every OS group the role expects
  user:
    name: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    groups: "{{ oracle_extra_groups | join(',') }}"
    append: yes
  tags: [prep, users]

# The preinstall RPM creates the oracle user before this runs, so the original
# "update_password: on_create" never set a password: the account was found
# locked ("!!") on 2026-12-03. "always" fixed that but would also overwrite a
# password set by hand on every rerun (rewind runs prep.yml again). So: set it
# only while the account has NO usable password (passwd -S: LK = locked,
# NP = none), and leave a manually set password (PS) alone.
- name: Check the oracle user's password status
  command: passwd -S {{ oracle_user }}
  register: oracle_pw_status
  changed_when: false
  tags: [prep, users]

- name: Set the oracle user's password only if it has none yet (lab convenience for su - oracle)
  user:
    name: "{{ oracle_user }}"
    password: "{{ oracle_os_password | password_hash('sha512', 'oracledglab') }}"
    update_password: always
  when: oracle_pw_status.stdout.split()[1] in ['LK', 'NP', 'L']
  tags: [prep, users]

- name: Hand /opt/oracle (bind mount) and the stage dir to the oracle user
  file:
    path: "{{ item }}"
    state: directory
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0775'
  loop:
    - "{{ oracle_base }}"
    - "{{ oracle_stage_dir }}"
  tags: [prep, directories]

# The original design rewrote GRUB_CMDLINE_LINUX with a hardcoded value,
# which would drop whatever root=/resume=/rd.lvm args the host already boots
# with. grubby appends the one argument to every installed kernel instead.
- name: Check whether transparent_hugepage=never is already on the kernel cmdline config
  shell: grubby --info=ALL | grep -q 'transparent_hugepage=never'
  register: thp_configured
  failed_when: false
  changed_when: false
  tags: [prep, kernel]

- name: Disable transparent huge pages at boot (grubby)
  command: grubby --update-kernel=ALL --args=transparent_hugepage=never
  when: thp_configured.rc != 0
  tags: [prep, kernel]

- name: Disable transparent huge pages for the running kernel too
  shell: |
    for f in enabled defrag; do
      echo never > /sys/kernel/mm/transparent_hugepage/$f
    done
  changed_when: false
  tags: [prep, kernel]

- name: Check firewalld status
  command: systemctl is-active firewalld
  register: firewalld_status
  failed_when: false
  changed_when: false
  tags: [prep, firewall]

- name: Open Oracle listener port in firewalld
  firewalld:
    port: "{{ listener_port }}/tcp"
    permanent: yes
    immediate: yes
    state: enabled
  when: firewalld_status.stdout | trim == 'active'
  tags: [prep, firewall]

- name: Set SELinux to permissive (lab simplification, matches design doc's "keep it simple" choice)
  selinux:
    policy: targeted
    state: permissive
  tags: [prep, selinux]
```

There are no hand-written sysctl or `pam_limits` tasks any more. The
original plan set Oracle's documented 19c kernel and limit minimums itself,
on the assumption that the preinstall RPM wouldn't install on a non-Oracle
Linux. In practice, the OL8 build of `oracle-database-preinstall-19c`
installs cleanly on CentOS 8.5 straight from `yum.oracle.com`. It pulls its
dependencies from the CentOS vault repos and writes
`/etc/sysctl.d/99-oracle-database-preinstall-19c-sysctl.conf` and
`/etc/security/limits.d/oracle-database-preinstall-19c.conf` itself. The
Oracle EE RPM also declares it as a dependency, so it has to be there
anyway. SELinux
`permissive` (rather than `disabled`) is deliberately the lighter-touch
choice — it logs denials without blocking, which is enough to keep a lab
install from failing without turning SELinux off at the boot-loader level.

---
### `tasks/install_software.yml`

```yaml
---
# Stage + install the Oracle 19c EE RPM. Runs on both vm3 and vm4.
#
# Replaces the zip design's stage_software.yml + runInstaller/orainstRoot.sh/
# root.sh steps: the RPM's own %post scriptlets lay down ORACLE_HOME and
# register the inventory, so there is no response file and no root script.
#
# Staging: if the RPM is already at {{ oracle_stage_dir }} on a host (e.g.
# scp'd there directly), it is used as-is; otherwise it's relayed from the
# controller's {{ local_software_dir }} -- the same controller-relay pattern
# the MSSQL build uses for backup stripes and AG certificates.

- name: Check whether the Oracle RPM is already installed
  command: rpm -q {{ oracle_rpm_package }}
  register: oracle_rpm_installed
  failed_when: false
  changed_when: false
  tags: [install, software]

- name: Check whether the RPM is already staged on this host
  stat:
    path: "{{ oracle_stage_dir }}/{{ oracle_rpm_name }}"
    get_checksum: false
  register: remote_rpm_stat
  when: oracle_rpm_installed.rc != 0
  tags: [install, software, stage]

- name: Check the controller has the RPM when a host still needs it
  stat:
    path: "{{ local_software_dir }}/{{ oracle_rpm_name }}"
    get_checksum: false
  delegate_to: localhost
  become: false
  register: local_rpm_stat
  when: oracle_rpm_installed.rc != 0 and not remote_rpm_stat.stat.exists
  tags: [install, software, stage]

- name: Fail early with a clear message if the RPM isn't anywhere
  assert:
    that:
      - local_rpm_stat.stat.exists
    fail_msg: >-
      {{ oracle_rpm_name }} is neither staged at {{ oracle_stage_dir }} on
      {{ inventory_hostname }} nor present at {{ local_software_dir }} on the
      controller. Download it from Oracle (needs an Oracle account) and put it
      in one of those places first.
  when: oracle_rpm_installed.rc != 0 and not remote_rpm_stat.stat.exists
  tags: [install, software, stage]

- name: Relay the RPM from the controller to this host (2.7 GB, slow)
  copy:
    src: "{{ local_software_dir }}/{{ oracle_rpm_name }}"
    dest: "{{ oracle_stage_dir }}/{{ oracle_rpm_name }}"
    mode: '0644'
  when: oracle_rpm_installed.rc != 0 and not remote_rpm_stat.stat.exists
  tags: [install, software, stage]

- name: Install the Oracle 19c EE RPM (takes several minutes)
  dnf:
    name: "{{ oracle_stage_dir }}/{{ oracle_rpm_name }}"
    state: present
    disable_gpg_check: yes
  when: oracle_rpm_installed.rc != 0
  tags: [install, software]

- name: Verify sqlplus is present after install
  stat:
    path: "{{ oracle_home }}/bin/sqlplus"
  register: sqlplus_check
  tags: [install, verify]

- name: Assert install succeeded
  assert:
    that:
      - sqlplus_check.stat.exists
    fail_msg: "{{ oracle_home }}/bin/sqlplus not found -- the RPM install did not complete successfully."
  tags: [install, verify]

# CV_ASSUME_DISTID: base 19.3 predates EL8 and its prereq checks (dbca/netca)
# can refuse an unknown distro; telling it OL7.8 is Oracle's documented workaround.
- name: Set oracle user's shell environment (.bash_profile)
  blockinfile:
    path: "/home/{{ oracle_user }}/.bash_profile"
    marker: "# {mark} ANSIBLE MANAGED BLOCK - oracle env"
    block: |
      export ORACLE_BASE={{ oracle_base }}
      export ORACLE_HOME={{ oracle_home }}
      export ORACLE_SID={{ oracle_sid }}
      export PATH=$ORACLE_HOME/bin:$PATH
      export LD_LIBRARY_PATH=$ORACLE_HOME/lib:$LD_LIBRARY_PATH
      export CV_ASSUME_DISTID=OL7
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
  tags: [install, env]
```

There's no `runInstaller`, response file, `orainstRoot.sh` or `root.sh`
here. The RPM's own scriptlets lay down `ORACLE_HOME` and register the
central inventory, so "is it installed?" is just `rpm -q
oracle-database-ee-19c`. The staging logic uses a copy already at
`/u01/stage/` on the host if there is one (the fast path used on
2026-11-29: SFTP straight from the workstation, about 40–70 s per VM over
the VMware NAT). Otherwise it relays from the controller's `software/`
directory. Live result: the RPM install took a few minutes per host and left
`/u01` at 12 GB used out of 40.

### `templates/listener.ora.j2`

```ini
LISTENER =
  (DESCRIPTION_LIST =
    (DESCRIPTION =
      (ADDRESS = (PROTOCOL = TCP)(HOST = {{ ansible_host }})(PORT = {{ listener_port }}))
      (ADDRESS = (PROTOCOL = IPC)(KEY = EXTPROC1))
    )
  )

SID_LIST_LISTENER =
  (SID_LIST =
    (SID_DESC =
      (GLOBAL_DBNAME = {{ db_unique_name }}_DGMGRL)
      (SID_NAME = {{ oracle_sid }})
      (ORACLE_HOME = {{ oracle_home }})
    )
    (SID_DESC =
      (GLOBAL_DBNAME = {{ db_unique_name }})
      (SID_NAME = {{ oracle_sid }})
      (ORACLE_HOME = {{ oracle_home }})
    )
  )

ADR_BASE_LISTENER = {{ oracle_base }}
```

The static `SID_LIST_LISTENER` entry with a `_DGMGRL` global name is
required on **both** hosts, before either instance is even up — the broker
needs to be able to reach an instance for role transitions (switchover/
failover) via a static service registration, not the dynamic one PMON
registers once the database is open. `db_unique_name` here is a per-host var
set in inventory (`orcl_p` on vm3, `orcl_s` on vm4), not the shared `db_name`.

### `templates/tnsnames.ora.j2`

```ini
{{ primary_db_unique_name | upper }} =
  (DESCRIPTION =
    (ADDRESS = (PROTOCOL = TCP)(HOST = {{ hostvars['vm3'].ansible_host }})(PORT = {{ listener_port }}))
    (CONNECT_DATA =
      (SERVER = DEDICATED)
      (SERVICE_NAME = {{ primary_db_unique_name }})
      (UR = A)
    )
  )

{{ standby_db_unique_name | upper }} =
  (DESCRIPTION =
    (ADDRESS = (PROTOCOL = TCP)(HOST = {{ hostvars['vm4'].ansible_host }})(PORT = {{ listener_port }}))
    (CONNECT_DATA =
      (SERVER = DEDICATED)
      (SERVICE_NAME = {{ standby_db_unique_name }})
      (UR = A)
    )
  )

# Follows the primary: lists both hosts, but the {{ rw_service_name }} service only
# runs on whichever database is currently PRIMARY (rw_service.yml).
{{ rw_service_name | upper }} =
  (DESCRIPTION =
    (CONNECT_TIMEOUT = 5)(TRANSPORT_CONNECT_TIMEOUT = 3)(RETRY_COUNT = 2)
    (FAILOVER = on)
    (ADDRESS_LIST =
      (ADDRESS = (PROTOCOL = TCP)(HOST = {{ hostvars['vm3'].ansible_host }})(PORT = {{ listener_port }}))
      (ADDRESS = (PROTOCOL = TCP)(HOST = {{ hostvars['vm4'].ansible_host }})(PORT = {{ listener_port }}))
    )
    (CONNECT_DATA = (SERVER = DEDICATED)(SERVICE_NAME = {{ rw_service_name }}))
  )

# local_listener alias. dbca sets local_listener=LISTENER_{{ oracle_sid | upper }} and
# RMAN DUPLICATE ... SPFILE copies that to the standby, so the alias must exist on
# EVERY host, pointing at that host's OWN listener. dbca only appended it to vm3's
# file, so vm4 never registered dynamically (found 2026-12-04: orcl_rw unreachable
# on vm4 after a switchover; only the static _DGMGRL/db_unique_name entries worked).
LISTENER_{{ oracle_sid | upper }} =
  (ADDRESS = (PROTOCOL = TCP)(HOST = {{ ansible_host }})(PORT = {{ listener_port }}))
```

`(UR = A)` ("unrestricted") lets the broker and redo transport connect
through the static listener entry even before/during a role transition,
when the normal service might be down. Both TNS aliases are rendered
identically onto **both** vm3 and vm4 — each host needs to resolve both
names, since the standby ships redo *to* itself being reachable from the
primary, and the broker on either side needs to reach the other for
`dgmgrl` commands regardless of which one is currently primary.

### `tasks/listener.yml`

```yaml
---
# Configure and start the TNS listener. Runs on both vm3 and vm4.

- name: Ensure network/admin directory exists
  file:
    path: "{{ oracle_home }}/network/admin"
    state: directory
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0755'
  tags:
    - listener

- name: Render listener.ora
  template:
    src: listener.ora.j2
    dest: "{{ oracle_home }}/network/admin/listener.ora"
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0644'
  vars:
    db_unique_name: "{{ (inventory_hostname == 'vm3') | ternary(primary_db_unique_name, standby_db_unique_name) }}"
  notify: restart oracle listener
  tags:
    - listener

- name: Render tnsnames.ora
  template:
    src: tnsnames.ora.j2
    dest: "{{ oracle_home }}/network/admin/tnsnames.ora"
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0644'
  tags:
    - listener

- name: Flush handlers to apply listener config
  meta: flush_handlers
  tags:
    - listener

- name: Check listener status
  become: yes
  become_user: "{{ oracle_user }}"
  shell: "{{ oracle_home }}/bin/lsnrctl status {{ listener_name }}"
  # lsnrctl needs ORACLE_HOME in its environment (become_user does not load
  # .bash_profile): without it, it can't find its message files or tnslsnr --
  # "Message 1070 not found ... TNS-12545 ... Linux Error: 2" on the first live run.
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
  register: lsnrctl_status
  failed_when: false
  changed_when: false
  tags:
    - listener
    - verify

- name: Start listener if not already running
  become: yes
  become_user: "{{ oracle_user }}"
  shell: "{{ oracle_home }}/bin/lsnrctl start {{ listener_name }}"
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
  when: "'STATUS of the LISTENER' not in lsnrctl_status.stdout"
  tags:
    - listener

# Make the instance (re)register its dynamic services (orcl_rw, PDB services,
# ...) with the local listener now. Re-setting local_listener to the same alias
# forces the instance to re-resolve it: a running instance keeps a failed
# lookup until then (vm4 only registered after this, 2026-12-04).
# Harmless when the instance is down (rc ignored).
- name: Force dynamic service registration with the listener
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    ALTER SYSTEM SET local_listener='LISTENER_{{ oracle_sid | upper }}' SCOPE=MEMORY;
    ALTER SYSTEM REGISTER;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
  failed_when: false
  changed_when: false
  tags:
    - listener
```

### `handlers/main.yml`

```yaml
---
# Oracle Data Guard role handlers

- name: restart oracle listener
  become: yes
  become_user: "{{ oracle_user }}"
  shell: "{{ oracle_home }}/bin/lsnrctl restart {{ listener_name }}"
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
  failed_when: false
```

---
### `tasks/primary_db.yml` (vm3 only)

```yaml
---
# Create the primary database with dbca (silent), then prepare it for
# Data Guard: FORCE LOGGING, ARCHIVELOG, standby redo logs, transport params.
#
# Minimum-resource lab sizing: CDB + 1 PDB, {{ db_total_memory_mb }} MB total
# SGA+PGA, OMF filesystem storage under {{ db_data_dir }} (which is physically
# on the /u01 data disk via the /opt/oracle bind mount from prep.yml).

- name: Check whether the primary database already exists
  stat:
    path: "{{ oracle_home }}/dbs/spfile{{ oracle_sid }}.ora"
  when: inventory_hostname == 'vm3'
  register: spfile_stat
  tags:
    - primary_db

# -useOMF true: datafiles/redo/controlfiles land under
# {{ db_data_dir }}/<DB_UNIQUE_NAME>/... with Oracle-generated names, so the
# standby's RMAN duplicate (db_create_file_dest inherited via SPFILE) creates
# its own files under .../ORCL_S/ with no DB_FILE_NAME_CONVERT mapping needed.
# (The original design had no -useOMF and a hard-coded .../orcl/ path for the
# standby redo logs that dbca never creates -- WHENEVER SQLERROR CONTINUE hid it.)
# -archiveLogMode was dropped: it isn't a dbca 19c flag; -enableArchive is.
# -J-Doracle.assistants.dbca.validate.ConfigurationParams=false skips dbca's
# free-memory probe, which fails with [FATAL] [DBT-50000] "Unable to check for
# available memory" on these 4 GB VMs when free RAM is low (seen live on
# 2026-11-29). SGA+PGA size is still fixed by -totalMemory below.
- name: Run dbca to create the primary database (silent)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/dbca -silent -createDatabase \
      -J-Doracle.assistants.dbca.validate.ConfigurationParams=false \
      -templateName General_Purpose.dbc \
      -gdbname {{ db_name }} -sid {{ oracle_sid }} \
      -dbUniqueName {{ primary_db_unique_name }} \
      -createAsContainerDatabase true -numberOfPDBs 1 -pdbName {{ oracle_pdb_name }} -pdbAdminPassword '{{ oracle_pwd }}' \
      -sysPassword '{{ oracle_pwd }}' -systemPassword '{{ oracle_pwd }}' \
      -characterSet {{ character_set }} \
      -databaseType MULTIPURPOSE \
      -automaticMemoryManagement false \
      -totalMemory {{ db_total_memory_mb }} \
      -storageType {{ db_storage_type }} \
      -datafileDestination {{ db_data_dir }} -useOMF true \
      -recoveryAreaDestination {{ db_fra_dir }} -recoveryAreaSize {{ db_fra_size_mb }} \
      -enableArchive true \
      -emConfiguration NONE \
      -ignorePreReqs
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_BASE: "{{ oracle_base }}"
    ORACLE_SID: "{{ oracle_sid }}"
    CV_ASSUME_DISTID: OL7
  register: dbca_result
  when: inventory_hostname == 'vm3' and not spfile_stat.stat.exists
  tags:
    - primary_db

- name: Enable FORCE LOGGING on the primary
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    ALTER DATABASE FORCE LOGGING;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_SID: "{{ oracle_sid }}"
  when: inventory_hostname == 'vm3'
  changed_when: true
  tags:
    - primary_db
    - dataguard-prep

# OMF: no file name needed, Oracle places it under db_create_file_dest.
# WHENEVER SQLERROR CONTINUE only so reruns (group already exists) don't fail.
- name: Add standby redo log groups on the primary
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    WHENEVER SQLERROR CONTINUE
    ALTER DATABASE ADD STANDBY LOGFILE THREAD 1 GROUP {{ item }} SIZE {{ redo_log_size_mb }}M;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_SID: "{{ oracle_sid }}"
  loop: "{{ range(11, 11 + standby_redo_log_count) | list }}"
  when: inventory_hostname == 'vm3'
  changed_when: true
  tags:
    - primary_db
    - dataguard-prep

# log_archive_dest_2 is deliberately NOT set here (the original design did):
# in 19c the broker refuses ADD DATABASE with ORA-16698 when a
# LOG_ARCHIVE_DEST_n SERVICE= is already set by hand. Redo transport is
# configured by the broker in dataguard_broker.yml instead.
- name: Set Data Guard parameters on the primary
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    ALTER SYSTEM SET log_archive_config='DG_CONFIG=({{ primary_db_unique_name }},{{ standby_db_unique_name }})' SCOPE=BOTH;
    ALTER SYSTEM SET fal_server='{{ standby_db_unique_name | upper }}' SCOPE=BOTH;
    ALTER SYSTEM SET standby_file_management=AUTO SCOPE=BOTH;
    ALTER SYSTEM SET db_create_file_dest='{{ db_data_dir }}' SCOPE=BOTH;
    ALTER SYSTEM SET dg_broker_start=TRUE SCOPE=BOTH;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_SID: "{{ oracle_sid }}"
  when: inventory_hostname == 'vm3'
  changed_when: true
  tags:
    - primary_db
    - dataguard-prep

- name: Fetch the primary's password file to the controller
  fetch:
    src: "{{ oracle_home }}/dbs/orapw{{ oracle_sid }}"
    dest: "{{ local_cert_relay_dir }}/"
    flat: yes
  when: inventory_hostname == 'vm3'
  tags:
    - primary_db
    - relay
```

Standby redo log groups are numbered from 11 upward specifically so they
can't collide with `dbca`'s own online redo log groups (the General_Purpose
template creates groups 1–3) — `WHENEVER SQLERROR CONTINUE` makes the loop
idempotent on rerun (`ORA-01537: group already exists` doesn't stop it).
`standby_redo_log_count` defaults to 4 — Oracle's sizing rule is "one more
group than the primary has online redo log groups," and the primary has 3
here.


`fal_server` points at the **TNS alias** (`ORCL_S`), not a bare hostname — that alias is what resolves through the
`tnsnames.ora` rendered by `listener.yml` earlier, the same "match the name
the other side actually expects" lesson the MSSQL build learned the hard
way with `vmware_name` vs. the inventory hostname. `dg_broker_start=TRUE`
here means the broker is live on the primary as soon as this task runs —
`dataguard_broker.yml` (below) only has to build the *configuration*, not
turn the broker process on. `log_archive_dest_2` is **not** set by hand
(the original plan did set it). In 19c the broker rejects `ADD DATABASE`
with ORA-16698 if a `LOG_ARCHIVE_DEST_n` with `SERVICE=` already exists, so
redo transport is left for the broker to configure.

The password-file fetch is the direct parallel to the MSSQL AG's
certificate relay: same `fetch` → controller → `copy` shape, just moving a
different file so the standby can authenticate as SYS over the network
before it has a database of its own.

---
### `templates/init_standby.ora.j2`

```ini
db_name={{ db_name }}
db_unique_name={{ sb_db_unique_name }}
control_files='{{ db_data_dir }}/{{ db_name }}/control01.ctl'
audit_file_dest='{{ oracle_base }}/admin/{{ oracle_sid }}/adump'
diagnostic_dest={{ oracle_base }}
```

Deliberately minimal — just enough for `startup nomount` to bring an
instance into existence so RMAN has an auxiliary to connect to. Every other
parameter (memory, redo apply config, `db_create_file_dest`, etc.) gets set
by the `DUPLICATE ... SPFILE SET ...` clause below, which replaces this
pfile with a real spfile as part of duplication.

### `tasks/standby_prep.yml` (vm4 only)

```yaml
---
# Bring up a bare "shell" instance on the standby so RMAN has something to
# duplicate into. No database exists here yet -- just enough of an instance
# for AUXILIARY connections to attach to.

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

- name: Check whether the standby has already been duplicated
  stat:
    path: "{{ oracle_home }}/dbs/spfile{{ oracle_sid }}.ora"
  when: inventory_hostname == standby_host
  register: standby_spfile_stat
  tags:
    - standby_prep

- name: Create adump directory
  file:
    path: "{{ item }}"
    state: directory
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0750'
  loop:   # parents explicitly, so they're oracle-owned rather than root-owned
    - "{{ oracle_base }}/admin"
    - "{{ oracle_base }}/admin/{{ oracle_sid }}"
    - "{{ oracle_base }}/admin/{{ oracle_sid }}/adump"
    - "{{ oracle_base }}/admin/{{ sb_db_unique_name }}"
    - "{{ oracle_base }}/admin/{{ sb_db_unique_name }}/adump"
    - "{{ db_data_dir }}"
    - "{{ db_fra_dir }}"
  when: inventory_hostname == standby_host and not standby_spfile_stat.stat.exists
  tags:
    - standby_prep

- name: Create datafile directory
  file:
    path: "{{ db_data_dir }}/{{ db_name }}"
    state: directory
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0750'
    recurse: yes
  when: inventory_hostname == standby_host and not standby_spfile_stat.stat.exists
  tags:
    - standby_prep

- name: Render minimal standby init file
  template:
    src: init_standby.ora.j2
    dest: "{{ oracle_home }}/dbs/init{{ oracle_sid }}.ora"
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0640'
  when: inventory_hostname == standby_host and not standby_spfile_stat.stat.exists
  tags:
    - standby_prep

# Fetch it fresh from the CURRENT source each time: after a teardown the
# controller relay is empty, and after a role change the source isn't vm3.
- name: Fetch the source database's password file to the controller relay
  fetch:
    src: "{{ oracle_home }}/dbs/orapw{{ oracle_sid }}"
    dest: "{{ local_cert_relay_dir }}/"
    flat: yes
  delegate_to: "{{ src_host }}"
  when: inventory_hostname == standby_host and not standby_spfile_stat.stat.exists
  tags:
    - standby_prep
    - relay

- name: Copy the source's password file onto the standby
  copy:
    src: "{{ local_cert_relay_dir }}/orapw{{ oracle_sid }}"
    dest: "{{ oracle_home }}/dbs/orapw{{ oracle_sid }}"
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0640'
  when: inventory_hostname == standby_host and not standby_spfile_stat.stat.exists
  tags:
    - standby_prep
    - relay

- name: Start the standby instance nomount
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    STARTUP NOMOUNT PFILE='{{ oracle_home }}/dbs/init{{ oracle_sid }}.ora';
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_SID: "{{ oracle_sid }}"
  when: inventory_hostname == standby_host and not standby_spfile_stat.stat.exists
  changed_when: true
  tags:
    - standby_prep

- name: Verify the standby instance responds over its TNS alias
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s sys/'{{ oracle_pwd }}'@{{ sb_db_unique_name | upper }} as sysdba <<'EOF'
    SELECT status FROM v$instance;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  register: standby_tns_check
  when: inventory_hostname == standby_host
  changed_when: false
  failed_when: "'STARTED' not in standby_tns_check.stdout and 'MOUNTED' not in standby_tns_check.stdout and 'OPEN' not in standby_tns_check.stdout"
  tags:
    - standby_prep
    - verify
```

This TNS check is the real gate before attempting duplication — if the
primary can't reach `ORCL_S` over the network (firewall, listener not
running, static registration typo), `DUPLICATE ... FROM ACTIVE DATABASE`
fails with an opaque RMAN/ORA error that's harder to debug than this
sqlplus check failing cleanly first.

### `tasks/duplicate_standby.yml` (vm4 only)

```yaml
---
# Populate the standby via RMAN active database duplication -- pulls
# datafiles directly over the network from the primary, no manual backup/
# restore step and no controller relay for the database itself (unlike the
# MSSQL build's striped-backup transfer).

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

- name: Check whether duplication has already completed
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s sys/'{{ oracle_pwd }}'@{{ sb_db_unique_name | upper }} as sysdba <<'EOF'
    SET HEADING OFF
    SELECT database_role FROM v$database;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  register: standby_role_check
  when: inventory_hostname == standby_host
  changed_when: false
  failed_when: false
  tags:
    - duplicate

- name: Run RMAN duplication (FROM ACTIVE DATABASE FOR STANDBY)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/rman TARGET sys/'{{ oracle_pwd }}'@{{ src_db_unique_name | upper }} \
                    AUXILIARY sys/'{{ oracle_pwd }}'@{{ sb_db_unique_name | upper }} <<'EOF'
    DUPLICATE TARGET DATABASE FOR STANDBY FROM ACTIVE DATABASE
    SPFILE
      SET db_unique_name='{{ sb_db_unique_name }}'
      SET fal_server='{{ src_db_unique_name | upper }}'
      SET standby_file_management='AUTO'
      SET dg_broker_start='TRUE'
      SET audit_file_dest='{{ oracle_base }}/admin/{{ sb_db_unique_name }}/adump'
      SET control_files='{{ db_data_dir }}/{{ db_name }}/control01.ctl'
    NOFILENAMECHECK;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  register: duplicate_result
  # (was a quoted string -> always truthy -> duplicate re-ran on every rerun)
  when: inventory_hostname == standby_host and 'PHYSICAL STANDBY' not in standby_role_check.stdout
  changed_when: true
  tags:
    - duplicate

- name: Start managed recovery (redo apply) on the standby
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    ALTER DATABASE RECOVER MANAGED STANDBY DATABASE USING CURRENT LOGFILE DISCONNECT;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_SID: "{{ oracle_sid }}"
  when: inventory_hostname == standby_host and duplicate_result is changed   # broker manages apply on reruns
  changed_when: true
  tags:
    - duplicate
    - apply
```

`NOFILENAMECHECK` is required here specifically because primary and standby
use the **same** `db_data_dir` path on both VMs — without it RMAN refuses to
duplicate onto filenames that match the source, assuming that means you
duplicated onto the same host by mistake. `SET control_files=...` in the
`SPFILE` clause matters because the plain `db_data_dir` default would
otherwise put the standby's controlfile at whatever `db_create_file_dest`
computes, which is fine functionally but makes `validate.yml`'s path checks
unpredictable — pinning it keeps both sides symmetric.
`RECOVER MANAGED STANDBY DATABASE ... DISCONNECT` starts apply as a
background process and returns immediately rather than blocking the Ansible
task indefinitely (redo apply runs forever until a role change).

---
### `tasks/dataguard_broker.yml`

```yaml
---
# Build the Data Guard broker configuration. Runs from vm3 only -- dgmgrl
# commands against the primary propagate the configuration to both sides,
# the same way `CREATE AVAILABILITY GROUP` only runs on the MSSQL primary.

- name: Check whether a broker configuration already exists
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ primary_db_unique_name | upper }} "SHOW CONFIGURATION"
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  register: dg_config_check
  when: inventory_hostname == 'vm3'
  changed_when: false
  failed_when: false
  tags:
    - dataguard_broker

- name: Create the broker configuration
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ primary_db_unique_name | upper }} <<EOF
    CREATE CONFIGURATION '{{ dg_config_name }}' AS PRIMARY DATABASE IS '{{ primary_db_unique_name }}' CONNECT IDENTIFIER IS '{{ primary_db_unique_name | upper }}';
    ADD DATABASE '{{ standby_db_unique_name }}' AS CONNECT IDENTIFIER IS '{{ standby_db_unique_name | upper }}';
    ENABLE CONFIGURATION;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  when: inventory_hostname == 'vm3' and 'ORA-16532' in dg_config_check.stdout   # ORA-16532: no broker configuration exists
  changed_when: true
  tags:
    - dataguard_broker

- name: Set the configured protection mode
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ primary_db_unique_name | upper }} \
      "EDIT CONFIGURATION SET PROTECTION MODE AS {{ dg_protection_mode }}"
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  when: inventory_hostname == 'vm3'
  changed_when: true
  tags:
    - dataguard_broker

- name: Wait for the standby to report as a valid broker member
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ primary_db_unique_name | upper }} \
      "SHOW DATABASE '{{ standby_db_unique_name }}'"
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  register: standby_broker_status
  retries: 12
  delay: 10
  until: "'SUCCESS' in standby_broker_status.stdout"
  when: inventory_hostname == 'vm3'
  changed_when: false
  tags:
    - dataguard_broker
    - verify
```

`ORA-16532` is dgmgrl's specific error for "no configuration exists yet" —
gating `CREATE CONFIGURATION` on seeing that string is this role's
`IF NOT EXISTS` equivalent, same idempotency shape as every `IF NOT EXISTS`
check in the MSSQL AG task file. Protection mode is set as its own step
after creation because `CREATE CONFIGURATION` always starts in
`MaxPerformance` regardless of what you ask for — `EDIT CONFIGURATION` is
the only way to actually change it, even when the target mode is the
default.

### `tasks/validate.yml`

```yaml
---
# Read-only verification -- run on both hosts, no writes. Mirrors the
# MSSQL build's ag_status.yml equivalent.

- name: Check instance role and open mode
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT database_role || ',' || open_mode || ',' || protection_mode FROM v$database;
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: db_role_check
  changed_when: false
  tags:
    - validate

- name: Display instance role and open mode
  debug:
    msg: "{{ inventory_hostname }}: {{ db_role_check.stdout | trim }}"
  tags:
    - validate

- name: Check apply lag (standby only, harmless no-op on primary)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/sqlplus -s / as sysdba <<'EOF'
    SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
    SELECT name || '=' || value || unit FROM v$dataguard_stats WHERE name IN ('apply lag','transport lag');
    EXIT;
    EOF
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
    ORACLE_SID: "{{ oracle_sid }}"
  register: lag_check
  changed_when: false
  tags:
    - validate

- name: Display lag
  debug:
    msg: "{{ inventory_hostname }}: {{ lag_check.stdout_lines }}"
  tags:
    - validate

- name: Full broker configuration status (from vm3 only, broker sees both sides)
  become: yes
  become_user: "{{ oracle_user }}"
  shell: |
    {{ oracle_home }}/bin/dgmgrl -silent sys/'{{ oracle_pwd }}'@{{ primary_db_unique_name | upper }} "SHOW CONFIGURATION VERBOSE"
  environment:
    ORACLE_HOME: "{{ oracle_home }}"
  register: broker_status
  when: inventory_hostname == 'vm3'
  changed_when: false
  tags:
    - validate

- name: Display broker configuration status
  debug:
    msg: "{{ broker_status.stdout_lines }}"
  when: inventory_hostname == 'vm3'
  tags:
    - validate

- name: Assert overall configuration status is SUCCESS
  assert:
    that:
      - "'SUCCESS' in broker_status.stdout"
    fail_msg: "Broker configuration status is not SUCCESS -- see the debug output above for details."
  when: inventory_hostname == 'vm3'
  tags:
    - validate
```

Expect `apply lag`/`transport lag` to read `0 seconds` on a healthy,
caught-up standby — a nonzero and *growing* value across repeated runs is
the Oracle-side equivalent of the MSSQL AG's `synchronization_state_desc !=
SYNCHRONIZED`, and the first thing to check if `POST /deploy/validate`
comes back unhealthy.

### `tasks/main.yml`

```yaml
---
# Main task file for embedded oracle_dg role

- name: Include host prep tasks
  include_tasks: prep.yml
  tags:
    - always

- name: Include software install tasks
  include_tasks: install_software.yml
  tags:
    - always

- name: Include listener tasks
  include_tasks: listener.yml
  tags:
    - always

- name: Include primary database tasks
  include_tasks: primary_db.yml
  tags:
    - always

- name: Include standby prep tasks
  include_tasks: standby_prep.yml
  tags:
    - always

- name: Include standby duplication tasks
  include_tasks: duplicate_standby.yml
  tags:
    - always

- name: Include Data Guard broker tasks
  include_tasks: dataguard_broker.yml
  tags:
    - always

- name: Include validation tasks
  include_tasks: validate.yml
  tags:
    - always
```

Every host-scoped file above (`primary_db.yml`, `standby_prep.yml`,
`duplicate_standby.yml`) guards its own tasks with
`when: inventory_hostname == 'vm3'` / `'vm4'` internally, the same pattern
`backup.yml`/`restore.yml` use in the MSSQL role — `main.yml` includes all
of them unconditionally on both hosts, and each task decides for itself
whether it applies. Per the note on `tags: always` under Architecture in
`CLAUDE.md` for the MSSQL build: don't rely on `--tags` filtering to skip
these `include_tasks` correctly — run whole playbooks (optionally
`--limit`), same as that project already does.

---
### `tasks/autostart.yml` (added 2026-12-04: OS auto-start after reboot)

Installs `/usr/local/bin/oracle-dg-ctl` + `oracle-dg.service` on both hosts,
and `oracle-dg-api.service` on the controller (only when
`manage_api_service=true`, i.e. from `playbooks/autostart.yml` on the CLI).
`site.yml` runs it for the DB unit, so new builds get auto-start.

```yaml
---
# OS-side auto-start after a VM reboot (both hosts):
#   /usr/local/bin/oracle-dg-ctl   role-aware start/stop/status script
#   oracle-dg.service              systemd unit: listener + DB, enabled at boot
# and, on the controller host only (VM3):
#   oracle-dg-api.service          the FastAPI/uvicorn controller
#
# Enabling + starting oracle-dg.service on a running DB is safe: the script
# sees the instance already up and only (re)registers it. Starting it marks
# the unit "active", which is what makes systemd run ExecStop (SHUTDOWN
# IMMEDIATE) on a clean reboot instead of killing the instance.
#
# The RPM's own /etc/init.d/oracledb_ORCLCDB-19c is for Oracle's sample
# ORCLCDB database (configure/delete); it is NOT used for this database.
#
# Run from the CLI on VM3, NOT via the API: (re)starting oracle-dg-api.service
# would kill the uvicorn process that is running the playbook.

- name: Install the role-aware control script
  template:
    src: oracle-dg-ctl.sh.j2
    dest: /usr/local/bin/oracle-dg-ctl
    owner: root
    group: "{{ oracle_group }}"
    mode: '0755'
  tags: [autostart]

- name: Install the oracle-dg systemd unit
  template:
    src: oracle-dg.service.j2
    dest: /etc/systemd/system/oracle-dg.service
    mode: '0644'
  register: dg_unit
  tags: [autostart]

- name: Mark this database in /etc/oratab (N = not managed by dbstart; systemd does it)
  lineinfile:
    path: /etc/oratab
    regexp: '^{{ oracle_sid }}:'
    line: "{{ oracle_sid }}:{{ oracle_home }}:N"
    create: yes
    owner: "{{ oracle_user }}"
    group: "{{ oracle_group }}"
    mode: '0664'
  tags: [autostart]

- name: Enable and start oracle-dg (no-op for an already running database)
  systemd:
    name: oracle-dg.service
    enabled: yes
    state: started
    daemon_reload: yes
  tags: [autostart]

- name: Install the API unit (controller host only)
  template:
    src: oracle-dg-api.service.j2
    dest: /etc/systemd/system/oracle-dg-api.service
    mode: '0644'
  when: inventory_hostname == api_host and (manage_api_service | bool)
  tags: [autostart, api]

# A uvicorn started by hand (setsid nohup) would hold port 8001 and make the
# unit fail; stop it only if it isn't the unit's own process.
- name: Stop a hand-started uvicorn before handing over to systemd
  shell: |
    if ! systemctl is-active -q oracle-dg-api.service; then
      pkill -f "[u]vicorn app.main:app --host 0.0.0.0 --port {{ api_port }}" && echo STOPPED || true
    fi
  register: manual_uvicorn
  changed_when: "'STOPPED' in manual_uvicorn.stdout"
  when: inventory_hostname == api_host and (manage_api_service | bool)
  tags: [autostart, api]

- name: Enable and start the API unit
  systemd:
    name: oracle-dg-api.service
    enabled: yes
    state: started
    daemon_reload: yes
  when: inventory_hostname == api_host and (manage_api_service | bool)
  tags: [autostart, api]

- name: Show the control script's view
  become: yes
  become_user: "{{ oracle_user }}"
  command: /usr/local/bin/oracle-dg-ctl status
  register: ctl_status
  changed_when: false
  tags: [autostart]

- name: Display auto-start status
  debug:
    msg: "{{ inventory_hostname }}: {{ ctl_status.stdout_lines }} | oracle-dg enabled{{ ' | oracle-dg-api enabled' if (inventory_hostname == api_host and (manage_api_service | bool)) else '' }}"
  tags: [autostart]
```

### `templates/oracle-dg-ctl.sh.j2`

The role-aware control script: mount, read the role from the control file,
open **only if PRIMARY**. A standby stays MOUNTED (opening it = Active Data
Guard, separately licensed) and the broker restarts redo apply. An old,
failed-over primary is blocked by the broker (ORA-16649); that's logged,
not treated as a failure.

```bash
#!/bin/bash
# {{ ansible_managed | default('Managed by Ansible') }} -- oracle_dg role, autostart.yml
#
# Role-aware start/stop for this host's Oracle listener + database
# ({{ (oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }}, SID {{ oracle_sid }}). Called by systemd (oracle-dg.service) as the
# oracle user; also safe to run by hand: `sudo -iu oracle /usr/local/bin/oracle-dg-ctl status`.
#
# start: listener up -> instance STARTUP MOUNT -> read the role from the
#        controlfile -> OPEN only if PRIMARY. A physical standby stays
#        MOUNTED (opening it read-only = Active Data Guard, separately
#        licensed); the broker (dg_broker_start=TRUE) restarts redo apply.
#        An old primary that was failed over FROM is blocked from opening by
#        the broker (ORA-16649) -- that's logged, not treated as a failure;
#        bring it back with POST /deploy/reinstate.
# stop:  SHUTDOWN IMMEDIATE, then stop the listener.

export ORACLE_BASE={{ oracle_base }}
export ORACLE_HOME={{ oracle_home }}
export ORACLE_SID={{ oracle_sid }}
export PATH=$ORACLE_HOME/bin:$PATH
LISTENER={{ listener_name }}

log() { echo "oracle-dg-ctl: $*"; }

sql() {  # run SQL as sysdba, print the result without headers
  sqlplus -s / as sysdba <<EOF
SET PAGESIZE 0 FEEDBACK OFF VERIFY OFF HEADING OFF ECHO OFF
$1
EXIT;
EOF
}

instance_status() { sql "SELECT status FROM v\$instance;" 2>/dev/null | grep -E '^(STARTED|MOUNTED|OPEN)' | head -1; }
db_role()         { sql "SELECT database_role FROM v\$database;" | grep -E 'PRIMARY|STANDBY' | head -1 | xargs; }

start_listener() {
  if lsnrctl status "$LISTENER" >/dev/null 2>&1; then
    log "listener $LISTENER already running"
  else
    lsnrctl start "$LISTENER" >/dev/null && log "listener $LISTENER started"
  fi
}

do_start() {
  start_listener
  case "$(instance_status)" in
    OPEN|MOUNTED) log "instance already $(instance_status)";;
    STARTED)      log "instance NOMOUNT -> mounting"; sql "ALTER DATABASE MOUNT;";;
    *)            log "starting instance MOUNT"; sql "STARTUP MOUNT;" >/dev/null;;
  esac
  role=$(db_role)
  log "database role: ${role:-unknown}"
  if [ "$role" = "PRIMARY" ] && [ "$(instance_status)" = "MOUNTED" ]; then
    out=$(sql "ALTER DATABASE OPEN;")
    if echo "$out" | grep -q 'ORA-16649'; then
      log "OPEN blocked by the broker (ORA-16649): this database was failed over from -- needs REINSTATE"
    elif echo "$out" | grep -q 'ORA-'; then
      log "OPEN failed: $out"
    else
      log "database opened (PDBs follow their saved state; rw services start via trigger)"
    fi
  elif [ "$role" = "PHYSICAL STANDBY" ]; then
    # The broker normally restarts MRP within a minute; make sure.
    for i in $(seq 1 18); do
      n=$(sql "SELECT COUNT(*) FROM v\$managed_standby WHERE process LIKE 'MRP%';" | xargs)
      [ "${n:-0}" -ge 1 ] && { log "redo apply (MRP) running"; break; }
      sleep 5
    done
    [ "${n:-0}" -ge 1 ] || log "WARNING: MRP not running after 90 s -- check: dgmgrl / \"show database $(sql "SELECT db_unique_name FROM v\$database;" | xargs)\""
  fi
  sql "ALTER SYSTEM REGISTER;" >/dev/null 2>&1
  log "status: $(instance_status) / ${role:-unknown}"
  return 0
}

do_stop() {
  if [ -n "$(instance_status)" ]; then
    log "SHUTDOWN IMMEDIATE"; sql "SHUTDOWN IMMEDIATE;" >/dev/null
  else
    log "instance not running"
  fi
  lsnrctl stop "$LISTENER" >/dev/null 2>&1 && log "listener stopped"
  return 0
}

case "$1" in
  start)  do_start ;;
  stop)   do_stop ;;
  # status must exit 0 even with no instance (e.g. vm4 before the standby
  # exists): the old `[ -n ... ] && echo` as the last command returned 1 and
  # failed site.yml on vm4 during the first rewind (2026-12-05).
  status) echo "listener: $(lsnrctl status "$LISTENER" >/dev/null 2>&1 && echo up || echo down)"
          st=$(instance_status)
          echo "instance: ${st:-none}"
          if [ -n "$st" ]; then echo "role: $(db_role)"; fi
          exit 0 ;;
  *)      echo "usage: $0 {start|stop|status}"; exit 2 ;;
esac
```

### `templates/oracle-dg.service.j2`

```ini
# {{ ansible_managed | default('Managed by Ansible') }} -- oracle_dg role, autostart.yml
[Unit]
Description=Oracle 19c listener + database {{ (oracle_role == 'primary') | ternary(primary_db_unique_name, standby_db_unique_name) }} (role-aware: primary OPEN, standby MOUNT)
After=network-online.target local-fs.target
Wants=network-online.target
# /u01 (data disk) and /opt/oracle (bind mount of /u01/oracle) must be there first
RequiresMountsFor={{ u01_mount }} {{ oracle_base }}

[Service]
Type=oneshot
RemainAfterExit=yes
User={{ oracle_user }}
Group={{ oracle_group }}
ExecStart=/usr/local/bin/oracle-dg-ctl start
ExecStop=/usr/local/bin/oracle-dg-ctl stop
TimeoutStartSec=900
TimeoutStopSec=600
# systemd does NOT apply /etc/security/limits.d (pam_limits) to services --
# give the instance the oracle-database-preinstall-19c limits explicitly.
LimitNOFILE=65536
LimitNPROC=16384
LimitSTACK=33554432
LimitMEMLOCK=infinity
LimitCORE=infinity

[Install]
WantedBy=multi-user.target
```

### `templates/oracle-dg-api.service.j2`

```ini
# {{ ansible_managed | default('Managed by Ansible') }} -- oracle_dg role, autostart.yml
# The FastAPI controller (Swagger on :{{ api_port }}) on the controller host.
[Unit]
Description=Oracle Data Guard FastAPI controller (uvicorn :{{ api_port }})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={{ api_user }}
WorkingDirectory={{ api_project_dir }}
ExecStart={{ api_project_dir }}/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port {{ api_port }}
Restart=on-failure
RestartSec=5
# Ansible runs are children of this process: give playbooks time to finish on stop
TimeoutStopSec=120
KillMode=mixed

[Install]
WantedBy=multi-user.target
```

## Part 4 — Playbooks, inventory, and `ansible.cfg`

### `ansible/inventory/hosts.ini`

```ini
# Controller = VM3 itself (code is cloned onto devops_VM3 and run from there),
# so vm3 uses a local connection and only vm4 goes over SSH.
[oracle_servers]
vm3 ansible_host=192.168.70.131 vmware_name=devops_VM3 oracle_role=primary ansible_connection=local ansible_python_interpreter=/usr/libexec/platform-python
vm4 ansible_host=192.168.70.132 vmware_name=devops_VM4 oracle_role=standby ansible_connection=ssh

[oracle_servers:vars]
ansible_user=devops
ansible_ssh_private_key_file=/home/devops/.ssh/id_rsa
ansible_port=22
```

`vmware_name` is carried over from the MSSQL inventory's naming convention
even though this role doesn't currently need it for anything Oracle-side
(Oracle matches replicas by `db_unique_name`/TNS alias, not hostname) — kept
for consistency in case a future failover/switchover guide wants it, the
same way the MSSQL `alwayson.yml` needed `vmware_name` for `REPLICA ON`
where the AG build's earlier playbooks didn't.

### `ansible/requirements.yml`

`mount`, `firewalld` and `selinux` live in `ansible.posix`, not in
ansible-core. Version 2.x of the collection requires ansible-core 2.15 or
newer, and `requirements.txt` pins 2.13 (the newest that runs on EL8's
Python 3.9), so the version is capped. It's installed into
`./ansible/collections`, which `ansible.cfg` puts on `collections_path`.

```yaml
---
collections:
  # 2.x requires ansible-core >= 2.15; requirements.txt pins ansible-core 2.13 (python 3.9 on EL8)
  - name: ansible.posix
    version: ">=1.5.0,<2.0.0"
```

### `ansible/playbooks/prep.yml`

Added during the live build so the prep phase can run on its own
(`POST /api/v1/deploy/prep`), without relying on `--tags` filtering.
CLAUDE.md notes that tag filtering through `include_role`/`include_tasks`
isn't reliable on this Ansible version. `site.yml` repeats both steps
idempotently, so running `prep` first is optional.

```yaml
---
# Host prep + Oracle software install only (no listener, no database).
# Safe to rerun; site.yml repeats these steps idempotently before creating
# the primary database.
- name: Prepare Oracle 19c hosts and install the RPM
  hosts: oracle_servers
  become: yes
  gather_facts: yes

  pre_tasks:
    - name: Validate system requirements
      assert:
        that:
          - ansible_os_family == "RedHat"
          - ansible_distribution_major_version == "8"
          - ansible_memtotal_mb >= 3500
        fail_msg: "Needs a RHEL-compatible 8.x host with ~4 GB RAM (found {{ ansible_memtotal_mb }} MB)"

  tasks:
    - name: Run host prep and software install
      include_role:
        name: oracle_dg
        tasks_from: "{{ item }}"
      loop:
        - prep.yml
        - install_software.yml
```

### `ansible/playbooks/autostart.yml`

Run from the CLI on VM3 (never through the API: it (re)starts the API
process itself).

```yaml
---
# OS-side auto-start after reboot: oracle-dg.service on both hosts (role-aware
# listener + DB start/stop) and oracle-dg-api.service (uvicorn) on the
# controller. Run from the CLI on VM3 -- NOT through the API (it restarts the
# API process):
#   cd ~/devops/my-devops-project/python-fastapi-oracle-dg
#   .venv/bin/ansible-playbook ansible/playbooks/autostart.yml
- name: Enable OS auto-start for Oracle (and the API on the controller)
  hosts: oracle_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run autostart tasks
      include_role:
        name: oracle_dg
        tasks_from: autostart.yml
      vars:
        manage_api_service: true
```

### `ansible/playbooks/site.yml`

```yaml
---
- name: Provision Oracle 19c hosts and create the primary database
  hosts: oracle_servers
  become: yes
  gather_facts: yes

  pre_tasks:
    - name: Display deployment information
      debug:
        msg: |
          Deploying Oracle 19c to {{ inventory_hostname }}
          Role: {{ oracle_role }}
          IP Address: {{ ansible_host }}
          OS: {{ ansible_os_family }}
      tags:
        - always

    - name: Validate system requirements
      assert:
        that:
          - ansible_os_family == "RedHat"
          - ansible_distribution_major_version == "8"
        fail_msg: "This role requires a RHEL-compatible 8.x host"
      tags:
        - always

  tasks:
    - name: Run host prep, software staging, install, listener, and primary DB tasks
      include_role:
        name: oracle_dg
        tasks_from: "{{ item }}"
      loop:
        - prep.yml
        - install_software.yml
        - listener.yml
        - primary_db.yml
        - autostart.yml        # DB auto-start unit (API unit only via playbooks/autostart.yml)
      tags:
        - site

  post_tasks:
    - name: Create summary report
      copy:
        content: |
          Oracle 19c Deployment Report
          ================================
          Deployment Date: {{ ansible_date_time.iso8601 }}
          Host: {{ inventory_hostname }}
          Role: {{ oracle_role }}
          Oracle Version: {{ oracle_version }}
          Status: SUCCESS
        dest: /tmp/oracle_deployment_{{ inventory_hostname }}.txt
      tags:
        - always
```

Runs on **both** hosts — `prep.yml`/`install_software.yml`/
`listener.yml` all apply to both vm3 and vm4 (the standby needs a full
Oracle Home too), and `primary_db.yml` internally no-ops everywhere except
`inventory_hostname == 'vm3'`. By the end of `site.yml`: both hosts have
Oracle 19c installed and a listener running, vm3 has an open primary
database prepared for Data Guard (force logging, standby redo logs,
transport params set, password file relayed to the controller), vm4 has
nothing database-side yet.

### `ansible/playbooks/standby.yml`

```yaml
---
- name: Duplicate the standby database from the primary
  hosts: oracle_servers
  become: yes
  gather_facts: yes

  tasks:
    - name: Show standby status
      debug:
        msg: "Processing {{ inventory_hostname }} for standby duplication"

    - name: Run standby prep and duplication tasks
      include_role:
        name: oracle_dg
        tasks_from: "{{ item }}"
      loop:
        - standby_prep.yml
        - duplicate_standby.yml
      tags:
        - standby
```

Same "runs on the group, task files gate themselves by hostname" shape as
`playbooks/backup.yml` in the MSSQL build — `standby_prep.yml` and
`duplicate_standby.yml` both no-op on vm3.

### `ansible/playbooks/dataguard.yml`

```yaml
---
- name: Configure the Data Guard broker
  hosts: oracle_servers
  become: yes
  gather_facts: yes

  pre_tasks:
    - name: Verify the listener is reachable on each host before configuring the broker
      wait_for:
        host: "{{ ansible_host }}"
        port: "{{ listener_port }}"
        timeout: 30
      tags:
        - dataguard

  tasks:
    - name: Configure Data Guard broker and validate
      include_role:
        name: oracle_dg
        tasks_from: "{{ item }}"
      loop:
        - dataguard_broker.yml
        - validate.yml
      tags:
        - dataguard
```

### `ansible/playbooks/validate.yml`

```yaml
---
- name: Read-only Data Guard status check
  hosts: oracle_servers
  become: yes
  gather_facts: no

  tasks:
    - name: Run validation tasks only
      include_role:
        name: oracle_dg
        tasks_from: validate.yml
      tags:
        - validate
```

A standalone, read-only status playbook — no writes, safe to run at any
time or on a timer. Kept separate from `dataguard.yml` on purpose: a future
failover/sync-rebuild guide (the natural next step after this one, mirroring
[`mssql-dr-failover-implementation.md`](mssql-dr-failover-implementation.md)
and
[`mssql-dr-sync-rebuild-implementation.md`](mssql-dr-sync-rebuild-implementation.md))
will want a pre/postcheck playbook exactly like this one, the same role
`ag_status.yml` plays for the MSSQL AG.

### `ansible.cfg` (in `python-fastapi-oracle-dg/`, next to `app/`)

```ini
[defaults]
# Run ansible-playbook / uvicorn from python-fastapi-oracle-dg/ so these
# relative paths resolve (same rule as python-fastapi-mssql/ansible.cfg).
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

Identical to the MSSQL service's `ansible.cfg` — same reason: persists every
run's output to `logs/ansible.log` regardless of FastAPI process restarts,
and resolves relative to wherever `uvicorn` is launched from, so always
start it from `python-fastapi-oracle-dg/`.

---
## Part 5 — The FastAPI service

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

Identical to the MSSQL service's `requirements.txt` — same FastAPI/Ansible
plumbing, nothing Oracle-specific belongs here (the Oracle client tooling
itself, `sqlplus`/`rman`/`dgmgrl`, comes from the Oracle Home installed by
Ansible on the target VMs, not from anything `pip` installs on the
controller).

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
    """Application settings"""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)

    # Application
    APP_NAME: str = "Oracle Data Guard Deployment API"
    VERSION: str = "1.0.0"
    DEBUG: bool = os.getenv("DEBUG", "False").lower() == "true"

    # Oracle configuration
    ORACLE_PWD: str = os.getenv("ORACLE_PWD", "OracleStr0ng!Passw0rd")
    ORACLE_VERSION: str = os.getenv("ORACLE_VERSION", "19.3.0.0.0")
    DB_NAME: str = os.getenv("DB_NAME", "orcl")
    LISTENER_PORT: int = int(os.getenv("LISTENER_PORT", "1521"))

    # VMware NAT target addresses
    VM3_HOST: str = os.getenv("VM3_HOST", "192.168.70.131")
    VM4_HOST: str = os.getenv("VM4_HOST", "192.168.70.132")
    VM3_USER: str = os.getenv("VM3_USER", "devops")
    VM4_USER: str = os.getenv("VM4_USER", "devops")

    # SSH configuration
    SSH_PORT: int = int(os.getenv("SSH_PORT", "22"))
    SSH_KEY_PATH: str = os.getenv("SSH_KEY_PATH", "~/.ssh/id_rsa")
    SSH_PASSWORD: str = os.getenv("SSH_PASSWORD", "")  # read by routes/health.py (shared with the MSSQL service); key auth is the normal path
    SSH_TIMEOUT: int = int(os.getenv("SSH_TIMEOUT", "30"))

    # Software staging / relay
    LOCAL_SOFTWARE_DIR: str = os.getenv("LOCAL_SOFTWARE_DIR", "./software")
    LOCAL_CERT_RELAY_DIR: str = os.getenv("LOCAL_CERT_RELAY_DIR", "./backups/oracle_dg_relay")

    # Ansible configuration
    ANSIBLE_INVENTORY: str = os.getenv("ANSIBLE_INVENTORY", "./ansible/inventory/hosts.ini")
    ANSIBLE_PLAYBOOK_DIR: str = os.getenv("ANSIBLE_PLAYBOOK_DIR", "./ansible/playbooks")
    ANSIBLE_CMD: str = os.getenv("ANSIBLE_CMD", "ansible-playbook")
    ANSIBLE_VERBOSE: int = int(os.getenv("ANSIBLE_VERBOSE", "1"))
    ANSIBLE_PRIVATE_KEY_FILE: str = os.getenv("ANSIBLE_PRIVATE_KEY_FILE", "~/.ssh/id_rsa")

    # Logging
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    LOG_DIR: str = os.getenv("LOG_DIR", "./logs")

    # API -- Oracle installs run considerably longer than the MSSQL build
    API_TIMEOUT: int = int(os.getenv("API_TIMEOUT", "7200"))  # 2 hours

    @field_validator("DEBUG", mode="before")
    @classmethod
    def parse_debug(cls, value):
        """Handle common non-boolean DEBUG values from host environments."""
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).lower() in {"1", "true", "yes", "on", "debug", "development"}

settings = Settings()
```

`API_TIMEOUT` doubles the MSSQL default — the RPM install plus `dbca`
plus an active-database RMAN duplication over the network genuinely takes
longer than the MSSQL build's AdventureWorks restore + AG join, and a
`subprocess.run(..., timeout=...)` that fires mid-`DUPLICATE` would leave
the standby instance in a half-duplicated state.

### `app/ansible_runner.py`

Identical to the MSSQL service's file — copy it as-is, nothing in it is
MSSQL-specific (it just shells out to whatever playbook name and inventory
`settings` gives it). See
[`mssql-fastapi-build-from-scratch.md` Part 5](mssql-fastapi-build-from-scratch.md#part-5--the-fastapi-service)
for the full listing; the only change worth making is swapping the class's
docstring if you want it to say "Oracle" instead of "MSSQL" — purely
cosmetic, the logic doesn't reference either product by name.

### `app/deployer.py`

```python
"""Deployment orchestration wrapper for FastAPI."""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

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


class AnsibleOracleDeployer:
    """Deploy Oracle 19c + Data Guard using Ansible playbooks."""

    # Every playbook except validate changes vm3/vm4. Two at once is never
    # safe: a Swagger double-click on /install on 2026-11-29 started two
    # site.yml runs 0.4 s apart, i.e. two concurrent dbca's for the same SID.
    READ_ONLY_OPERATIONS = ("validate",)

    def __init__(self) -> None:
        self.ansible = AnsibleRunner()
        self._history: List[Dict] = []
        self._lock = threading.Lock()

    def start_task(self, operation: str) -> str:
        """Register a task; refuse (TaskConflictError) if it would overlap a mutating one.

        Check and insert happen under one lock acquisition, so two near-
        simultaneous requests can't both pass the check.
        """
        task_id = str(uuid.uuid4())
        with self._lock:
            if operation not in self.READ_ONLY_OPERATIONS:
                for task in self._history:
                    if task["status"] in ("queued", "running") and task["operation"] not in self.READ_ONLY_OPERATIONS:
                        raise TaskConflictError(
                            f"'{task['operation']}' (task {task['task_id']}) is still {task['status']} -- "
                            f"wait for it to finish (GET /api/v1/deploy/status) before starting '{operation}'."
                        )
            self._history.insert(0,
            {
                "task_id": task_id,
                "operation": operation,
                "status": "queued",
                "started_at": datetime.now().isoformat(),
                "completed_at": None,
                "results": None,
                "error": None,
            }
            )
        return task_id

    def get_history(self) -> List[Dict]:
        with self._lock:
            return list(self._history)

    def _record(self, record: Dict) -> None:
        with self._lock:
            self._history.insert(0, record)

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
            # A single run_playbook() returns normally even when ansible-playbook
            # exits non-zero -- the original code marked those "success" (seen
            # live: three failed site.yml runs all showed success in /history).
            if isinstance(result, dict) and result.get("success") is False:
                error = f"{result.get('playbook')} exited with rc={result.get('return_code')}"
                fatal = [line for line in str(result.get("stdout", "")).splitlines() if "fatal:" in line or "FAILED!" in line]
                if fatal:
                    error += f": {fatal[-1][:500]}"
                logger.error(f"Task {task_id} ({operation}) failed -- {error}")
                self._update(task_id, status="failed", completed_at=datetime.now().isoformat(), error=error, results=result)
                return
            logger.info(f"Task {task_id} ({operation}) succeeded")
            self._update(
                task_id,
                status="success",
                completed_at=datetime.now().isoformat(),
                results=result,
            )
        except Exception as exc:
            logger.exception(f"Deployment task {task_id} ({operation}) failed")
            self._update(
                task_id,
                status="failed",
                completed_at=datetime.now().isoformat(),
                error=str(exc),
                results=getattr(exc, "results", None),
            )

    def deploy_prep(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("prep.yml", extra_vars=self._build_extra_vars()))

    def deploy_site(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("site.yml", extra_vars=self._build_extra_vars()))

    def deploy_standby(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("standby.yml", extra_vars=self._build_extra_vars()))

    def deploy_dataguard(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("dataguard.yml", extra_vars=self._build_extra_vars()))

    def deploy_validate(self, task_id: str) -> None:
        self._run_task(task_id, lambda: self.ansible.run_playbook("validate.yml", extra_vars=self._build_extra_vars()))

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

    def deploy_sync_rebuild(self, task_id: str, target: str, force: bool = False) -> None:
        """Sync/rebuild ONE standby: restart apply -> reinstate -> full re-duplicate (escalates as needed)."""
        extra = {**self._build_extra_vars(), "force_rebuild": bool(force)}
        self._run_task(task_id, lambda: self.ansible.run_playbook("sync_rebuild.yml", limit=target, extra_vars=extra))

    def deploy_full_dg(self, task_id: str) -> None:
        self._run_task(task_id, self._run_full_dg_sequence)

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

    def get_hosts(self) -> Dict:
        return {
            "hosts": [
                {"name": "vm3", "host": settings.VM3_HOST, "user": settings.VM3_USER, "port": settings.SSH_PORT, "role": "primary"},
                {"name": "vm4", "host": settings.VM4_HOST, "user": settings.VM4_USER, "port": settings.SSH_PORT, "role": "standby"},
            ]
        }

    def resolve_hosts(self) -> Dict:
        import socket

        results = {}
        for hostname in [settings.VM3_HOST, settings.VM4_HOST]:
            try:
                results[hostname] = {
                    "address": socket.gethostbyname(hostname),
                    "resolved": True,
                }
            except OSError as exc:
                results[hostname] = {
                    "resolved": False,
                    "error": str(exc),
                }
        return results

    def ping_hosts(self) -> Dict:
        import socket

        results = []
        for host in [settings.VM3_HOST, settings.VM4_HOST]:
            try:
                with socket.create_connection((host, settings.SSH_PORT), timeout=settings.SSH_TIMEOUT):
                    results.append({"host": host, "status": "reachable"})
            except Exception as exc:
                results.append({"host": host, "status": "unreachable", "error": str(exc)})
        return {
            "status": "success" if all(r["status"] == "reachable" for r in results) else "failed",
            "results": results,
        }

    def _build_extra_vars(self) -> Dict[str, object]:
        return {
            "oracle_pwd": settings.ORACLE_PWD,
            "oracle_version": settings.ORACLE_VERSION,
            "db_name": settings.DB_NAME,
            "listener_port": settings.LISTENER_PORT,
            # Absolute paths: a relative copy/fetch path inside a role resolves
            # against the role/playbook dirs, not the uvicorn working directory.
            "local_software_dir": str(Path(settings.LOCAL_SOFTWARE_DIR).resolve()),
            "local_cert_relay_dir": str(Path(settings.LOCAL_CERT_RELAY_DIR).resolve()),
        }
```

Same `SequenceStepError` shape as the MSSQL deployer's `_run_full_ag_sequence`
— a failed `site` step stops before `standby` ever runs, and a failed
`standby` (duplication) stops before `dataguard` tries to broker-configure a
standby that doesn't actually exist yet. `deploy_full_dg`/`full-dg` is the
Oracle equivalent of `deploy_full_ag`/`full-ag`.

---
### `app/routes/deploy.py`

```python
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
    """Run the whole build in sequence: provision + primary DB, duplicate standby, configure Data Guard, DR prep.
    Idempotent: steps already done are skipped, so it also rebuilds after /teardown or /reset-baseline."""
    logger.info("Received deployment request - Full Data Guard workflow")
    try:
        task_id = deployer.start_task("full-dg")
        background_tasks.add_task(deployer.deploy_full_dg, task_id)
        return {
            "status": "initiated",
            "task_id": task_id,
            "message": "Full Oracle Data Guard build started",
            "engine": "ansible",
            "playbooks": [p for _, p in deployer.FULL_DG_STEPS],
            "operations": [
                "Provision vm3 + vm4, create primary database (vm3) -- skips anything already installed",
                "Duplicate standby database from primary (vm4)",
                "Configure and enable the Data Guard broker",
                "DR prep: flashback ON, THREAD 1 standby redo logs, orcl_rw/orclpdb1_rw services",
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

Five write endpoints instead of the MSSQL build's three (`install`,
`backup`, `alwayson`) plus its combined `full-ag` — `standby` and `dataguard`
split out separately because RMAN duplication and broker configuration are
genuinely distinct failure domains here (a duplication that times out
midway is a very different problem than a broker `ADD DATABASE` that
fails), and because a future sync-rebuild guide will likely want to re-run
`standby` duplication on its own without re-touching the primary.

### `app/routes/health.py` and `app/routes/logs.py`

Copy both files verbatim from the MSSQL service — neither references MSSQL,
Ansible playbook names, or anything else product-specific; they operate on
generic `app.config.settings` fields (`LOG_DIR`, `SSH_KEY_PATH`, etc.) that
already exist above under the same names. See
[`mssql-fastapi-build-from-scratch.md` Part 5](mssql-fastapi-build-from-scratch.md#part-5--the-fastapi-service)
for the listing. The same caveat that guide calls out applies here too:
`health.py`'s `verify_python_ssh`/`verify_ssh_credentials` check for
Paramiko and an SSH key, not Ansible or Oracle reachability — for a real
readiness signal use `GET /api/v1/deploy/hosts` and `POST /api/v1/deploy/ping`
instead, same as the MSSQL service.

### `app/main.py`

```python
"""
Oracle Data Guard FastAPI Deployment Service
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
    title="Oracle Data Guard Deployment API",
    description="FastAPI service for Oracle 19c + Data Guard deployment automation using embedded Ansible playbooks",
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
        "service": "Oracle Data Guard Deployment API",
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
    uvicorn.run(app, host="0.0.0.0", port=8001, log_level="info")
```

Port `8001`, not `8000` — this service runs side by side with
`python-fastapi-mssql` on the same host, so it defaults to a different port
rather than assuming it owns `8000`. Two separate `uvicorn` processes, two
separate `.venv`s, two separate directories — nothing shared except the
host.

### `.env.example` (copy to `.env`)

```bash
DEBUG=False
LOG_LEVEL=INFO

ORACLE_PWD=OracleStr0ng!Passw0rd
ORACLE_VERSION=19.3.0.0.0
DB_NAME=orcl
LISTENER_PORT=1521

VM3_HOST=192.168.70.131
VM4_HOST=192.168.70.132
VM3_USER=devops
VM4_USER=devops

SSH_PORT=22
SSH_KEY_PATH=/home/devops/.ssh/id_rsa
SSH_TIMEOUT=30

ANSIBLE_INVENTORY=./ansible/inventory/hosts.ini
ANSIBLE_PLAYBOOK_DIR=./ansible/playbooks
ANSIBLE_CMD=ansible-playbook
ANSIBLE_PRIVATE_KEY_FILE=/home/devops/.ssh/id_rsa
ANSIBLE_VERBOSE=1

LOCAL_SOFTWARE_DIR=./software
LOCAL_CERT_RELAY_DIR=./backups/oracle_dg_relay

API_TIMEOUT=7200
```

Change `ORACLE_PWD` before any real use — it's the SYS/SYSTEM/PDB-admin
password *and* the Data Guard broker connect password in this design, so
treat it with the same care as the MSSQL build's `MSSQL_SA_PASSWORD`.

---
## Part 6 — Install and run (on VM3)

This is exactly what was run on `devops_VM3` on 2026-11-29. Steps 1–2 are
one-off bootstrap work that happens before Ansible exists. Everything after
that is the project's own code.

```bash
# 1. EOL CentOS 8 repos -> vault (see Prerequisites), then controller packages
sudo sed -i -e 's|^mirrorlist=|#mirrorlist=|' \
            -e 's|^#\?baseurl=http://mirror.centos.org|baseurl=https://vault.centos.org|' \
            /etc/yum.repos.d/CentOS-Linux-*.repo
sudo dnf -y install git python39 python39-pip

# 2. SSH key -> vm4 (Part 1), clone (Part 2)
ssh-keygen -q -t rsa -b 4096 -N '' -f ~/.ssh/id_rsa && ssh-copy-id devops@192.168.70.132
git clone https://github.com/Mozahid84/my-devops-project.git ~/devops/my-devops-project
cd ~/devops/my-devops-project/python-fastapi-oracle-dg
mkdir -p logs software backups/oracle_dg_relay

# 3. venv (python3.9 -- EL8's default python3 is 3.6, too old for ansible-core 2.13)
python3.9 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
ansible-galaxy collection install -r ansible/requirements.yml -p ./ansible/collections
cp .env.example .env            # change ORACLE_PWD for anything beyond the lab

# 4. sanity checks
python -m pytest -q             # 6 passed
ansible all -m ping -o          # vm3 | SUCCESS (local), vm4 | SUCCESS (ssh)
ansible-playbook ansible/playbooks/site.yml --syntax-check

# 5. the RPM must be staged on each VM or in ./software
ls /u01/stage/oracle-database-ee-19c-1.0-1.x86_64.rpm

# 6. prep phase directly (or via the API, Part 7)
ansible-playbook ansible/playbooks/prep.yml      # live: ok=27 changed=10 failed=0 per host; rerun changed=0

# 7. the API (first time by hand; since 2026-12-04 it's a systemd service:)
uvicorn app.main:app --host 0.0.0.0 --port 8001
#    .venv/bin/ansible-playbook ansible/playbooks/autostart.yml   # -> oracle-dg.service + oracle-dg-api.service
#    then: sudo systemctl status oracle-dg-api
```

Confirm it's up:
```bash
curl http://localhost:8001/api/v1/health/check
```

## Part 7 — Build it: the CLI way

**1. Confirm both VMs are reachable:**
```bash
curl -X POST http://localhost:8001/api/v1/deploy/ping
curl http://localhost:8001/api/v1/deploy/hosts | jq
```

**2. Run the whole build in one call** — provisions both hosts, creates the
primary database, duplicates the standby, and configures the Data Guard
broker:
```bash
curl -X POST http://localhost:8001/api/v1/deploy/full-dg
```
Budget 1–2 hours end to end on 4 GB VMs (RPM install on two hosts, `dbca`,
then active-database duplication over the network). Watch it live:
```bash
tail -f logs/ansible.log
```

**3. Or run it step by step**, if you want to see each stage individually —
useful the first time through, since a failure in the RPM install or `dbca`
is much easier to diagnose from a single playbook's output than buried in a
2-hour combined run:
```bash
curl -X POST http://localhost:8001/api/v1/deploy/prep        # prep.yml: OS prep + Oracle RPM on both VMs (live-tested)
curl -X POST http://localhost:8001/api/v1/deploy/install     # site.yml: prep again (no-op) + listener + primary DB on vm3
curl -X POST http://localhost:8001/api/v1/deploy/standby      # standby.yml: RMAN duplication onto vm4
curl -X POST http://localhost:8001/api/v1/deploy/dataguard    # dataguard.yml: broker configuration
```

**4. Check progress/result at any point:**
```bash
curl http://localhost:8001/api/v1/deploy/status | jq
curl http://localhost:8001/api/v1/deploy/history | jq '.executions[0]'
```

**5. Verify independently** — don't just trust the playbook's own `debug`
output:
```bash
# from vm3, as the oracle user
dgmgrl sys/'<oracle_pwd>'@ORCL_P "SHOW CONFIGURATION VERBOSE"
sqlplus -s / as sysdba <<'EOF'
SELECT database_role, open_mode, protection_mode FROM v$database;
EOF
```
Expect `PRIMARY` / `READ WRITE` on vm3, `PHYSICAL STANDBY` / `MOUNTED` on
vm4, and the broker configuration reporting `SUCCESS`.

## Part 8 — Build it: the Swagger UI way

1. Open `http://192.168.70.131:8001/api/docs` in a browser (VM3; open
   port 8001 in VM3's firewalld first: `sudo firewall-cmd --add-port=8001/tcp`).
2. Expand **deployment → POST /api/v1/deploy/ping**, **Try it out**,
   **Execute**. Confirm both hosts come back `"reachable"`.
3. Expand **POST /api/v1/deploy/full-dg**, **Try it out**, **Execute** with
   an empty body. The response shows `"status": "initiated"` and a
   `task_id` immediately — the Ansible run continues in the background.
4. Poll the same way as the MSSQL build: **GET /api/v1/deploy/status** or
   **/history**, **Execute** again periodically. `status` moves
   `"running"` → `"success"` or `"failed"` (with `error` and whatever
   partial `results` `SequenceStepError` captured).
5. **health** and **logs** are safe to click any time (all read-only
   `GET`s except `POST /logs/clear`).

## Part 9 — Rerun it

**If both VMs are still bare**, rerunning is identical to Part 7/8:
`POST /deploy/full-dg` again.

> **Live note:** run **one** mutating endpoint at a time. Since `81f83f6` a
> second one gets HTTP 409 while another is queued/running (a Swagger
> double-click once started two concurrent `dbca`s).

**If Data Guard is already built and healthy**, calling `full-dg` again will
**not** cleanly rebuild it: `primary_db.yml`'s `dbca -createDatabase` step is
guarded by checking for an existing spfile, so it skips rather than erroring
— but `standby.yml`'s duplication step checks `v$database.database_role`
for `PHYSICAL STANDBY` and skips too, meaning `full-dg` on an already-healthy
pair is actually idempotent end to end and mostly a no-op, unlike the MSSQL
build's `full-ag` (whose `RESTORE DATABASE ... WITH REPLACE` genuinely
conflicts with an existing AG). The one exception: `dataguard_broker.yml`'s
`CREATE CONFIGURATION` is also gated (on `ORA-16532`), so a rerun there is
safe too.

**Implemented 2026-12-05:** `POST /deploy/teardown` (level 1),
`/rewind` (teardown + the full-dg steps), `/reset-baseline` (level 2 → bare
VMs), `GET /deploy/rewind-plan`. All three were run live. Tearing down an
Oracle Data Guard pair cleanly is its own topic — covered in
[`oracle-rewind-and-teardown-implementation.md`](oracle-rewind-and-teardown-implementation.md),
the same way
[`mssql-rewind-and-teardown-implementation.md`](mssql-rewind-and-teardown-implementation.md)
followed the MSSQL AG build guide rather than being part of it. That doc
adds `POST /deploy/teardown`, `/rewind`, and `/reset-baseline` — once
they're in place, the clean-rerun sequence is:
```bash
curl -X POST http://localhost:8001/api/v1/deploy/reset-baseline   # wipe both VMs
curl -X POST http://localhost:8001/api/v1/deploy/full-dg           # rebuild from bare
```

---

## Lab credentials and where to look (logs)

> Passwords are deliberately **not** written in this doc (the GitHub mirror
> is public). The single source is `ORACLE_PWD` in
> `python-fastapi-oracle-dg/.env` on VM3 (copied from `.env.example`), which
> the API passes to Ansible as `oracle_pwd`. Without `.env`, the fallback is
> `oracle_pwd` in `ansible/roles/oracle_dg/defaults/main.yml`. Below,
> `<ORACLE_PWD>` means that value.

### Credentials

| What | User | Password | Where it's set |
|---|---|---|---|
| VM3/VM4 Linux login (SSH) | `devops` | set when the VM was built | VM build; passwordless sudo |
| Linux `oracle` OS user | `oracle` | `<ORACLE_PWD>` | `oracle_os_password` (defaults to `oracle_pwd`), `prep.yml` |
| Database `SYS` / `SYSTEM` | `sys` / `system` | `<ORACLE_PWD>` | `oracle_pwd` / `ORACLE_PWD` → `dbca -sysPassword/-systemPassword` |
| PDB admin (`orclpdb1`) | `pdbadmin` | `<ORACLE_PWD>` | `dbca -pdbAdminPassword` |
| Data Guard broker (`dgmgrl`) | `sys` | `<ORACLE_PWD>` | same SYS password; password file `orapworcl` copied vm3 → vm4 |

- Becoming `oracle` doesn't need its password: `sudo -iu oracle` (as
  `devops`) gives a login shell with `ORACLE_HOME`/`ORACLE_SID`/`PATH`
  already set by `.bash_profile`.
- The `oracle` password is only for `su - oracle` or a direct login. **On
  2026-12-03 it turned out never to have been set.** The account was locked
  (`!!`), because the preinstall RPM creates the user before `prep.yml` runs
  and the task used `update_password: on_create`. Now it uses
  `update_password: always` with a fixed salt, so it's idempotent. On VMs
  prepped before that fix, either rerun `POST /deploy/prep` (when nothing
  else is running) or set it by hand: `sudo passwd oracle`.
- Connect strings: `sqlplus / as sysdba` (as oracle, local),
  `sqlplus sys/'<ORACLE_PWD>'@ORCL_P as sysdba`, `@ORCL_S` for
  the standby, and
  `dgmgrl sys/'<ORACLE_PWD>'@ORCL_P "SHOW CONFIGURATION"`.

### Services and auto-start (OS side, since 2026-12-04)

Both VMs now start Oracle by themselves after a reboot, in the **right
mode for the current role**, and VM3 also starts the API. Installed by
`ansible/playbooks/autostart.yml` (CLI on VM3); the DB part is also in
`site.yml`.

| Unit / script | Host | What it does |
|---|---|---|
| `oracle-dg.service` | VM3 + VM4 | `oneshot` + `RemainAfterExit`, `User=oracle`, `RequiresMountsFor=/u01 /opt/oracle`. **Start:** `oracle-dg-ctl start`. **Stop / clean reboot:** `oracle-dg-ctl stop` (`SHUTDOWN IMMEDIATE`, listener stop). Sets the Oracle limits itself (`LimitNOFILE`, `LimitNPROC`, `LimitSTACK`, `LimitMEMLOCK`), because systemd ignores `/etc/security/limits.d`. |
| `/usr/local/bin/oracle-dg-ctl` | VM3 + VM4 | `start`: listener up → `STARTUP MOUNT` → read the role → **`OPEN` only if PRIMARY**. As standby it stays MOUNTED and confirms MRP within 90 s; an old failed-over primary gets ORA-16649 and is logged as "needs REINSTATE". `stop`, `status`. |
| `oracle-dg-api.service` | VM3 | uvicorn on :8001 as `devops`, `Restart=on-failure`. Replaces the `setsid nohup …` command from Part 6. |
| `/etc/oratab` | VM3 + VM4 | `orcl:/opt/oracle/product/19c/dbhome_1:N` (`N`: systemd starts it, not `dbstart`) |
| `/etc/init.d/oracledb_ORCLCDB-19c` | both (from the RPM) | **not used.** It's the RPM's helper for Oracle's sample `ORCLCDB` database. |

```bash
# status
systemctl status oracle-dg oracle-dg-api          # VM4 has only oracle-dg
sudo -iu oracle /usr/local/bin/oracle-dg-ctl status
# what happened at boot
sudo journalctl -u oracle-dg -b --no-pager        # "database role: …", "database opened" / "redo apply (MRP) running"
sudo journalctl -u oracle-dg-api -f               # API stdout/stderr (replaces logs/uvicorn.out)
# manual control (instead of sqlplus startup/shutdown)
sudo systemctl stop oracle-dg     # SHUTDOWN IMMEDIATE + listener stop
sudo systemctl start oracle-dg    # role-aware start
sudo systemctl restart oracle-dg-api   # only when NO playbook is running (runs are children of the API)
```

**Verified by reboot (2026-12-04, during the failover drill):**
- **VM4 rebooted as PRIMARY:** SSH back in ~30 s; the unit started the
  listener, mounted, read `PRIMARY`, opened (08:44:53), and `orcl_rw` /
  `orclpdb1_rw` re-registered (the PDB opened from its saved state).
- **VM3 rebooted as STANDBY** (and controller): SSH back in ~35 s;
  mounted, read `PHYSICAL STANDBY`, the broker restarted MRP ~25 s later,
  and `oracle-dg-api` brought Swagger back (HTTP 200) with no manual steps.

### Log files: where, how to view, and what for

All paths were verified on the live VMs on 2026-12-04. Oracle paths follow
the `db_unique_name`: **`orcl_p` on VM3** and **`orcl_s` on VM4**, whichever
role each one currently has. Log in as `devops` (`ssh devops@192.168.70.131`
or `.132`). Oracle-owned files need `sudo`. `-F` (not `-f`) keeps following
when a log rotates.

#### On VM3 (`devops_VM3`, 192.168.70.131): controller + `orcl_p`

`APP=~/devops/my-devops-project/python-fastapi-oracle-dg`

| Log | Path | View it | What it's for |
|---|---|---|---|
| **Ansible run log** | `$APP/logs/ansible.log` | `tail -F $APP/logs/ansible.log` · Swagger `GET /logs/latest?source=ansible` | Every playbook run, for **both** hosts (VM3 is the controller): which `TASK [...]` is running, `fatal:` errors, `PLAY RECAP`. Survives API restarts. A `shell` task's output (RMAN, dgmgrl, dbca) appears only **when the task finishes**. Contains the SYS password in clear text (local file only). |
| API events | `$APP/logs/app.log` | `tail -F $APP/logs/app.log` · Swagger `GET /logs/latest` | FastAPI side: requests received, `Task … running / succeeded / failed -- <reason>`, tracebacks. The quickest "did my click work?" check. |
| API service journal | `journalctl -u oracle-dg-api` | `sudo journalctl -u oracle-dg-api -f` | Since 2026-12-04 the API runs under systemd: "Uvicorn running on…", one HTTP access line per call, crashes and restarts. |
| uvicorn output (old) | `$APP/logs/uvicorn.out` | `less` | Only from the hand-started `setsid nohup` era (before the API unit). |
| **DB auto-start journal** | `journalctl -u oracle-dg` | `sudo journalctl -u oracle-dg -b` | What the role-aware start did at boot (role found, OPEN vs MOUNT, MRP check, ORA-16649 "needs reinstate"), and the shutdown on stop/reboot. |
| One-off prep run | `$APP/logs/prep_run.out` | `less` | Historical: the first manual `prep.yml` run (2026-11-29). |
| **DB alert log** | `/opt/oracle/diag/rdbms/orcl_p/orcl/trace/alert_orcl.log` | `sudo tail -F …/alert_orcl.log` | The database's own diary: startup/shutdown, **log switches**, archiving, `ORA-` errors, PDB open, flashback, **role changes** (switchover/failover). As primary it shows redo shipping to `ORCL_S` (`TT0n`). As standby it shows `RFS` receiving and `MRP0` applying ("Media Recovery Log …"). |
| **Broker log** | `/opt/oracle/diag/rdbms/orcl_p/orcl/trace/drcorcl.log` | `sudo tail -F …/drcorcl.log` | Data Guard broker: health checks, `EDIT … STATE`, **switchover/failover/reinstate steps**, "Forwarding … to member". The first place to look when `dgmgrl` says WARNING/ERROR. |
| Listener log | `/opt/oracle/diag/tnslsnr/devops_VM3/listener/trace/listener.log` | `sudo tail -F …/listener.log` | Every connection attempt (from SQL Developer, the broker, RMAN, the other host), with `establish` and the error (e.g. ORA-12514), plus `service_register` lines. Use it when a client can't connect. |
| Listener status (live) | n/a | `sudo -iu oracle lsnrctl status` / `lsnrctl services` | Which services the listener knows **right now**. `READY` = dynamically registered by the instance; `UNKNOWN` = static entry from `listener.ora`. `orcl_rw` must be READY on the primary only. |
| Listener alert (XML) | `/opt/oracle/diag/tnslsnr/devops_VM3/listener/alert/log.xml` | `sudo -iu oracle adrci` | XML twin of the listener log; for `adrci` queries. |
| DB alert (XML) | `/opt/oracle/diag/rdbms/orcl_p/orcl/alert/log.xml` | `sudo -iu oracle adrci exec="set home diag/rdbms/orcl_p/orcl; show alert -tail 50"` | Same as `alert_orcl.log`; `adrci show alert -tail -f` follows it, `show problem` lists incidents. |
| Trace files | `/opt/oracle/diag/rdbms/orcl_p/orcl/trace/*.trc` (~300) | `sudo ls -t …/trace/*.trc \| head` | Per-process detail. The alert log names the trace file to open when it reports an error. |
| dbca | `/opt/oracle/cfgtoollogs/dbca/orcl_p/orcl_p.log` (+ `trace.log_*`) | `sudo tail -F …/orcl_p.log` | Primary database creation (`site.yml`): `DBCA_PROGRESS : NN%`, `[FATAL] [DBT-…]`. One-off. |
| datapatch | `/opt/oracle/cfgtoollogs/sqlpatch/` | `sudo less …/sqlpatch_history.txt` | SQL patching run by dbca. |
| SYSDBA audit | `/opt/oracle/admin/orcl_p/adump/*.aud` | `sudo ls -t /opt/oracle/admin/orcl_p/adump \| head` | One file per SYS/SYSDBA logon: SQL Developer, broker, RMAN, Ansible. Who connected as SYS, and when. |
| Install logs | `/opt/oracle/oraInventory/logs/` | `sudo ls /opt/oracle/oraInventory/logs` | The Oracle RPM's inventory registration (2026-11-29). |
| Package log | `/var/log/dnf.log` | `sudo tail /var/log/dnf.log` | `prep.yml` package installs (preinstall RPM, Oracle RPM, python39, …). |
| OS log | `/var/log/messages` | `sudo tail -F /var/log/messages` · `journalctl -f` | systemd, mounts (`/u01`, `/opt/oracle` bind), kernel. **OOM-killer** lines matter on 4 GB VMs: `sudo grep -i "out of memory" /var/log/messages`. |
| Logins | `/var/log/secure` | `sudo tail -F /var/log/secure` | SSH and sudo. On VM4 this shows Ansible (from VM3) connecting. |
| Build summary | `/tmp/oracle_deployment_vm3.txt` | `cat` | Written by `site.yml` `post_tasks`. |

#### On VM4 (`devops_VM4`, 192.168.70.132): `orcl_s`

No controller here: **no `ansible.log`, `app.log` or `uvicorn.out` on VM4.**
Everything Ansible ran on VM4, including the full RMAN duplicate output, is
in **VM3's** `ansible.log`.

| Log | Path | View it | What it's for |
|---|---|---|---|
| **DB alert log** | `/opt/oracle/diag/rdbms/orcl_s/orcl/trace/alert_orcl.log` | `sudo tail -F …/alert_orcl.log` | As standby (normal): `RFS` receiving redo, `MRP0` "Media Recovery Log …" / "Waiting for T-1.S-N" = apply progress. **The best live view of the RMAN duplicate** (restores, then MRP starting). As primary (after a switchover): log switches and shipping to `ORCL_P`. |
| **Broker log** | `/opt/oracle/diag/rdbms/orcl_s/orcl/trace/drcorcl.log` | `sudo tail -F …/drcorcl.log` | Broker on the standby side: health checks, state changes forwarded to the primary, its half of a switchover/failover/reinstate. |
| Listener log | `/opt/oracle/diag/tnslsnr/devops_VM4/listener/trace/listener.log` | `sudo tail -F …/listener.log` | Connections to VM4 (SQL Developer DG4, redo transport from the primary, broker), and `service_register` once dynamic registration works. |
| Listener status (live) | n/a | `sudo -iu oracle lsnrctl status` | Must show `READY` entries (dynamic registration). Before 2026-12-04 VM4 only had `UNKNOWN` static entries; see lessons. |
| DB alert (XML) / traces | `/opt/oracle/diag/rdbms/orcl_s/orcl/alert/log.xml`, `…/trace/*.trc` | `adrci` / `ls -t` | As on VM3. |
| SYSDBA audit | `/opt/oracle/admin/orcl_s/adump/` (+ `/opt/oracle/admin/orcl/adump/` from the NOMOUNT shell instance used for the duplicate) | `sudo ls -t …` | SYS logons: RMAN AUXILIARY, broker, SQL Developer. |
| **DB auto-start journal** | `journalctl -u oracle-dg` | `sudo journalctl -u oracle-dg -b` | Boot-time role-aware start (OPEN as primary / MOUNT + MRP as standby), shutdown on reboot |
| Install / package / OS / logins | `/opt/oracle/oraInventory/logs/`, `/var/log/dnf.log`, `/var/log/messages`, `/var/log/secure` | as on VM3 | As on VM3. `secure` shows every Ansible SSH session from VM3. |
| Build summary | `/tmp/oracle_deployment_vm4.txt` | `cat` | From `site.yml`. |

No dbca log on VM4: the standby was never created with dbca, only
duplicated by RMAN.

#### Which log answers which question

| Question | Look at |
|---|---|
| Did my Swagger click start / finish / fail, and why? | `GET /deploy/status` → `error`; VM3 `app.log`; VM3 `ansible.log` (last `fatal:`) |
| What step is the playbook on right now? | VM3 `tail -F ansible.log` (or `/logs/latest?source=ansible`) |
| Is the RMAN duplicate progressing? | VM4 alert log (live); VM3 `ansible.log` only at the end; or `v$session_longops` on the primary |
| Is redo arriving and being applied? | **Standby's** alert log (`RFS`, `MRP0 … Media Recovery Log`); `dgmgrl / "show database orcl_s"` (lags) |
| Why did a switchover / failover / reinstate misbehave? | **Both** `drcorcl.log` files, then both alert logs, then VM3 `ansible.log` |
| Why can't SQL Developer (or a client) connect? | Listener log on the host it tried (ORA-12514 = service not registered there); `lsnrctl status` on both |
| Did dbca fail? | VM3 `/opt/oracle/cfgtoollogs/dbca/orcl_p/orcl_p.log` |
| Who logged in as SYS? | `adump` on that host |
| VM sluggish / instance died suddenly? | `/var/log/messages` (OOM killer), alert log (last lines before the death) |
| Is the API itself up? | `systemctl status oracle-dg-api`, `journalctl -u oracle-dg-api`, `curl http://192.168.70.131:8001/api/v1/health/check` |
| Did the database come up after a reboot, and in which mode? | `sudo journalctl -u oracle-dg -b`, then the alert log |

Handy one-liners (as `devops`):
```bash
# follow both DB logs at once on a host (VM3 shown; on VM4 use orcl_s)
sudo tail -F /opt/oracle/diag/rdbms/orcl_p/orcl/trace/{alert_orcl,drcorcl}.log
# only the interesting lines
sudo tail -F /opt/oracle/diag/rdbms/orcl_p/orcl/trace/alert_orcl.log | grep -E --line-buffered "ORA-|Media Recovery|switchover|failover|role|Archived Log"
# live listener view
sudo -iu oracle lsnrctl status | grep -E "^Service|READY"
```

## Visualizing it in Oracle SQL Developer (Windows host)

Files: `python-fastapi-oracle-dg/tools/sqldeveloper/`.
- `dg_connections.json`: four connections, no passwords stored.
- `dg_status.sql`: the Data Guard status worksheet.

**Updated 2026-12-04 for switchover/failover.** Connections DG1/DG2 now
**follow the primary**, and DG3/DG4 are tied to a host and work in either
role. Verified from the Windows host with SQL Developer's bundled
`ojdbc11.jar` in all three states:
- VM3 primary
- after `switchover?target=vm4`: DG1/DG2 → `orcl_s PRIMARY host=devops_VM4`
- after switching back: DG1/DG2 → `orcl_p … devops_VM3`

The connection strings are the same throughout.

| Connection | Connect string (summary) | Lands on | Use it for |
|---|---|---|---|
| `DG1 - PRIMARY CDB (orcl_rw, follows switchover-failover)` | both hosts, `FAILOVER=on`, `SERVICE_NAME=orcl_rw` | whichever DB is **primary**, CDB root | the "where is my primary?" connection: run `dg_status.sql`, DBA panel, `SWITCH LOGFILE` |
| `DG2 - PRIMARY PDB (orclpdb1_rw, follows switchover-failover)` | both hosts, `SERVICE_NAME=orclpdb1_rw` | the primary's **PDB** `ORCLPDB1` | browsing and creating schemas/tables; what an application would use |
| `DG3 - VM3 host orcl_p (primary or standby)` | VM3 only, `SERVICE_NAME=orcl_p`, `UR=A` | VM3's database in its current role | watching VM3 specifically (e.g. while it's the mounted standby) |
| `DG4 - VM4 host orcl_s (primary or standby)` | VM4 only, `SERVICE_NAME=orcl_s`, `UR=A` | VM4's database in its current role | watching VM4 specifically |

All four use `sys` / `SYSDBA`. The password is `ORACLE_PWD` (see "Lab
credentials").

**How "follows the primary" works** (`rw_service.yml`, run by
`/deploy/dr-prep`):
- **Services:** the database has two extra services, `orcl_rw` (CDB) and
  `orclpdb1_rw` (PDB).
- **Triggers:** `AFTER STARTUP` and `AFTER DB_ROLE_CHANGE` triggers start
  them only when `DATABASE_ROLE = 'PRIMARY'`, and stop them on the new
  standby. A PDB `AFTER STARTUP` trigger starts the PDB service, and the PDB
  open state is saved.
- **No static listener entries** for them, so a standby's listener answers
  ORA-12514 and the JDBC driver moves on to the next address (`FAILOVER=on`).
- **The same alias for shell use:** `sqlplus sys/…@ORCL_RW as sysdba`
  (`tnsnames.ora` on both hosts).

**Re-import (if you imported the old 3-connection file):** in the
Connections panel, delete the old `DG1/DG2/DG3 …` entries. Then right-click
**Connections** → **Import Connections…** → `dg_connections.json` → Finish.

**Look at Data Guard:**
1. Open `dg_status.sql`, pick **DG1** in the worksheet's connection
   drop-down, and press **F5**. That's the primary's view. Pick the
   standby's host connection (**DG4** while VM3 is primary, **DG3** after a
   switchover) and press F5 again.
2. Watch redo move: in a DG1 worksheet run `ALTER SYSTEM SWITCH LOGFILE;`,
   then F5 on the standby's host connection. A new `sequence#` shows
   `APPLIED = YES` within seconds.
3. **During a switchover/failover:**
   - Open connections on the old primary get disconnected. Reconnect **DG1**
     and it lands on the new primary, usually within about 1 minute of the
     API reporting success.
   - DG1/DG2 refuse connections while no database is primary (mid-switch).
     That's correct.
   - DG3/DG4 keep working throughout. A mounted standby only answers
     `v$` views, so the schema tree is empty; the worksheet works.
4. Also useful: **View → DBA** (add DG1) for storage, parameters and
   sessions; **Tools → Real Time SQL Monitor** on DG1.

## Changes from the original plan

These are the fixes made while turning the plan into running code on
2026-11-29. Every listing above already includes them.

### Environment / design decisions

| Area | Original plan | Now | Why |
|---|---|---|---|
| Controller | VM1 (controller-only) | **VM3** (controller + primary, `ansible_connection=local`) | Code is cloned onto VM3 and run there; only the two Oracle VMs need to be on |
| Install media | `LINUX.X64_193000_db_home.zip` + `runInstaller` + `orainstRoot.sh`/`root.sh` | **`oracle-database-ee-19c-1.0-1.x86_64.rpm`** + `oracle-database-preinstall-19c` | RPM already downloaded; no response file, no root scripts |
| Paths | `/u01/app/oracle/...` | `/opt/oracle/...` (fixed by the RPM), bind-mounted from `/u01/oracle` | RPM isn't relocatable; root FS has only ~13 GB free |
| Sizing | 8 GB+ RAM, `-totalMemory 2048`, 20 GB FRA | **4 GB RAM**, `db_total_memory_mb: 1536`, 10 GB FRA, +2 GB swapfile | Minimum resources for learning; 40 GB `/u01` disk per VM |
| OS repos | assumed working | `prep.yml` repoints EOL CentOS 8 at `vault.centos.org` | `mirrorlist.centos.org` is gone, so every `dnf` failed |
| Prep playbook | only `site.yml` | `prep.yml` + `POST /deploy/prep` added | Run and test prep/software on its own without `--tags` |
| Collections | not mentioned | `ansible/requirements.yml` → `ansible.posix >=1.5,<2.0` | `mount`/`firewalld`/`selinux` aren't in ansible-core; 2.x needs core ≥ 2.15 |
| Controller paths | relative `./software`, `./backups/...` | deployer passes **absolute** paths | relative `copy src:` inside a role resolves against role/playbook dirs, not the uvicorn cwd |

### Bugs fixed in the plan's code (before or during the first run)

1. **THP via `GRUB_CMDLINE_LINUX` overwrite.** The plan replaced the whole
   line with a hardcoded value, which would drop the host's existing
   `root=`/`resume=` arguments. Now: `grubby --update-kernel=ALL
   --args=transparent_hugepage=never`, plus the runtime `/sys` toggle.
   (In practice, the preinstall RPM had already set it.)
2. **`listener.yml` Jinja precedence.** `inventory_hostname == 'vm3' |
   ternary(...)` applies the filter to the string `'vm3'` alone. Now the
   comparison is in parentheses.
3. **`duplicate_standby.yml` `when` was a quoted string.** It was always
   truthy, so the RMAN duplicate would rerun on every rerun. Now it's a real
   expression.
4. **`SET HEAT OFF`** typo, corrected to `SET HEADING OFF`.
5. **`v\$database` in quoted heredocs.** Inside `<<'EOF'` nothing is
   expanded, so `\$` reached sqlplus literally. Now `v$database`/`v$instance`.
6. **Hardcoded `.../oradata/orcl/stdbyredoN.log`.** dbca never creates that
   directory, and `WHENEVER SQLERROR CONTINUE` hid the failure. Now dbca
   runs with `-useOMF true` and standby redo logs are added without a file
   name. The standby's duplicate inherits `db_create_file_dest` and creates
   its own `.../ORCL_S/...` files.
7. **`-archiveLogMode ARCHIVELOG`** isn't a dbca 19c flag (`-enableArchive
   true` is enough), and the duplicate `-silent` was removed.
8. **Manual `log_archive_dest_2`** on both sides would make the 19c broker
   reject `ADD DATABASE` (ORA-16698). Removed; the broker sets up transport.
9. **Standby `audit_file_dest`.** The SPFILE copied from the primary points
   at `.../admin/orcl_p/adump`, which doesn't exist on vm4. Now it's `SET`
   to `.../admin/orcl_s/adump` in the duplicate, and that directory, the
   oradata and FRA parents are created oracle-owned (not root-owned).
10. **Static listener entry** for `<db_unique_name>` (as well as
    `_DGMGRL`), so RMAN's AUXILIARY connection reaches the NOMOUNT standby
    before it registers dynamically. `tnsnames.ora` service names now use
    the `db_unique_name` variables instead of `{{ db_name }}_p/_s`.
11. **Redo apply restart on reruns.** `RECOVER MANAGED STANDBY` now only
    runs right after a fresh duplicate; on reruns the broker manages apply.
12. **`tasks/main.yml` / `site.yml`** referenced the removed
    `stage_software.yml`.
13. **`prep.yml` idempotency.** With the bind mount, `/u01/oracle` and
    `/opt/oracle` are the same inode, and a `mode: 0755` on one fought the
    oracle-owned `0775` on the other (`changed` on every run). The mode was
    dropped from the create step.
14. **`lsnrctl` without `ORACLE_HOME`** (found on the first live `site.yml`
    run). `become_user: oracle` doesn't load `.bash_profile`, so the
    listener tasks/handler ran `lsnrctl` with no Oracle environment. It
    failed with *"Message 1070 not found; No message file for
    product=network … TNS-12545 … Linux Error: 2"*. The listener tasks and
    the restart handler now pass `ORACLE_HOME`/`ORACLE_BASE`, like the
    sqlplus/dbca tasks already did. The rendered `listener.ora` itself was
    fine. Started by hand with the environment, it served `orcl_p` and
    `orcl_p_DGMGRL` on `192.168.70.131:1521`.
15. **FastAPI-side:** `routes/health.py`, copied from the MSSQL service,
    read `settings.SSH_PASSWORD`, which this config didn't define. That's
    now an empty-default setting. Separately, `AnsibleRunner` now finds
    `ansible-playbook` next to the running Python, so starting
    `.venv/bin/uvicorn` without activating the venv works.
16. **Swagger double-click → two concurrent `site.yml` runs** (found live).
    Each `/install` click logged two requests about 1.3 s apart, and two
    `ansible-playbook` processes ran `dbca` for the same SID 0.4 s apart. The
    second one died with fix 17's error before touching any files. The first
    carried on and built the database. `AnsibleOracleDeployer.start_task` now
    checks for a queued/running mutating task and registers the new one
    **under the same lock acquisition**. A second request gets **HTTP 409**
    with the running task's id. Only `validate` is exempt. This is the same
    idea as the MSSQL service's `ag_operation_in_progress()` guard, but
    there every operation is guarded, not just the AG ones.
17. **`[FATAL] [DBT-50000] Unable to check for available memory`** from
    `dbca` when free RAM is low (here because of the duplicate run). dbca
    now runs with `-J-Doracle.assistants.dbca.validate.ConfigurationParams=false`,
    which skips that probe. SGA+PGA are still capped by `-totalMemory`.
18. **`/history` marked failed playbooks `success`.** `run_playbook()`
    returns normally when `ansible-playbook` exits non-zero, and `_run_task`
    only treated exceptions as failures. All four 2026-11-29 `site.yml`
    runs showed `success`, though three had failed. A result with
    `success: false` now sets `status: failed` with
    `error: "<playbook> exited with rc=N: <last fatal line>"`. The same
    bug, together with fixes 15 (venv `PATH`), 19 and 20, was fixed in
    `python-fastapi-mssql/` too (see its `CHANGELOG.md`).
21. **`oracle` OS password never set** (found 2026-12-03, account locked
    `!!`). See "Lab credentials" above: `update_password: always` + fixed
    salt, new `oracle_os_password` var (defaults to `oracle_pwd`).
19. **SYS password in `/status`.** Both the `-e` JSON in `command` and
    ansible's `-v` output (`dbca -sysPassword '…'`) echoed it. Any
    extra-var whose name contains `pwd`/`password`/`secret` is now masked
    as `********` in `command`/`stdout`/`stderr`. (`logs/ansible.log` on
    VM3's disk still has it; it's a local lab file.)
20. **`GET /logs/latest` only read `app.log`.** That file only records
    "request received" lines, so it looked stuck during a run. It now takes
    `source=app|ansible`, and the deployer writes task running, succeeded
    and failed lines to `app.log`.

## Build journal (chronological, with commits)

Everything done for this lab, in order. Commit IDs are on `main` in
GitLab (source of truth) and GitHub (public mirror). Times are lab-local.

### 2026-11-29: repo, VMs, code, prep, primary database

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 1 | Fast-forwarded local `main` to `gitlab/main` (5 upstream MSSQL commits). One conflict in `python-fastapi-mssql/tests/test_api.py`: both sides appended a test, so both were kept. MSSQL tree then reset to exactly the GitLab version, as requested. | Up to date with `e27413d` | n/a |
| 2 | Found VM3/VM4 via `vmrun list` (`D:\VMware VMs\devops_VM3\…`). IPs from `vmrun getGuestIPAddress`: `.131`/`.132`. Inventory: CentOS 8.5, 2 vCPU, 3 GB RAM, 18 GB root (13 GB free), no Oracle. Oracle 19c EE RPM found in the host's `Downloads` (2.7 GB); no zip. | | n/a |
| 3 | Clean guest shutdown → `.vmx` backed up (`*.vmx.bak-20261129`) → `memsize = "4096"` → new 40 GB disk (`vmware-vdiskmanager -c -s 40GB -a lsilogic -t 1`, attached as `nvme0:1`) → power on → GPT + xfs labelled `u01`, `LABEL=u01 /u01 xfs` in fstab. | 3.7 GB visible RAM, 40 GB `/u01` on both | n/a |
| 4 | Built `python-fastapi-oracle-dg/` by extracting every code block from this guide, then reworked it for the RPM, the VM3 controller and minimum resources. Fixed 13 latent bugs before the first run (fixes 1–13). 6 tests. | | `cae1793` |
| 5 | CentOS 8 `dnf` failed (EOL mirrorlist): repos → `vault.centos.org` by hand, then in `prep.yml`. `ansible.posix` 2.x rejected by core 2.13 → pinned `<2.0`. | | `03feba4` |
| 6 | Uploaded the RPM over SFTP straight to `/u01/stage` on both VMs (40–72 s each); `rpm -K` digests OK. VM3 controller set up: git, python39, key → VM4, clone (GitHub mirror; GitLab is private), venv, `ansible all -m ping` → both `pong`. | | n/a |
| 7 | Added `prep.yml` + `POST /deploy/prep`. First run: `ok=27 changed=10 failed=0` per host. | `sqlplus -V` 19.3.0.0.0 on both | `3e5680b` |
| 8 | Rerun showed `changed=2`: the bind-mount perms fight (fix 13). After the fix, `changed=0`. | idempotent | `556bc9c` |
| 9 | Docs rewritten for RPM/VM3/min-resource; dropped stale `stage_software.yml` includes found while regenerating listings (fix 12). | | `8015b73` |
| 10 | uvicorn on VM3 :8001. `ansible-playbook` not found (venv not activated) and `SSH_PASSWORD` attribute error (fix 15). Also the `pkill -f "uvicorn app.main"` self-kill pitfall (see Lessons → Operations). | Swagger reachable from the host | `579c9c0` |
| 11 | `/install` attempt 1: `lsnrctl start` failed, `Message 1070 not found … TNS-12545` (fix 14). Listener started by hand with `ORACLE_HOME` set served `orcl_p` + `orcl_p_DGMGRL`, which proved `listener.ora` was fine. | | `857892e` |
| 12 | `/install` attempt 2: Swagger double-click → two concurrent `site.yml` runs → second `dbca` died with `DBT-50000` (fixes 16, 17). The first run continued untouched. | | `81f83f6` |
| 13 | That run finished 11:38: dbca 100% (`orcl_p`, SID `orcl`, CDB + `orclpdb1`), 4 SRL groups, DG params, password file relayed. `failed=0`. `/history` had marked all 4 runs `success`, though 3 failed; SYS password visible in `/status`; `/logs/latest` only showed `app.log` (fixes 18–20). | | `5cf395e` |
| 14 | Same four FastAPI-layer fixes ported to `python-fastapi-mssql/` (plus its CHANGELOG/RUNBOOK). Its playbooks/roles were untouched. Not yet deployed to VM1. | MSSQL tests 12 passed | `c568a42` |

### 2026-12-03: standby, broker, credentials

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 15 | `POST /deploy/standby`, 09:43→09:46 (3 min): NOMOUNT shell instance on VM4 reachable via `ORCL_S`; `DUPLICATE TARGET DATABASE FOR STANDBY FROM ACTIVE DATABASE`; MRP started. vm4 `ok=12 changed=7 failed=0`. | VM4 `orcl_s PHYSICAL STANDBY MOUNTED`, MRP0 waiting for seq 7 (no transport until the broker) | `a98c321` |
| 16 | Found the `oracle` OS account locked (`!!`): preinstall RPM creates the user before `prep.yml`, so `update_password: on_create` never fired (fix 21). Setting it by hand from the automation was blocked by a permission guard, so it's still an open item. | | `ae6c8d8` |
| 17 | Credentials/log docs: a commit containing literal passwords was blocked because **the GitHub mirror is public**. Doc now points at `ORACLE_PWD` in `.env` instead. | no new password lines pushed | `ae6c8d8` |
| 18 | `POST /deploy/dataguard`, 10:10→10:14: `CREATE CONFIGURATION orcl_dg`, `ADD DATABASE orcl_s`, `ENABLE CONFIGURATION`, MaxPerformance; built-in validate asserted `SUCCESS`. vm3 `ok=13 failed=0`. | | `e8675d8` |

### 2026-12-04: independent verification and SQL Developer

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 19 | `dgmgrl / "show configuration verbose"` on VM3 | `orcl_dg`: `orcl_p` Primary, `orcl_s` Physical standby, MaxPerformance, FSFO disabled, **SUCCESS** | n/a |
| 20 | `ALTER SYSTEM SWITCH LOGFILE` on the primary (seq 9) → on VM4 | `MRP0 APPLYING_LOG seq 10`, transport lag and apply lag `+00 00:00:00` | n/a |
| 21 | SQL Developer 26.2 on the Windows host: wrote `tools/sqldeveloper/dg_connections.json` (3 connections) + `dg_status.sql` (9 queries). Verified with SQL Developer's bundled JRE + `ojdbc11.jar` from the host: all 3 connections OK; all 9 queries OK on primary *and* mounted standby. | standby shows `MANAGED REAL TIME APPLY`, `APPLIED=YES` | `e8675d8` |

### 2026-12-04 (afternoon): role transitions (failover guide implemented)

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 22 | Preflight on the live pair: `VALIDATE DATABASE orcl_s` → Ready for Switchover: Yes, but **Flashback Off** on both and **Insufficient SRLs** (SRLs in thread 0, i.e. added without `THREAD 1`). `VALIDATE STATIC CONNECT IDENTIFIER FOR ALL` with SYS → both `_DGMGRL` OK. | design gaps found before writing code | n/a |
| 23 | Built `dr_prep` / `switchover` / `failover` / `reinstate` task files, single-target playbooks, deployer methods, `POST /deploy/dr-prep`, `/switchover?target=`, `/failover?target=`, `/reinstate?target=`. Failover gained a **split-brain guard**; `primary_db.yml` now adds SRLs with `THREAD 1`. Tests 23 passed. | | `0ca2fcc` |
| 24 | `/dr-prep` run 1: vm3 done (flashback YES, 4 THREAD 1 SRLs); vm4 failed because an OS-auth broker `EDIT … STATE` on a standby is forwarded to the primary and prints no "Succeeded". Fixed: SYS connect + verify via MRP state. Standby apply was confirmed healthy throughout (APPLY-ON, MRP0 applying). | | `30c40a4` |
| 25 | `/dr-prep` run 2: vm4 done; vm3 re-ran `FLASHBACK ON` (ORA-38713) because `set_fact` coerced `"YES"` to `True`. Fixed: test the raw output, tolerate ORA-38713, run maintenance only when needed. Run 3: both `changed=0` in 10 s. | idempotent | `e18c3c8`, `66482bc` |
| 26 | `POST /switchover?target=vm4` | ✅ 160 s, "Switchover succeeded, new primary is orcl_s", broker SUCCESS. `SWITCH LOGFILE` on vm4 → vm3 MRP0 applying seq 15, transport/apply lag 0 | n/a |
| 27 | `POST /switchover?target=vm3` (failback) | ✅ 270 s (broker took ~60 s WARNING→SUCCESS), original layout restored | n/a |
| 28 | `POST /failover?target=vm4` with vm3 still primary | ✅ refused in 10 s by the split-brain guard ("partner orcl_p is still reachable as an open primary"), config unchanged | n/a |
| 29 | Failover guide rewritten from the real code (sections 0 `dr_prep`, 2b `reinstate`, run steps, drill procedure, live results) | | `71d2f8f` |
| 30 | SQL Developer "follow the primary": `rw_service.yml` (in `/dr-prep`) creates `orcl_rw` + `orclpdb1_rw` with STARTUP/DB_ROLE_CHANGE triggers and PDB SAVE STATE; `dg_connections.json` rewritten (DG1/DG2 follow the primary, DG3/DG4 tied to a host with `UR=A`). First `/dr-prep` hit an Ansible arg-splitting error on `ESCAPE ''`; fixed. | services READY on the primary only | `df82d77`, `af8e905` |
| 31 | Follow test after `switchover?target=vm4`: DG1/DG2 → ORA-12514 on VM4. Root cause: `local_listener=LISTENER_ORCL` (set by dbca, copied by DUPLICATE) only resolved on VM3. **VM4 had never registered dynamically.** Fixed: alias in the template for every host, `network.yml`, and listener.yml re-sets `local_listener` in memory + `ALTER SYSTEM REGISTER`. | VM4 `lsnrctl`: `orcl_rw`, `orclpdb1_rw` READY | `3c85fb4`, `a80f269` |
| 32 | Re-test with VM4 primary: DG1/DG2 → `orcl_s PRIMARY host=devops_VM4`; switchback to vm3 in **70 s** (vs 270 s before the listener fix); DG1/DG2 → `orcl_p … devops_VM3`. | connections follow both ways | n/a |
| 33 | Docs: full log reference (VM3/VM4 shell view, paths, commands, purpose, question→log map); SQL Developer section for role transitions | | this commit |

### 2026-12-04 (evening): OS auto-start + forced failover drill

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 34 | Checked: `oracle` OS password now set on both VMs (`passwd -S` → `PS`), done by the user | ✅ tracker item 1 | n/a |
| 35 | OS auto-start: `oracle-dg-ctl` (role-aware) + `oracle-dg.service` on both hosts, `oracle-dg-api.service` on VM3, `/etc/oratab` `N`, `playbooks/autostart.yml`; `site.yml` installs the DB unit. Applied on the live pair from the CLI: both units `enabled / active`; journal showed "instance already OPEN / PRIMARY" (VM3) and "MOUNTED / PHYSICAL STANDBY, MRP running" (VM4). | ✅ | `ee4a463` |
| 36 | Drill prep: `system.dg_drill` table in `ORCLPDB1`; row 1 committed + log switch; row 2 committed **without** a log switch | | n/a |
| 37 | `SHUTDOWN ABORT` of the VM3 primary (08:42:28) → `POST /failover?target=vm4`: the guard saw ORA-01034 (partner down) and allowed it; "Failover succeeded, new primary is orcl_s" in **40 s**; broker: `orcl_p` disabled, ORA-16661 needs reinstatement | ✅ | n/a |
| 38 | On the new primary: **both rows 1 and 2 present → zero data loss** even under ASYNC (real-time shipping into SRLs had already sent row 2's redo); `orcl_rw`/`orclpdb1_rw` registered on VM4 by themselves; row 3 written on VM4 | ✅ | n/a |
| 39 | **Reboot VM4 while PRIMARY** (08:43:57): back in ~30 s; `oracle-dg` mounted, read PRIMARY, opened (08:44:53); rw services re-registered | ✅ primary auto-start path | n/a |
| 40 | `POST /reinstate?target=vm3`: "Reinstatement of database orcl_p succeeded" in **70 s** (flashback to the failover SCN + convert); broker SUCCESS | ✅ | n/a |
| 41 | **Reboot VM3 while STANDBY + controller** (08:47:08): back in ~35 s; mounted, read PHYSICAL STANDBY, MRP restarted by the broker ~25 s later; `oracle-dg-api` up (HTTP 200) | ✅ standby + API auto-start | n/a |
| 42 | `POST /switchover?target=vm3`: **60 s**; VM3 shows rows 1, 2 and **21** (written on VM4; the identity jumped 2→21 because of the lost sequence cache); SQL Developer DG1/DG2 → VM3, DG3/DG4 OK | ✅ original layout | n/a |
| 43 | Docs: services/auto-start section, log table (journal rows), Part 3/4 listings for autostart, lessons, tracker | | this commit |

### 2026-12-05: reverse path in two levels (rewind / reset-baseline) + rebuilds

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 44 | Built the reverse path from `oracle-rewind-and-teardown-implementation.md`, adapted to reality: `teardown.yml` (level 1), `uninstall.yml` (level 2), `/teardown`, `/rewind` (= teardown + the **same `FULL_DG_STEPS` as `/full-dg`**), `/reset-baseline` (teardown + uninstall), `GET /rewind-plan`. `/full-dg` gained a 4th step `dr_prep`. `prep.yml` no longer overwrites a hand-set oracle password. Tests 33. | | `80a3d0d` |
| 45 | `POST /rewind`, teardown step: broker removed from the live primary, 11–12 files/dirs per host deleted, software kept. **The listener was found stopped** (stopping `oracle-dg` stops it) → teardown now restarts it. | ✅ 48 s | `b983911` |
| 46 | …site step: prep/RPM/listener **skipped as done (31 s)**, then dbca rebuilt the primary (~13 min). **Failed on vm4**: `oracle-dg-ctl status` exited 1 with no instance (last line `[ -n … ] && echo`). The sequence stopped as designed. | ❌ → fixed | `858dd4a` |
| 47 | `POST /full-dg` to continue (reuse): `site` 40 s (primary already there → dbca skipped), `standby` 113 s, `dataguard` 62 s, `dr_prep` 31 s | ✅ 260 s total | n/a |
| 48 | `POST /reset-baseline` #1: teardown OK (listener=1 now); uninstall **failed at `dnf remove`**: the EE RPM's `%preun` ran `chmod -R 777 /tmp` (sticky bit gone on both VMs!) and then aborted on a failing `deinstall -checkonly`. `/tmp` restored to 1777 by hand; uninstall now uses `rpm -e --noscripts` + a `/tmp` 1777 safety task. | ❌ → fixed | `0dd214e` |
| 49 | `POST /reset-baseline` #2: teardown idempotent (`changed=0`), uninstall 31 s. Verified bare: no Oracle RPMs/user/groups, no `/opt/oracle` mount, fstab clean, no extra swap, no `oracle-dg` units, `/tmp` 1777; **`/u01/stage/<rpm>` kept** (2.9 GB), API service kept | ✅ 60 s | n/a |
| 50 | `POST /full-dg` **from bare VMs** | ✅ **98 min, no manual steps**: prep from bare (repos, bind mount, swapfile, preinstall, user) + RPM reinstall from /u01/stage ≈ 5 min, dbca ≈ 88 min (seed restore 1 h 14 min, slow host I/O), standby 120 s, dataguard 63 s, dr_prep 32 s. Verified: broker SUCCESS, no Insufficient SRLs, flashback YES both, auto-start enabled both, SQL Developer DG1–DG4 OK | n/a |

### 2026-12-06: DR sync / standby rebuild (last DR use case)

| # | What | Result / evidence | Commit |
|---|---|---|---|
| 51 | Gap analysis: `/reinstate` covers only "old primary after a failover, flashback still reaching back"; `/rewind` rebuilds the **primary** too. Missing: a standby-only rebuild. | | n/a |
| 52 | Generalized `standby_prep.yml`/`duplicate_standby.yml` (`standby_host`, live source, password file fetched from the current source) + `sync_rebuild.yml` (NONE/A/B/C with block/rescue escalation) + `teardown_keep_broker` + `POST /deploy/sync-rebuild?target=&force=`. Tests 38. | | `87d4f8d` |
| 53 | Safety: `target=vm3` (live primary) → refused in 20 s; `target=vm4` healthy → **path NONE** | ✅ | n/a |
| 54 | Broker APPLY-OFF on orcl_s → **path A** (160 s) | ✅ | n/a |
| 55 | vm4 aborted + CDB datafiles deleted → **A failed (ORA-16766) → C** rebuilt vm4 in the same call (520 s); primary verified untouched (same incarnation + startup time, marker row intact) | ✅ | n/a |
| 56 | **Reverse direction**: switchover to vm4 → `sync-rebuild target=vm3 force=true` (**vm3 rebuilt as a standby of orcl_s**, 240 s) → switchover back; marker row survived; SQL Developer DG1–DG4 OK; broker SUCCESS, lags 0 | ✅ | n/a |
| 57 | Docs: sync-rebuild guide rewritten from the real code + live results; this journal/lessons/tracker | | this commit |

## Current state snapshot (2026-12-04)

| Item | VM3 `devops_VM3` 192.168.70.131 | VM4 `devops_VM4` 192.168.70.132 |
|---|---|---|
| Role | Ansible/FastAPI controller + **PRIMARY** | **PHYSICAL STANDBY** |
| OS / kernel | CentOS 8.5.2111 / 4.18.0-348.el8 | same |
| RAM / swap | 3.7 GB / 4 GB (2 GB partition + 2 GB `/u01/swapfile`); ~1.4 GB available, ~0.5 GB swap used | 3.7 GB / 4 GB; ~1.4 GB available, swap ~0 used |
| `/u01` (40 GB) | 18 GB used (45%): software ~7 GB, staged RPM 2.7 GB, datafiles 3.1 GB, FRA, swapfile | 18 GB used (45%) |
| Root FS | 5.5 GB used of 18 GB | 5.3 GB used of 18 GB |
| Oracle | 19.3.0.0.0 EE (RPM), `ORACLE_HOME=/opt/oracle/product/19c/dbhome_1` (bind mount of `/u01/oracle`) | same |
| Database | `db_name=orcl`, `db_unique_name=orcl_p`, SID `orcl`, CDB + PDB `orclpdb1`, READ WRITE, ARCHIVELOG, FORCE LOGGING | `orcl_s`, SID `orcl`, MOUNTED, real-time apply (MRP0) |
| Memory params | `sga_target=1152M`, `pga_aggregate_target=384M` (from `-totalMemory 1536`) | same (inherited via SPFILE) |
| Redo | 3 × 200 MB online groups + 4 × 200 MB standby redo logs, **THREAD 1** after `/dr-prep` | same |
| FRA | `db_recovery_file_dest_size=10G`, 16.1% used | 10G, 13.9% used |
| DG params | `log_archive_config=DG_CONFIG=(orcl_p,orcl_s)`; `log_archive_dest_2` **set by the broker**: `service="ORCL_S" ASYNC NOAFFIRM … valid_for=(online_logfile,all_roles)`; `fal_server` cleared by the broker; `standby_file_management=AUTO`; `dg_broker_start=TRUE` | `fal_server=ORCL_P`; `log_archive_dest_2` empty (gets set on role change) |
| Broker | `orcl_dg`, MaxPerformance, **SUCCESS**, Fast-Start Failover disabled; switchover ×4, forced failover + reinstate drill passed | |
| Flashback Database | **ON** (since `/dr-prep`, 2026-12-04) | **ON** |
| Listener | `LISTENER` on 192.168.70.131:1521; static `orcl_p`, `orcl_p_DGMGRL`; dynamic registration via `LISTENER_ORCL` | 192.168.70.132:1521; static `orcl_s`, `orcl_s_DGMGRL`; dynamic registration **fixed 2026-12-04** |
| Role-based services | `orcl_rw` (CDB), `orclpdb1_rw` (PDB): **running only on the current primary** | defined, started automatically when it becomes primary |
| Services | `oracle-dg-api.service` (uvicorn :8001, systemd); Swagger `http://192.168.70.131:8001/api/docs` | n/a |
| Controller toolchain | Python 3.9.6 venv, ansible-core 2.13.13, ansible.posix 1.6.2, FastAPI 0.109.0 | n/a |
| Auto-start | `oracle-dg.service` enabled: role-aware (primary OPEN, standby MOUNT); verified by reboot as standby | `oracle-dg.service` enabled; verified by reboot as primary |

## Lessons learned

Grouped by area. Each one cost real time in this build. The fix numbers
refer to "Bugs fixed" above.

### VMware Workstation
- **"Can't resize disk" errors usually mean a snapshot chain.** Both VMs ran
  from `*-000001.vmdk` with `snapshot.needConsolidate = "TRUE"` in the
  `.vmsd` and an empty snapshot list (a half-finished delete). VMware won't
  expand such a disk. **Adding a new disk works** even in that state, and
  for Oracle a separate `/u01` disk is the better layout anyway. Still to do:
  consolidate via Snapshot Manager.
- **Fixing `needConsolidate` without the GUI** (done on MSSQL VM1/VM2,
  2026-12-05): with the VM off and its folder backed up, run `vmrun -T ws
  snapshot <vmx> pre-consolidate`, then `vmrun -T ws deleteSnapshot <vmx>
  pre-consolidate`. Deleting the snapshot makes Workstation merge the whole
  chain: the disk points at the base `.vmdk` again, the `-000001` files are
  gone, and the flag is cleared. VM3/VM4 still need this (tracker #3).
- `vmrun` (`C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe -T ws`)
  handles `list`, `getGuestIPAddress -wait`, `start … nogui`.
  `vmware-vdiskmanager.exe` creates disks. Edit the `.vmx` only while the VM
  is powered off, and back it up first.
- Shut down from inside the guest (`sudo shutdown -h now`), then poll
  `vmrun list` until it reports 0, before touching the `.vmx`.
- Mount new disks **by filesystem label** in fstab (`LABEL=u01`), not by
  `/dev/nvme0n2p1`, so device renumbering can't break boot.

### CentOS 8 / OS
- **CentOS 8 is EOL**: `mirrorlist.centos.org` is gone. Every `dnf` fails
  with *"Cannot prepare internal mirrorlist"*. A cached `dnf repolist` can
  look fine. Repoint to `vault.centos.org` (8.5.2111). This is automated in
  `prep.yml`.
- EL8's default `python3` is 3.6. Use **`python39`** for the controller
  venv (ansible-core 2.13 needs ≥ 3.8). Target-side modules (`dnf`,
  `selinux`) need **`/usr/libexec/platform-python`**, hence
  `ansible_python_interpreter` on the local `vm3` entry.
- The **OL8 build of `oracle-database-preinstall-19c` installs fine on
  CentOS 8.5** straight from `yum.oracle.com`. It creates the oracle user and
  all 7 groups, plus sysctl and limits files, so the hand-written
  sysctl/`pam_limits` tasks were dropped. It also already sets
  `transparent_hugepage=never` via grubby.
- Never rewrite `GRUB_CMDLINE_LINUX` wholesale; use `grubby --args=…`
  (fix 1).

### Oracle install (RPM)
- The 19c EE RPM is **not relocatable**: `/opt/oracle` is fixed. Put it on a
  bigger disk with a **bind mount** (`/u01/oracle` → `/opt/oracle`,
  `x-systemd.requires-mounts-for=/u01`). Gotcha: both paths are then the same
  inode, so don't set conflicting `mode`/`owner` on them in two tasks
  (fix 13).
- No response file, `runInstaller`, `orainstRoot.sh` or `root.sh`.
  "Installed?" is just `rpm -q oracle-database-ee-19c`.
- Base 19.3 predates EL8: set `CV_ASSUME_DISTID=OL7` for dbca/netca.
- Sizing that worked: 4 GB RAM, 4 GB swap, `-totalMemory 1536` →
  `sga_target=1152M`/`pga_aggregate_target=384M`. dbca took **~13 min**.
  The RPM install takes a few minutes per host. `/u01` ends up 45% used with
  CDB + 1 PDB + 10 GB FRA.
- `dbca` **DBT-50000 "Unable to check for available memory"** when free RAM
  is low: add `-J-Doracle.assistants.dbca.validate.ConfigurationParams=false`
  (fix 17). `-archiveLogMode` isn't a 19c dbca flag; `-enableArchive true`
  is enough.
- `-useOMF true` makes the standby side trivial: the duplicate inherits
  `db_create_file_dest` and creates `.../ORCL_S/...` itself. No
  `DB_FILE_NAME_CONVERT` needed (fix 6).

### Oracle Data Guard
- **Oracle's environment isn't inherited**: `become_user: oracle` doesn't
  read `.bash_profile`. Every task running an Oracle binary needs
  `environment: ORACLE_HOME/ORACLE_BASE` (and `ORACLE_SID` for local
  sqlplus). The symptom without it: *"Message NNNN not found; No message
  file for product=network"* (fix 14).
- **Leave redo transport to the broker.** Setting `log_archive_dest_2` by
  hand makes 19c `ADD DATABASE` fail with ORA-16698 (fix 8). After `ENABLE
  CONFIGURATION`, the broker wrote `log_archive_dest_2=service="ORCL_S" ASYNC
  NOAFFIRM … valid_for=(online_logfile,all_roles)` on the primary and
  cleared the primary's `fal_server`. Before the broker step, the standby
  just sat at *"Media Recovery Waiting for T-1.S-7"*, which is expected.
- **Connecting to a NOMOUNT/MOUNTED instance:** its service registers as
  BLOCKED. Use a **static listener entry** for `<db_unique_name>` (and
  `<db_unique_name>_DGMGRL` for the broker) plus **`(UR=A)`** in the connect
  descriptor (fix 10). The same applies to SQL Developer/JDBC.
- The SPFILE copied by `DUPLICATE … SPFILE` brings the **primary's paths**:
  override `audit_file_dest` (and `control_files`) in the `SET` list, and
  pre-create the dirs **oracle-owned** (fix 9).
- RMAN active duplicate of a 3 GB CDB over the VMware NAT took **~2.5 min**.
  The whole `standby.yml` took 3 min.
- On a mounted standby only `v$`/fixed views work; `dba_*` → ORA-01219.
- Local OS auth is the easy way in on the DB hosts: `sqlplus / as sysdba`,
  `dgmgrl / "show configuration"` (as oracle), no password needed.

### Oracle Data Guard: role transitions (2026-12-04)
- **Check readiness before designing.** `VALIDATE DATABASE <standby>`
  reported Flashback Off and Insufficient SRLs, which neither the plan nor
  the build had caught.
- **Broker commands that restart instances or change state need SYS +
  password** (`SWITCHOVER`, `FAILOVER`, `REINSTATE`, `EDIT … STATE`). With
  OS auth, the static-connect check shows ORA-01017, and an `EDIT … STATE`
  issued on a standby is forwarded to the primary and completes silently
  (no "Succeeded" after about 45 s).
- **Don't trust dgmgrl's exit code.** Check its output ("Switchover
  succeeded", "Reinstatement … succeeded") or the database state (MRP
  present/absent, `database_role`).
- **Real timings on this lab:** switchover ≈ 2.5–4.5 min. The broker needs
  about 60 s after the switch to go from WARNING to SUCCESS, so poll.
- **SRLs need `THREAD 1`** explicitly in 19c single-instance. Fixing them
  on a standby needs apply stopped and `standby_file_management=MANUAL`
  temporarily.
- **Flashback must be on before a failover** for `REINSTATE` to work.
  Enable it while things are healthy.
- **Guard failover against split-brain**: probe the partner and refuse if
  it's still an open primary. Switchover is the tool for planned moves.

- **`local_listener` aliases must resolve on every host.** dbca set
  `local_listener=LISTENER_ORCL` and appended that alias only to VM3's
  `tnsnames.ora`. RMAN `DUPLICATE … SPFILE` copied the parameter to VM4,
  where it didn't resolve, so **VM4 never registered any dynamic service**.
  The broker and RMAN still worked because they use static entries, which
  hid the bug for days. A running instance keeps the failed lookup until
  `local_listener` is set again (`ALTER SYSTEM SET local_listener=… SCOPE=MEMORY`
  + `ALTER SYSTEM REGISTER`). Check with `lsnrctl status`: you want `READY`,
  not just `UNKNOWN`.
- **Role-based services are how clients follow the primary**:
  `DBMS_SERVICE` + `AFTER STARTUP`/`AFTER DB_ROLE_CHANGE` triggers that
  start the service only when `DATABASE_ROLE='PRIMARY'`, a client
  descriptor listing both hosts with `FAILOVER=on`, and **no** static
  listener entry for that service. Dictionary objects replicate, so create
  them once on the primary.
- After a role change, allow up to about 1 minute for service registration
  before declaring a connection broken.
- Ansible's argument splitter can't handle `''` inside a `shell:` block
  (`failed at splitting arguments`). Avoid backslash-quote in SQL there
  (`ESCAPE ''` → use an `IN (…)` list).

### OS auto-start / systemd (2026-12-04)
- **Start a Data Guard database by role, not blindly.** `STARTUP` would
  open a physical standby read-only, which is **Active Data Guard (a
  separate licence)**. The script mounts, reads `database_role`, and opens
  only a primary. The broker restarts redo apply on a mounted standby by
  itself (seen: about 25 s after mount).
- **An old primary that was failed over from must not open**: the broker
  blocks it (ORA-16649). The start script logs that instead of failing, and
  `/reinstate` brings it back.
- **systemd ignores `/etc/security/limits.d`.** The preinstall RPM's limits
  don't apply to a service, so set `LimitNOFILE` / `LimitNPROC` /
  `LimitSTACK` / `LimitMEMLOCK` in the unit.
- `Type=oneshot` + `RemainAfterExit=yes`, and **start the unit once after
  enabling it.** Only an "active" unit gets its `ExecStop` (clean `SHUTDOWN
  IMMEDIATE`) at reboot; otherwise the instance is simply killed.
- `RequiresMountsFor=/u01 /opt/oracle`, so the unit waits for the data disk
  and the bind mount.
- The RPM ships `/etc/init.d/oracledb_ORCLCDB-19c`. It's for Oracle's
  sample `ORCLCDB` database; don't enable it for your own database.
- **SELinux enforcing blocks systemd from executing a venv in a home
  directory** (`203/EXEC`, `avc: denied { execute } … tcontext=user_home_t`).
  The Oracle VMs are permissive (`prep.yml`), so `oracle-dg-api.service`
  never hit it. The same unit on enforcing MSSQL VM1 did (2026-12-05); the
  fix there is a `semanage fcontext` rule labelling `.venv/bin` as `bin_t`.
- **Never (re)start the API's own service from a playbook run through the
  API.** Playbooks are children of uvicorn. Hence a CLI-only playbook and
  `manage_api_service=false` by default.
- `pgrep -c -f "[a]nsible-playbook"` inside a command that also contains
  `ansible-playbook` counts itself (same trap as the `pkill` one).

### Forced failover drill (2026-12-04)
- **Real RPO with ASYNC was zero here.** A row committed seconds before
  `SHUTDOWN ABORT`, with no log switch, survived: real-time redo transport
  writes into the standby's SRLs continuously. ASYNC loses data only if the
  network or standby is behind at crash time. Check `transport lag` first.
- **Real timings:** failover 40 s; reinstate 70 s; switchover 60–160 s
  (after the listener fix); VM reboot to DB OPEN or MOUNT in about 1 min.
- **Flashback made reinstate a 70 s API call** instead of a full RMAN
  re-duplication. Turn it on while healthy.
- **Sequence/identity gaps after failover are normal**: the cached values
  (default cache 20) are lost with the crashed instance (ids went 2 → 21).
  Gaps, never duplicates.
- The split-brain probe's `ORA-01034 ORACLE not available` is the "safe to
  fail over" signal. `PARTNER=PRIMARY/READ WRITE` is the refuse signal.
- After the failover, role-based services and SQL Developer DG1/DG2
  followed the new primary automatically, including after its reboot.

### Reverse path: teardown / reset-baseline (2026-12-05)
- **Model the rebuild as the same steps as the build.** `/rewind` =
  teardown + `FULL_DG_STEPS`. Because every step is idempotent (RPM
  `rpm -q`, prep, spfile check, standby role check, broker ORA-16532 gate,
  flashback/SRL checks), the same `/full-dg` can resume after a partial
  failure, rebuild after level 1 (site 31–40 s, no reinstall) or build from
  bare after level 2. **One code path, three uses.**
- **A rebuilt primary can inherit the old DG config** unless the broker
  files `dr1*/dr2*.dat` in `ORACLE_HOME/dbs` are deleted (`dg_broker_start=TRUE`).
- **dbca refuses an SID still in `/etc/oratab`**, so teardown must remove the
  line (auto-start re-adds it).
- **Stopping the auto-start unit also stops the listener**, because the
  control script's `stop` does both. Level 1 restarts it.
- **Status commands must exit 0.** `cmd && echo` as a script's last line
  makes the script fail whenever the condition is false. That broke
  `site.yml` on a host with no instance yet.
- **The Oracle 19c EE RPM's uninstall scriptlet is hostile:**
  `chmod -R 777 /tmp` (removes the sticky bit host-wide), then `deinstall
  -checkonly` as oracle, which can fail and abort the erase. Use `rpm -e
  --noscripts` when you're wiping `ORACLE_BASE` anyway, and check
  `stat -c %a /tmp` = 1777 afterwards.
- **Keep what can't be re-downloaded** (`/u01/stage/<rpm>`), and assert it
  in a test.
- **Don't overwrite what a person set by hand.** The OS password is set only
  when the account has none (`passwd -S` LK/NP). Level 2 recreates the user,
  so the password goes back to `ORACLE_PWD` and must be reset by hand.
- **Monitoring trap:** a "tail the log and grep for `fatal:`" wait loop
  matched the **previous** run's failure lines and stopped at once. Match on
  the current run's PID or on lines after the start time.

### DR sync / standby rebuild (2026-12-06)
- **Know which tool fixes which break.** Stalled apply → restart apply.
  Failed-over old primary with flashback → reinstate. Anything else (lost
  files, flashback too short, archive gap, rebuilt VM) → re-duplicate
  **that host only**. `/rewind` is a lab reset, not a standby fix: it
  deletes the primary.
- **Escalate automatically with `block`/`rescue`:** try the cheap path, and
  on failure set the next path and continue in the same run. The user gets
  one call that ends healthy, and the log says which path ran and why.
- **Build the standby from the live topology, not a hardcoded host.** Each
  host keeps the `db_unique_name` it owns (vm3 → `orcl_p`), but which one
  is the source depends on the current roles. Fetch the password file from
  the current source every time.
- **Protect the live pair when wiping one member:** a stale old primary
  still says `ROLE=PRIMARY` locally, so the single-host teardown must skip
  `REMOVE CONFIGURATION` (`teardown_keep_broker`).
- **RMAN DUPLICATE doesn't carry Flashback or the auto-start unit** to the
  rebuilt standby. Re-run `dr_prep` and `autostart` afterwards.
- **Prove "primary untouched" with facts:** same `max(incarnation#)` and
  `startup_time` before and after, plus a marker row.
- The broker can show **WARNING for a few seconds even after the switchover
  task saw SUCCESS** (status refresh). Re-check before treating it as a
  problem.

### Ansible
- `include_role`/`include_tasks` + `--tags` is unreliable here, so add
  **dedicated playbooks** for partial runs (`prep.yml`) instead of tag
  filtering.
- Common silent-bug patterns found in the plan's code:
  - **Jinja filter precedence**: `a == 'x' | ternary(...)` filters `'x'`
    only (fix 2).
  - A **quoted `when:` string is always truthy** (fix 3).
  - Inside `<<'EOF'` **nothing is expanded**, so `v\$database` reaches
    sqlplus literally (fix 5).
  - `WHENEVER SQLERROR CONTINUE` hides real failures (fix 6).
- Relative `copy: src:` paths in a role resolve against role/playbook dirs,
  not the process's working directory, so pass **absolute** controller paths.
- `update_password: on_create` doesn't fire if something else created the
  user first. Use `always` + `password_hash('sha512', '<fixed salt>')` for
  idempotency (fix 21).
- Pin collection versions to what your ansible-core supports
  (`ansible.posix <2.0` for core 2.13).
- **`set_fact` can turn `"YES"`/`"NO"`/`"true"` strings into booleans.**
  `my_flashback != 'YES'` was always true. Compare raw output with
  `search`, or cast deliberately (`| int`, `| bool`).
- `block:` + `always:` is the way to guarantee a "put it back" step (here:
  resume redo apply) even when a middle step fails.

### FastAPI service
- `subprocess.run` returning normally ≠ success: **check the return code**
  (fix 18). Three failed runs showed `success` before this.
- **Guard against concurrent mutating runs** (Swagger double-click sends two
  requests ~1 s apart): check *and* register under one lock → HTTP 409
  (fix 16).
- **Mask secrets** in anything an API returns (`-e` JSON, `-v` output)
  (fix 19).
- Expose the real progress log (`/logs/latest?source=ansible`), not just
  request events (fix 20).
- Find tools next to `sys.executable` so a non-activated venv works
  (fix 15).
- In-memory task history is lost on uvicorn restart; `logs/ansible.log`
  survives.

### Operations / workflow
- **Never restart uvicorn while a playbook is running.** The run is a child
  process, and history is in memory.
- **`pkill -f "uvicorn app.main"` can kill the very shell running it**
  (its own command line matches). Use `pkill -f "[u]vicorn app.main"`, and
  run the stop and the start as **separate** commands.
- Start uvicorn detached: `setsid nohup .venv/bin/uvicorn … < /dev/null &`.
- **Watch the RMAN duplicate from the database side.** `ansible.log` only
  prints a `shell` task's output when it finishes. Use the standby alert
  log or `v$session_longops`.
- **The GitHub mirror is public.** Keep passwords out of docs and commits.
  `.env` is gitignored; the doc references `ORACLE_PWD` instead.
- The guide's code listings are **regenerated from the real files**, so doc
  and code can't drift.

## Open items / tracker

| # | Item | Status | Notes |
|---|---|---|---|
| 1 | Set the `oracle` OS password on VM3/VM4 | ✅ done | set by the user; `passwd -S` = PS on both (2026-12-04) |
| 2 | Pull MSSQL FastAPI fixes onto VM1 and restart its uvicorn | ✅ done | 2026-12-05: pulled, `mssql-api.service` (SELinux `bin_t` fix), full 409 guard; VM1/VM2 4 GB + consolidated; SSMS group `MSSQL_AG_Lab` (see MSSQL CHANGELOG) |
| 3 | Consolidate the pending VMware snapshot on VM3/VM4 | ☐ open | method proven on VM1/VM2 (2026-12-05): VM off, back up the folder, `vmrun snapshot` + `deleteSnapshot`; not blocking |
| 4 | Auto-start DB + listener (+ API) on reboot | ✅ done | `oracle-dg.service` (role-aware) both hosts, `oracle-dg-api.service` on VM3; verified by rebooting VM4 as primary and VM3 as standby |
| 5 | Switchover/failover endpoints + live drill | ✅ done | switchover ×4, guard refusal, **forced failover (40 s) + reinstate (70 s) drill passed with zero data loss** |
| 6 | Teardown / rewind / reset-baseline for the RPM install | ✅ done | level 1 `/teardown` + `/rewind`, level 2 `/reset-baseline`, rebuild via `/full-dg`; all run live 2026-12-05 |
| 7 | Sync-rebuild of the standby only (keep the primary) | ✅ done | `POST /deploy/sync-rebuild?target=&force=`: NONE/A/B/C, all paths live-tested both directions (2026-12-06) |
| 8 | Flashback Database on both sides | ✅ done | `/dr-prep` 2026-12-04 |
| 9 | Optional: Release Update (OPatch + datapatch) | ☐ idea | base 19.3 only today |
| 10 | Optional: try MaxAvailability (SYNC) | ☐ idea | `dg_protection_mode` var |
| 11 | Optional: `/validate` via the API for a recorded run | ☐ optional | the same checks already ran inside `/dataguard` |
| 12 | SQL Developer connections that survive switchover/failover | ✅ done | DG1/DG2 follow the primary (`orcl_rw`/`orclpdb1_rw`), DG3/DG4 host-bound with `UR=A`; verified both directions |
| 13 | Optional: Fast-Start Failover with an observer (automatic failover) | ☐ idea | needs a third place to run `dgmgrl` OBSERVER (e.g. VM1 or the Windows host) |
| 14 | Drill table `system.dg_drill` | ✅ gone | removed with the databases by the 2026-12-05 rewind |
| 15 | Set your own oracle OS password again | ☐ you | level 2 recreated the user with `ORACLE_PWD`: `sudo passwd oracle` on VM3 + VM4 |
| ✔ | VM resize, code, prep, primary, standby, broker, SQL Developer, dr-prep, switchover, failover + reinstate drill, auto-start | ✅ done | see the journal above |
