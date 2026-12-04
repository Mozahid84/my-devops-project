-- Data Guard status worksheet for SQL Developer (or sqlplus).
-- Run it with F5 ("Run Script") on BOTH sides:
--   DG1 (follows the primary) and the standby's host connection
--   (DG4 while VM3 is primary, DG3 after a switchover to VM4).
-- Only v$ views are used, so it also works against the MOUNTED standby,
-- where dictionary views (dba_*) give ORA-01219.

PROMPT ===== 1. Who am I: role, open mode, protection =====
SELECT db_unique_name, database_role, open_mode, protection_mode,
       protection_level, switchover_status, force_logging, log_mode,
       flashback_on
FROM   v$database;

PROMPT ===== 2. Data Guard members this database knows about =====
SELECT * FROM v$dataguard_config;

PROMPT ===== 3. Broker view of the configuration =====
SELECT * FROM v$dg_broker_config;

PROMPT ===== 4. Redo transport destinations (on the primary, dest 2 = the standby) =====
SELECT dest_id, dest_name, status, type, database_mode, recovery_mode,
       protection_mode, destination, gap_status, error
FROM   v$archive_dest_status
WHERE  status <> 'INACTIVE';

PROMPT ===== 5. Lag (meaningful on the standby; empty on the primary) =====
SELECT name, value, unit, time_computed
FROM   v$dataguard_stats;

PROMPT ===== 6. Data Guard processes: LGWR/TTnn shipping on primary, RFS/MRP0 on standby =====
SELECT name, role, action, client_role, thread#, sequence#, block#
FROM   v$dataguard_process
ORDER  BY role, name;

PROMPT ===== 7. Last 10 archived logs (APPLIED column = YES on the standby once applied) =====
SELECT * FROM (
  SELECT thread#, sequence#, first_time, next_time, applied, dest_id,
         ROUND(blocks*block_size/1024/1024,1) AS mb
  FROM   v$archived_log
  ORDER  BY sequence# DESC, dest_id
) WHERE ROWNUM <= 10;

PROMPT ===== 8. Standby redo logs (should exist on BOTH sides; ACTIVE on the standby while receiving) =====
SELECT group#, thread#, sequence#, ROUND(bytes/1024/1024) AS mb, status
FROM   v$standby_log
ORDER  BY group#;

PROMPT ===== 9. Recent Data Guard messages =====
SELECT * FROM (
  SELECT timestamp, facility, severity, message
  FROM   v$dataguard_status
  ORDER  BY timestamp DESC
) WHERE ROWNUM <= 15;

-- Try it: on the PRIMARY (DG1) run
--   ALTER SYSTEM SWITCH LOGFILE;
-- then rerun sections 5-7 on the STANDBY's host connection: a new sequence# appears and
-- APPLIED turns YES within seconds; apply/transport lag stay near 0.
