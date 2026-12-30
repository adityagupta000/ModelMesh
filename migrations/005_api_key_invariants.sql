BEGIN;
LOCK TABLE api_keys IN SHARE ROW EXCLUSIVE MODE;
DO $$
DECLARE
    ownerless bigint;
    revoked_null bigint;
    admin_null bigint;
    invalid_rate bigint;
BEGIN
    SELECT count(*) INTO ownerless FROM api_keys k LEFT JOIN users u ON k.user_id=u.id WHERE u.id IS NULL;
    SELECT count(*) INTO revoked_null FROM api_keys WHERE revoked IS NULL;
    SELECT count(*) INTO admin_null FROM api_keys WHERE is_admin IS NULL;
    SELECT count(*) INTO invalid_rate FROM api_keys WHERE rate_limit_per_min IS NULL OR rate_limit_per_min NOT BETWEEN 1 AND 1000;
    IF ownerless + revoked_null + admin_null + invalid_rate > 0 THEN
        RAISE EXCEPTION 'API key remediation required: ownerless=%, revoked_null=%, admin_null=%, invalid_rate=%',
            ownerless, revoked_null, admin_null, invalid_rate;
    END IF;
END $$;
ALTER TABLE api_keys
    ALTER COLUMN user_id SET NOT NULL,
    ALTER COLUMN revoked SET DEFAULT FALSE,
    ALTER COLUMN revoked SET NOT NULL,
    ALTER COLUMN is_admin SET DEFAULT FALSE,
    ALTER COLUMN is_admin SET NOT NULL,
    ALTER COLUMN rate_limit_per_min SET DEFAULT 60,
    ALTER COLUMN rate_limit_per_min SET NOT NULL;
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='api_keys'::regclass AND conname='api_keys_rate_limit_chk') THEN
        ALTER TABLE api_keys ADD CONSTRAINT api_keys_rate_limit_chk CHECK (rate_limit_per_min BETWEEN 1 AND 1000);
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS api_keys_active_user_idx ON api_keys(user_id) WHERE revoked = FALSE;
COMMIT;
