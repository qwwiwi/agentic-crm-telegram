-- The rows the code expects to exist. Safe to re-run.

-- Quiet hours, follow-up limits and permit lifetime. Change them here (or with
-- UPDATE), not in the code: the database enforces them.
insert into public.crm_policy (id, timezone, window_start, window_end)
values (1, 'Europe/Moscow', '10:00', '18:00')
on conflict (id) do nothing;

-- The people linker: one watermark row and its kill switch.
insert into public.crm_linker_state (id) values (true) on conflict (id) do nothing;
insert into public.crm_linker_config (id, enabled) values (true, true)
on conflict (id) do nothing;
