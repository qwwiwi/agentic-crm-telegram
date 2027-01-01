-- Who may run the functions that work with the rights of their owner (SECURITY DEFINER).
-- PostgreSQL lets every role run a new function; these read letters and write cards past the
-- checks of the API. So: nobody but the role that owns the tables and the roles the API uses today.
-- Always the last file, safe to run again. Another role needs them: grant it by name.
--
-- An API with a role of its own had its rights through PUBLIC. While the key check is still open to
-- PUBLIC, every role named in the rights of crm_people, or able to add an application, keeps the
-- functions. Later the role of the API is the one that may run the key check: a role that only got
-- the tables after that gets nothing here.

do $$
declare
  v_owner oid := (select c.relowner from pg_class c where c.oid = 'public.crm_people'::regclass);
  v_check regprocedure := 'public.crm_key_lookup(text,text)'::regprocedure;
  v_first boolean := has_function_privilege('public', v_check, 'execute');
  v_roles name[];
  v_role  name;
  v_fn    regprocedure;
begin
  if v_first and has_table_privilege('public', 'public.crm_people', 'select') then
    raise exception 'crm_people is readable by every role (PUBLIC), so the role of the API cannot be told from the others; nothing was changed'
      using hint = 'Grant the tables to the role of the API by name, revoke them from PUBLIC, run the update again.';
  end if;

  select coalesce(array_agg(r.rolname order by r.rolname), '{}') into v_roles
    from pg_roles r
   where not r.rolsuper and r.rolname !~ '^pg_' and not pg_has_role(r.oid, v_owner, 'usage')
     and case when v_first
           then has_table_privilege(r.oid, 'public.crm_applications', 'insert')
                or exists (select 1 from pg_class c, aclexplode(c.relacl) a
                            where c.oid = 'public.crm_people'::regclass
                              and a.grantee = r.oid and a.privilege_type = 'SELECT')
           else exists (select 1 from pg_proc p, aclexplode(p.proacl) a
                         where p.oid = v_check and a.grantee = r.oid)
         end;
  if v_first then
    foreach v_role in array v_roles loop
      raise warning 'role % keeps the functions of the CRM; if the API does not use it, revoke them', v_role;
    end loop;
  end if;

  v_roles := v_roles || pg_get_userbyid(v_owner);
  for v_fn in select p.oid::regprocedure from pg_proc p
               where p.pronamespace = 'public'::regnamespace and p.prosecdef
                 and p.proname like 'crm\_%' loop
    foreach v_role in array v_roles loop
      execute format('grant execute on function %s to %I', v_fn, v_role);
    end loop;
    execute format('revoke execute on function %s from public', v_fn);
  end loop;
end
$$;
