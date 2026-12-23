-- =====================================================================
-- Migration 001: lead file upload source
-- For databases created from rds_lead_schema.sql before FILE_UPLOAD
-- existed. New databases get these objects from rds_lead_schema.sql.
-- Change the search_path if the lead tables are not in "leadsource".
-- =====================================================================
BEGIN;

SET LOCAL search_path TO leadsource, public;

INSERT INTO lead_source (code, name, lead_table, scope_phase)
VALUES ('FILE_UPLOAD', 'Lead file upload', 'file_upload_lead', 'Extended - TBC')
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS file_upload_batch (
    upload_id          BIGSERIAL     PRIMARY KEY,
    file_name          VARCHAR(255),
    uploaded_by        VARCHAR(100),
    row_count          INTEGER       NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS file_upload_lead (
    lead_id            BIGSERIAL     PRIMARY KEY,
    lead_source_id     SMALLINT      NOT NULL REFERENCES lead_source,
    upload_id          BIGINT        REFERENCES file_upload_batch ON DELETE SET NULL,
    first_name         VARCHAR(100),
    last_name          VARCHAR(100),
    email              CITEXT        NOT NULL,
    phone              VARCHAR(50),
    address_line1      VARCHAR(255),
    address_line2      VARCHAR(255),
    city               VARCHAR(120),
    state              VARCHAR(120),
    country            VARCHAR(100),
    zip_code           VARCHAR(20),
    company_name       VARCHAR(255),
    job_title          VARCHAR(200),
    zoho_sync_status   zoho_sync_status NOT NULL DEFAULT 'pending',
    zoho_contact_id    VARCHAR(64),
    zoho_synced_at     TIMESTAMPTZ,
    zoho_sync_error    TEXT,
    raw_payload        JSONB,
    ingested_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ful_email ON file_upload_lead (email);
CREATE INDEX IF NOT EXISTS ix_ful_upload       ON file_upload_lead (upload_id);
CREATE INDEX IF NOT EXISTS ix_ful_zoho_pending ON file_upload_lead (zoho_sync_status) WHERE zoho_sync_status <> 'synced';

DROP TRIGGER IF EXISTS trg_fub_upd ON file_upload_batch;
CREATE TRIGGER trg_fub_upd BEFORE UPDATE ON file_upload_batch FOR EACH ROW EXECUTE FUNCTION set_updated_at();
DROP TRIGGER IF EXISTS trg_ful_upd ON file_upload_lead;
CREATE TRIGGER trg_ful_upd BEFORE UPDATE ON file_upload_lead  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE OR REPLACE VIEW v_campaign_contact AS
SELECT ls.code AS source_code, l.lead_id, l.email, l.first_name, l.last_name,
       l.phone, COALESCE(c.legal_name, l.company_name) AS company, l.job_title,
       COALESCE(c.city, NULL) AS city, l.country,
       l.zoho_sync_status, l.zoho_contact_id, l.ingested_at
FROM web_scraping_lead l
JOIN lead_source ls USING (lead_source_id)
LEFT JOIN web_scraping_company c USING (company_id)
UNION ALL
SELECT ls.code, l.lead_id, l.email, l.name, l.last_name,
       l.phone, NULL, NULL, NULL, NULL,
       l.zoho_sync_status, l.zoho_contact_id, l.ingested_at
FROM bitrix_lead l
JOIN lead_source ls USING (lead_source_id)
UNION ALL
SELECT ls.code, l.lead_id, l.email, l.first_name, l.last_name,
       l.phone, l.org, l.job_title, l.city, l.country,
       l.zoho_sync_status, l.zoho_contact_id, l.ingested_at
FROM zoom_webinar_registrant l
JOIN lead_source ls USING (lead_source_id)
UNION ALL
SELECT ls.code, l.lead_id, l.email, l.first_name, l.last_name,
       l.phone, l.company_name, l.job_title, l.city, l.country,
       l.zoho_sync_status, l.zoho_contact_id, l.ingested_at
FROM file_upload_lead l
JOIN lead_source ls USING (lead_source_id);

COMMIT;
