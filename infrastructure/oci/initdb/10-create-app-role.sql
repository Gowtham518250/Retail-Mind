\set ON_ERROR_STOP on
\getenv retailmind_db_user RETAILMIND_DB_USER
\getenv retailmind_db_password RETAILMIND_DB_PASSWORD

SELECT format(
    'CREATE ROLE %I LOGIN PASSWORD %L',
    :'retailmind_db_user',
    :'retailmind_db_password'
) \gexec

SELECT format(
    'ALTER DATABASE %I OWNER TO %I',
    current_database(),
    :'retailmind_db_user'
) \gexec
