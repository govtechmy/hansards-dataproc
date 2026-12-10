BEGIN;
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '60s';

-- Existing rows receive the migration timestamp, not a reconstructed edit date.
ALTER TABLE public.api_author
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP;
ALTER TABLE public.api_author_history
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP;

-- Also handle a previous partial/manual addition of nullable timestamp columns.
UPDATE public.api_author SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL;
UPDATE public.api_author_history SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL;
ALTER TABLE public.api_author ALTER COLUMN updated_at SET DEFAULT CURRENT_TIMESTAMP,
    ALTER COLUMN updated_at SET NOT NULL;
ALTER TABLE public.api_author_history ALTER COLUMN updated_at SET DEFAULT CURRENT_TIMESTAMP,
    ALTER COLUMN updated_at SET NOT NULL;

CREATE OR REPLACE FUNCTION public.set_author_data_updated_at()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.updated_at := statement_timestamp();
    ELSIF (to_jsonb(NEW) - 'updated_at') IS DISTINCT FROM
          (to_jsonb(OLD) - 'updated_at') THEN
        NEW.updated_at := statement_timestamp();
    ELSE
        -- Identical imports, no-op updates, and timestamp-only writes preserve it.
        NEW.updated_at := OLD.updated_at;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS api_author_set_updated_at_trigger ON public.api_author;
CREATE TRIGGER api_author_set_updated_at_trigger
    BEFORE INSERT OR UPDATE ON public.api_author
    FOR EACH ROW EXECUTE FUNCTION public.set_author_data_updated_at();
DROP TRIGGER IF EXISTS api_author_history_set_updated_at_trigger ON public.api_author_history;
CREATE TRIGGER api_author_history_set_updated_at_trigger
    BEFORE INSERT OR UPDATE ON public.api_author_history
    FOR EACH ROW EXECUTE FUNCTION public.set_author_data_updated_at();

COMMENT ON COLUMN public.api_author.updated_at IS
    'Insertion or last data change time; existing rows initially stamped at migration. No-op updates preserve it.';
COMMENT ON COLUMN public.api_author_history.updated_at IS
    'Insertion or last data change time for this row only; existing rows initially stamped at migration. No-op updates preserve it.';
COMMIT;
