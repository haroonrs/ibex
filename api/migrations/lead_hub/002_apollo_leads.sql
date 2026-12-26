-- =====================================================================
-- Migration 002: Apollo.io lead source
-- For databases created from rds_lead_schema.sql before APOLLO existed.
-- New databases get these objects from rds_lead_schema.sql.
-- Run by hand, after 001. Change the search_path if the lead tables are
-- not in "leadsource".
-- =====================================================================
BEGIN;

SET LOCAL search_path TO leadsource, public;

INSERT INTO lead_source (code, name, lead_table, scope_phase)
VALUES ('APOLLO', 'Apollo.io', 'apollo_lead', 'Extended - TBC')
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS apollo_lead (
    lead_id            BIGSERIAL     PRIMARY KEY,
    lead_source_id     SMALLINT      NOT NULL REFERENCES lead_source,
    origin             VARCHAR(20)   NOT NULL CHECK (origin IN ('search', 'saved_contact')),
    apollo_person_id   VARCHAR(64),
    apollo_contact_id  VARCHAR(64),
    first_name         VARCHAR(100),
    last_name          VARCHAR(100),
    email              CITEXT        NOT NULL,
    email_status       VARCHAR(40),
    phone              VARCHAR(50),
    job_title          VARCHAR(200),
    seniority          VARCHAR(50),
    linkedin_url       VARCHAR(500),
    company_name       VARCHAR(255),
    company_domain     VARCHAR(255),
    industry           VARCHAR(200),
    city               VARCHAR(120),
    state              VARCHAR(120),
    country            VARCHAR(100),
    zoho_sync_status   zoho_sync_status NOT NULL DEFAULT 'pending',
    zoho_contact_id    VARCHAR(64),
    zoho_synced_at     TIMESTAMPTZ,
    zoho_sync_error    TEXT,
    raw_payload        JSONB,
    ingested_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_apl_email ON apollo_lead (email);
CREATE INDEX IF NOT EXISTS ix_apl_person       ON apollo_lead (apollo_person_id);
CREATE INDEX IF NOT EXISTS ix_apl_zoho_pending ON apollo_lead (zoho_sync_status) WHERE zoho_sync_status <> 'synced';

DROP TRIGGER IF EXISTS trg_apl_upd ON apollo_lead;
CREATE TRIGGER trg_apl_upd BEFORE UPDATE ON apollo_lead FOR EACH ROW EXECUTE FUNCTION set_updated_at();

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
JOIN lead_source ls USING (lead_source_id)
UNION ALL
SELECT ls.code, l.lead_id, l.email, l.first_name, l.last_name,
       l.phone, l.company_name, l.job_title, l.city, l.country,
       l.zoho_sync_status, l.zoho_contact_id, l.ingested_at
FROM apollo_lead l
JOIN lead_source ls USING (lead_source_id);

COMMIT;
