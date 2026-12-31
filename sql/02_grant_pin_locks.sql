-- =============================================================================
-- oscar-2fa-provision 1.2.0: extra grant for existing installations
-- =============================================================================
-- Since 1.2.0 the tool also turns on OSCAR's two PIN check marks,
-- "Pin(local) Enable" and "Pin(remote) Enable". Installations whose
-- `tfa_admin` user was created before 1.2.0 need this grant once. New
-- installations get it from 01_create_tfa_admin.sql.
--
-- Adjust the database name and the user's host if yours are different:
--   SELECT user, host FROM mysql.user WHERE user = 'tfa_admin';
-- (The tool prints this statement, already filled in, when it is missing.)
-- =============================================================================

GRANT SELECT (`b_LocalLockSet`, `b_RemoteLockSet`),
      UPDATE (`b_LocalLockSet`, `b_RemoteLockSet`)
  ON `oscar_15`.`security`
  TO 'tfa_admin'@'localhost';

SHOW GRANTS FOR 'tfa_admin'@'localhost';
