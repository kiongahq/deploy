-- Run only against the fresh restore in the disposable rehearsal cluster.
BEGIN;
DO $$
BEGIN
  IF current_database() <> 'rehearsal_restore' THEN
    RAISE EXCEPTION 'wrong rehearsal database';
  END IF;
  IF NOT EXISTS (
    SELECT FROM pg_class WHERE oid = 'public.platform_resources'::regclass
    AND relrowsecurity AND relforcerowsecurity
  ) THEN
    RAISE EXCEPTION 'restored platform_resources must enforce row security';
  END IF;
END $$;

-- The fixture's database owner is a superuser. Probe with an ordinary role.
CREATE ROLE rehearsal_client NOLOGIN NOSUPERUSER NOBYPASSRLS;
GRANT USAGE ON SCHEMA public TO rehearsal_client;
GRANT SELECT, INSERT ON public.platform_resources TO rehearsal_client;
SET LOCAL ROLE rehearsal_client;
DO $$
DECLARE
  expected record;
BEGIN
  FOR expected IN SELECT * FROM (VALUES
    ('rehearsal-a', 'alpha'), ('rehearsal-b', 'beta')
  ) AS fixtures(tenant, marker) LOOP
    PERFORM set_config('app.tenant_id', expected.tenant, true);
    IF (SELECT array_agg(payload) FROM public.platform_resources
        WHERE kind = 'rehearsal' AND id = 'shared-id')
       IS DISTINCT FROM ARRAY[jsonb_build_object('marker', expected.marker)] THEN
      RAISE EXCEPTION 'unexpected tenant data after restore';
    END IF;
  END LOOP;
  -- The last iteration selected tenant B. A same-tenant insert must work
  -- before we can treat a refused cross-tenant insert as evidence.
  INSERT INTO public.platform_resources (tenant_id, kind, id, payload)
    VALUES ('rehearsal-b', 'rehearsal', 'own', '{}');
  BEGIN
    INSERT INTO public.platform_resources (tenant_id, kind, id, payload)
      VALUES ('rehearsal-a', 'rehearsal', 'other', '{}');
    RAISE EXCEPTION 'cross-tenant insert succeeded after restore';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
END $$;
ROLLBACK;
\echo PASS restored platform resources preserve tenant reads and writes
