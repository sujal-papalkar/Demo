-- Dedicated read-only login for the NL2SQL service.
-- Creates a role and grants; does NOT alter any business table.
-- Run as a superuser / owner. Replace the password, store it in a secret manager.

CREATE ROLE nl2sql_reader LOGIN PASSWORD 'CHANGE_ME' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;

-- Safety defaults enforced by the server even if the client forgets them
ALTER ROLE nl2sql_reader SET default_transaction_read_only = on;
ALTER ROLE nl2sql_reader SET statement_timeout = '15s';
ALTER ROLE nl2sql_reader SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE nl2sql_reader SET lock_timeout = '2s';
ALTER ROLE nl2sql_reader CONNECTION LIMIT 20;

GRANT CONNECT ON DATABASE current_database_name_here TO nl2sql_reader;   -- edit db name

DO $$
DECLARE s text;
BEGIN
  FOREACH s IN ARRAY ARRAY['dwc', 'rac', 'public'] LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO nl2sql_reader', s);
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO nl2sql_reader', s);
    -- future tables created by the application owner role (edit owner name)
    -- EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE app_owner IN SCHEMA %I GRANT SELECT ON TABLES TO nl2sql_reader', s);
  END LOOP;
END $$;

-- Secrets are blocked in the validator too; column-level REVOKE is defence in depth.
-- (Column privileges only apply if table-level SELECT is not granted; for strict
--  column control grant SELECT per column instead of per table on these tables.)
REVOKE SELECT ON public.user_master FROM nl2sql_reader;
GRANT SELECT (id, username, first_name, last_name, mobile_number, email_address, is_active,
              created_by, created_on, updated_by, updated_on, is_doctor)
  ON public.user_master TO nl2sql_reader;
REVOKE SELECT ON public.physician_profile FROM nl2sql_reader;
GRANT SELECT (id, user_id, date_of_registration, date_of_joining, designation_id, qualification_id,
              name_of_center_id, data_entry_user) ON public.physician_profile TO nl2sql_reader;
REVOKE SELECT ON public.patient_external_portal_master FROM nl2sql_reader;

-- pg_stats is used for value sampling during catalog builds (optional)
-- GRANT pg_read_all_stats TO nl2sql_reader;
