-- Synthetic rows for the isolated release rehearsal only. The same resource
-- id belongs to two tenants and must produce a different payload for each.
INSERT INTO public.platform_resources (tenant_id, kind, id, payload)
VALUES ('rehearsal-a', 'rehearsal', 'shared-id', '{"marker":"alpha"}'),
       ('rehearsal-b', 'rehearsal', 'shared-id', '{"marker":"beta"}');
