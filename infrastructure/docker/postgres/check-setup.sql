-- Is this cluster set up as production/01-roles-and-databases.sh and production.conf set it up?
-- bootstrap.sh runs it as the superuser on the final server (wait-final-server.sh), once the
-- init script's completion marker is there;
-- scripts/verify_database_setup.py runs it against a real cluster, set up right and set up wrong:
--
--   psql -U ada_admin -d postgres -qtAX -v ON_ERROR_STOP=1 -f /scripts/check-setup.sql
--
-- Prints one line per difference and nothing when everything is as set up; a check that cannot
-- run (a database or schema missing) stops psql with an error. It checks the setup itself, not
-- names: the roles' attributes and memberships, the owners, CONNECT, the schemas' CREATE and the
-- application's default privileges, and production.conf's settings in effect.
SELECT problem FROM (VALUES
  (CASE WHEN current_setting('listen_addresses') = ''
        THEN 'the image''s init server answered, not the final one (listen_addresses is empty)' END),
  (CASE WHEN (SELECT count(*) FROM pg_roles WHERE rolname IN ('ada_migrator', 'ada_app', 'ada_mlflow')
              AND rolcanlogin AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
              AND NOT rolreplication AND NOT rolbypassrls) <> 3
        THEN 'the three roles are not as created' END),
  (CASE WHEN EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
                     WHERE r.rolname IN ('ada_migrator', 'ada_app', 'ada_mlflow'))
        THEN 'a role is a member of another role' END),
  (CASE WHEN (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'ada') IS DISTINCT FROM 'ada_migrator'
          OR (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'mlflow') IS DISTINCT FROM 'ada_mlflow'
        THEN 'the databases have other owners' END),
  (CASE WHEN has_database_privilege('public', 'ada', 'CONNECT') OR has_database_privilege('public', 'mlflow', 'CONNECT')
          OR NOT has_database_privilege('ada_app', 'ada', 'CONNECT') OR has_database_privilege('ada_app', 'mlflow', 'CONNECT')
          OR has_database_privilege('ada_mlflow', 'ada', 'CONNECT') OR has_database_privilege('ada_migrator', 'mlflow', 'CONNECT')
        THEN 'CONNECT is not as set up' END),
  (CASE WHEN current_setting('password_encryption') <> 'scram-sha-256' THEN 'passwords are not scram-sha-256' END),
  (CASE WHEN (SELECT count(*) FROM pg_settings WHERE sourcefile = '/etc/postgresql/production.conf'
              AND name IN ('max_connections', 'shared_buffers', 'work_mem', 'fsync', 'synchronous_commit',
                           'full_page_writes', 'password_encryption')) <> 7
          OR current_setting('max_connections') <> '40' OR current_setting('shared_buffers') <> '256MB'
        THEN 'production.conf is not in effect' END),
  (CASE WHEN current_setting('fsync') <> 'on' OR current_setting('synchronous_commit') <> 'on'
          OR current_setting('full_page_writes') <> 'on' OR current_setting('data_checksums') <> 'on'
        THEN 'durability or data checksums are off' END)
) AS checks (problem) WHERE problem IS NOT NULL;

\connect ada
SELECT problem FROM (VALUES
  (CASE WHEN (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public') IS DISTINCT FROM 'ada_migrator'
          OR has_schema_privilege('public', 'public', 'CREATE') OR has_schema_privilege('ada_app', 'public', 'CREATE')
          OR NOT has_schema_privilege('ada_app', 'public', 'USAGE')
        THEN 'the application schema is not as set up' END),
  (CASE WHEN (SELECT count(*) FROM pg_default_acl a, aclexplode(a.defaclacl) x
              WHERE a.defaclrole = 'ada_migrator'::regrole AND a.defaclnamespace = 'public'::regnamespace
              AND x.grantee = 'ada_app'::regrole
              AND ((a.defaclobjtype = 'r' AND x.privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE'))
                   OR (a.defaclobjtype = 'S' AND x.privilege_type IN ('USAGE', 'SELECT')))) <> 6
          OR EXISTS (SELECT 1 FROM pg_default_acl a, aclexplode(a.defaclacl) x
                     WHERE a.defaclrole = 'ada_migrator'::regrole AND x.grantee = 'ada_app'::regrole
                     AND x.privilege_type NOT IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'USAGE'))
        THEN 'the application''s default privileges are not as set up' END)
) AS checks (problem) WHERE problem IS NOT NULL;

\connect mlflow
SELECT 'the MLflow schema is not as set up'
WHERE (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public') IS DISTINCT FROM 'ada_mlflow'
   OR has_schema_privilege('public', 'public', 'CREATE');
