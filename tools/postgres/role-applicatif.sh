#!/bin/sh
# Rôle Postgres de l'API, du worker et du relais SMTP. Rejouable sans risque.
# Base neuve : lancé par l'image au premier démarrage. Base existante : voir
# docs/runbooks/mise-en-service.md.
set -eu
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v mdp="${SYNELIA_APP_DB_PASSWORD:?}" <<'SQL'
BEGIN;
SELECT 'CREATE ROLE synelia_app'
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'synelia_app') \gexec
ALTER ROLE synelia_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB PASSWORD :'mdp';
GRANT USAGE, CREATE ON SCHEMA public TO synelia_app;
-- Le démarrage crée les tables manquantes et pose les politiques : il faut les posséder.
SELECT format('ALTER TABLE public.%I OWNER TO synelia_app', tablename)
  FROM pg_tables
 WHERE schemaname = 'public' AND tablename <> 'audit' AND tableowner <> 'synelia_app' \gexec
-- Le journal d'audit reste au propriétaire de la base : l'application ajoute et relit.
SELECT format('ALTER TABLE public.audit OWNER TO %I', current_user)
 WHERE to_regclass('public.audit') IS NOT NULL \gexec
SELECT 'REVOKE ALL ON public.audit FROM synelia_app'
 WHERE to_regclass('public.audit') IS NOT NULL \gexec
SELECT 'GRANT SELECT, INSERT ON public.audit TO synelia_app'
 WHERE to_regclass('public.audit') IS NOT NULL \gexec
COMMIT;
SQL
