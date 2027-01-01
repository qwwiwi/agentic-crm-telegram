-- The database role of the public API: it reads the demo and can change nothing, whatever its
-- session settings are. Run by db-init.sh as the owner of the schema, after the schema and the
-- seed. Safe to run again. The password comes from the environment, never from the command line.
--
-- app/public_demo.py refuses to start with a role that may write: a new function that reads has to
-- be added to the list below, a new one that writes must not.
\set ON_ERROR_STOP on
\getenv api_password CRM_DEMO_API_PASSWORD
set log_min_error_statement = 'panic';  -- a failed statement would put the password in the log

select not exists (select from pg_roles where rolname = 'crm_demo_api') as is_new \gset
\if :is_new
  create role crm_demo_api;
\endif
alter role crm_demo_api with login nosuperuser nocreatedb nocreaterole noreplication nobypassrls
  noinherit connection limit 10 password :'api_password';

-- Only this role and the owner connect; no temporary tables.
select format('revoke all on database %I from public', current_database()) \gexec
select format('grant connect on database %I to crm_demo_api', current_database()) \gexec

revoke all on schema public from public;
revoke all on all tables in schema public from public;
revoke all on all sequences in schema public from public;
revoke execute on all functions in schema public from public;
-- Large objects are the one thing any role may create without a right on a table.
revoke execute on function pg_catalog.lo_creat(integer), pg_catalog.lo_create(oid),
  pg_catalog.lo_from_bytea(oid, bytea) from public;

-- Every table: the check of the start reads them all to prove that there is nothing but the seed.
grant usage on schema public to crm_demo_api;
grant select on all tables in schema public to crm_demo_api;

-- The functions behind the routes of crm:read, and the ones those call with the rights of the caller.
grant execute on function
  public.crm_accompaniment_by_chat,
  public.crm_accompaniment_of,
  public.crm_agent_metrics,
  public.crm_agents_read,
  public.crm_debt_projections,
  public.crm_dm_source_facts,
  public.crm_lead_tags_facets,
  public.crm_link_roots,
  public.crm_notes,
  public.crm_people_tg_ids,
  public.crm_person_card,
  public.crm_person_resolve,
  public.crm_person_tags_of,
  public.crm_state_of,
  public.crm_turn_media,
  public.crm_unlogged_open
to crm_demo_api;
