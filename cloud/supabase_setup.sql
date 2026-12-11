-- Nyquist Pace — Supabase storage setup. Paste into Supabase: SQL Editor -> New query -> Run.
--
-- raw  (private): the phone uploads raw run files here. Nobody can read them anonymously.
-- site (public):  process.py publishes index.json + runs/*.json here; the website reads them.
--
-- ALSO DO (dashboard, not SQL):
--   Authentication -> Users -> Add user: the email/password the phone app signs in with.
--   Authentication -> Sign In / Providers -> turn OFF "Allow new users to sign up",
--   so only your account can upload.

insert into storage.buckets (id, name, public)
values ('raw', 'raw', false), ('site', 'site', true)
on conflict (id) do nothing;

-- The signed-in phone user may add and overwrite (upsert) files in raw.
-- Upsert needs insert + select + update.
create policy "phone uploads raw runs"
  on storage.objects for insert to authenticated
  with check (bucket_id = 'raw');

create policy "phone can check raw runs"
  on storage.objects for select to authenticated
  using (bucket_id = 'raw');

create policy "phone can overwrite raw runs"
  on storage.objects for update to authenticated
  using (bucket_id = 'raw') with check (bucket_id = 'raw');

-- site is a public bucket, so anyone can read it by URL; only the service_role key
-- (used by process.py on your Mac or in GitHub Actions) can write to it.
