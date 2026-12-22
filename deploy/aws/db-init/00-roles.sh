#!/bin/sh
set -e
psql -v ON_ERROR_STOP=1 -U postgres -d nidahai -v api="$DB_API_PASSWORD" -v auth="$DB_AUTH_PASSWORD" <<'SQL'
create role anon nologin noinherit;
create role authenticated nologin noinherit;
create role service_role nologin noinherit bypassrls;
create role authenticator login noinherit password :'api';
grant anon, authenticated, service_role to authenticator;
create role supabase_auth_admin login noinherit createrole password :'auth';
create schema auth authorization supabase_auth_admin;
grant usage on schema auth to authenticated, service_role;
alter role supabase_auth_admin set search_path = auth;
revoke create on schema public from public;
grant usage on schema public to anon, authenticated, service_role;
alter default privileges in schema public grant select, insert, update, delete on tables to authenticated, service_role;
alter default privileges in schema public grant usage, select on sequences to authenticated, service_role;
alter default privileges in schema public revoke execute on functions from public;
alter default privileges in schema public grant execute on functions to authenticated, service_role;
SQL
