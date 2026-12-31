-- Read-only account for sync.sh. Run as an admin on the PRODUCTION server.
-- Replace <SYNC_SERVER_IP> and <STRONG_PASSWORD> first.
CREATE USER 'erp_sync_ro'@'<SYNC_SERVER_IP>' IDENTIFIED BY '<STRONG_PASSWORD>'
  WITH MAX_USER_CONNECTIONS 8;

-- SELECT on *.* also lets MySQL 8 show routine definitions to mysqldump
GRANT SELECT, SHOW VIEW, TRIGGER, EVENT ON *.* TO 'erp_sync_ro'@'<SYNC_SERVER_IP>';

SHOW GRANTS FOR 'erp_sync_ro'@'<SYNC_SERVER_IP>';
