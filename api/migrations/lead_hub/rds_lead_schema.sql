-- =====================================================================
-- Central Lead Database (AWS RDS for PostgreSQL)
-- Sources: Web lead sourcing, Bitrix24, Zoom webinars  ->  Zoho Campaigns
-- =====================================================================

CREATE EXTENSION IF NOT EXISTS citext;   -- case-insensitive email matching

-- Shared enum for the outbound sync to Zoho Campaigns
CREATE TYPE zoho_sync_status AS ENUM ('pending', 'synced', 'failed', 'skipped');

-- Keeps updated_at current on every table
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------
-- 1. LEAD SOURCE (lookup / registry of every feed into RDS)
-- ---------------------------------------------------------------------
CREATE TABLE lead_source (
    lead_source_id     SMALLSERIAL  PRIMARY KEY,
    code               VARCHAR(40)  NOT NULL UNIQUE,     -- WEB_SCRAPING, BITRIX24, ZOOM_WEBINAR
    name               VARCHAR(100) NOT NULL,
    description        TEXT,
    lead_table         VARCHAR(63)  NOT NULL,            -- physical table holding this source's leads
    scope_phase        VARCHAR(40),                      -- 'Phase 1', 'Extended - TBC'
    is_active          BOOLEAN      NOT NULL DEFAULT TRUE,
    last_ingested_at   TIMESTAMPTZ,                      -- watermark for incremental pulls
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ  NOT NULL DEFAULT now()
);

INSERT INTO lead_source (code, name, lead_table, scope_phase) VALUES
  ('WEB_SCRAPING', 'Web lead sourcing',       'web_scraping_lead',       'Phase 1'),
  ('BITRIX24',     'Bitrix24 leads download', 'bitrix_lead',             'Extended - TBC'),
  ('ZOOM_WEBINAR', 'Zoom webinar leads',      'zoom_webinar_registrant', 'Extended - TBC'),
  ('FILE_UPLOAD',  'Lead file upload',        'file_upload_lead',        'Extended - TBC'),
  ('APOLLO',       'Apollo.io',               'apollo_lead',             'Extended - TBC');

-- ---------------------------------------------------------------------
-- 2. WEB SCRAPING LEADS
--    company_details is normalised into its own table so one company
--    is stored once and shared by every contact scraped from it.
-- ---------------------------------------------------------------------
CREATE TABLE web_scraping_company (
    company_id         BIGSERIAL     PRIMARY KEY,
    legal_name         VARCHAR(255),
    company_type       VARCHAR(100),
    industry           VARCHAR(150),
    category           VARCHAR(150),
    subcategory        VARCHAR(150),
    description        TEXT,
    website            VARCHAR(500),
    domain             VARCHAR(255),
    phone              VARCHAR(50),
    email              CITEXT,
    address            VARCHAR(500),
    city               VARCHAR(120),
    state              VARCHAR(120),
    postal_code        VARCHAR(20),
    country            VARCHAR(100),
    latitude           NUMERIC(9,6),
    longitude          NUMERIC(9,6),
    employee_count     INTEGER,
    employee_range     VARCHAR(50),
    revenue_range      VARCHAR(50),
    year_founded       SMALLINT,
    rating             NUMERIC(3,2),
    review_count       INTEGER,
    google_place_id    VARCHAR(255)  UNIQUE,
    created_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ux_wsc_domain ON web_scraping_company (lower(domain)) WHERE domain IS NOT NULL;

CREATE TABLE web_scraping_lead (
    lead_id            BIGSERIAL     PRIMARY KEY,
    lead_source_id     SMALLINT      NOT NULL REFERENCES lead_source,
    company_id         BIGINT        REFERENCES web_scraping_company ON DELETE SET NULL,
    lead_type          VARCHAR(20)   NOT NULL DEFAULT 'individual'
                       CHECK (lead_type IN ('individual', 'company')),
    source_site        VARCHAR(255),                     -- JSON "lead_source" (site / directory scraped)
    first_name         VARCHAR(100),
    last_name          VARCHAR(100),
    company_name       VARCHAR(255),
    email              CITEXT,
    phone              VARCHAR(50),
    job_title          VARCHAR(200),
    country            VARCHAR(100),
    status             VARCHAR(30)   NOT NULL DEFAULT 'new',
    owner              VARCHAR(100),
    -- Zoho Campaigns sync
    zoho_sync_status   zoho_sync_status NOT NULL DEFAULT 'pending',
    zoho_contact_id    VARCHAR(64),
    zoho_synced_at     TIMESTAMPTZ,
    zoho_sync_error    TEXT,
    -- audit
    raw_payload        JSONB,
    ingested_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ux_wsl_email   ON web_scraping_lead (email) WHERE email IS NOT NULL;
CREATE INDEX ix_wsl_company        ON web_scraping_lead (company_id);
CREATE INDEX ix_wsl_zoho_pending   ON web_scraping_lead (zoho_sync_status) WHERE zoho_sync_status <> 'synced';

-- ---------------------------------------------------------------------
-- 3. BITRIX24 LEADS
-- ---------------------------------------------------------------------
CREATE TABLE bitrix_lead (
    lead_id                BIGSERIAL     PRIMARY KEY,
    lead_source_id         SMALLINT      NOT NULL REFERENCES lead_source,
    bitrix_lead_id         BIGINT        NOT NULL UNIQUE,   -- "id"
    created_time           TIMESTAMPTZ   NOT NULL,          -- "createdTime" (stored in UTC)
    assigned_by_id         INTEGER,                         -- "assignedById"
    stage_id               VARCHAR(50),                     -- "stageId" e.g. IN_PROCESS, UC_OJFJMS
    opportunity            NUMERIC(14,2) DEFAULT 0,
    source_id              VARCHAR(50),                     -- "sourceId" e.g. CALL, AI CALLING, WEB
    source_description     TEXT,
    title                  VARCHAR(500),
    name                   VARCHAR(100),
    last_name              VARCHAR(100),
    webform_id             INTEGER,                         -- 0 = not a web form
    is_manual_opportunity  BOOLEAN       DEFAULT FALSE,     -- "Y"/"N" converted
    category               VARCHAR(50),                     -- Call, AI call, Website ...
    category_type          VARCHAR(50),                     -- call, ai_call, web_form ...
    -- Not in the current payload; needed for Zoho (Bitrix EMAIL / PHONE multi-fields)
    email                  CITEXT,
    phone                  VARCHAR(50),
    -- Zoho Campaigns sync
    zoho_sync_status       zoho_sync_status NOT NULL DEFAULT 'pending',
    zoho_contact_id        VARCHAR(64),
    zoho_synced_at         TIMESTAMPTZ,
    zoho_sync_error        TEXT,
    -- audit
    raw_payload            JSONB,
    ingested_at            TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE INDEX ix_bl_created        ON bitrix_lead (created_time);
CREATE INDEX ix_bl_stage          ON bitrix_lead (stage_id);
CREATE INDEX ix_bl_email          ON bitrix_lead (email);
CREATE INDEX ix_bl_zoho_pending   ON bitrix_lead (zoho_sync_status) WHERE zoho_sync_status <> 'synced';

-- ---------------------------------------------------------------------
-- 4. ZOOM WEBINAR LEADS
--    Webinar header + one row per registrant (registration form data).
-- ---------------------------------------------------------------------
CREATE TABLE zoom_webinar (
    webinar_pk         BIGSERIAL     PRIMARY KEY,
    webinar_id         BIGINT        NOT NULL,              -- Zoom webinar ID
    occurrence_id      VARCHAR(50)   NOT NULL DEFAULT '',   -- recurring webinars; '' if single
    webinar_uuid       VARCHAR(100),
    topic              VARCHAR(300),
    start_time         TIMESTAMPTZ,
    duration_minutes   INTEGER,
    timezone           VARCHAR(64),
    host_email         CITEXT,
    created_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    UNIQUE (webinar_id, occurrence_id)
);

CREATE TABLE zoom_webinar_registrant (
    lead_id                   BIGSERIAL     PRIMARY KEY,
    lead_source_id            SMALLINT      NOT NULL REFERENCES lead_source,
    webinar_pk                BIGINT        NOT NULL REFERENCES zoom_webinar ON DELETE CASCADE,
    registrant_id             VARCHAR(100)  NOT NULL,       -- Zoom "id"
    email                     CITEXT        NOT NULL,
    first_name                VARCHAR(100),
    last_name                 VARCHAR(100),
    address                   VARCHAR(500),
    city                      VARCHAR(120),
    state                     VARCHAR(120),
    zip                       VARCHAR(20),
    country                   CHAR(2),                      -- ISO 2-letter code
    phone                     VARCHAR(50),
    industry                  VARCHAR(150),
    org                       VARCHAR(255),
    job_title                 VARCHAR(200),
    purchasing_time_frame     VARCHAR(100),
    role_in_purchase_process  VARCHAR(100),
    no_of_employees           VARCHAR(50),
    comments                  TEXT,
    custom_questions          JSONB         NOT NULL DEFAULT '[]',  -- [{"title":..,"value":..}]
    language                  VARCHAR(10),
    status                    VARCHAR(20)   CHECK (status IN ('approved','pending','denied')),
    registered_at             TIMESTAMPTZ,                  -- Zoom "create_time"
    join_url                  VARCHAR(1000),
    -- filled later from the webinar participants report
    attended                  BOOLEAN,
    attendance_minutes        INTEGER,
    -- Zoho Campaigns sync
    zoho_sync_status          zoho_sync_status NOT NULL DEFAULT 'pending',
    zoho_contact_id           VARCHAR(64),
    zoho_synced_at            TIMESTAMPTZ,
    zoho_sync_error           TEXT,
    -- audit
    raw_payload               JSONB,
    ingested_at               TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at                TIMESTAMPTZ   NOT NULL DEFAULT now(),
    UNIQUE (webinar_pk, registrant_id)
);
CREATE INDEX ix_zwr_email          ON zoom_webinar_registrant (email);
CREATE INDEX ix_zwr_custom_q       ON zoom_webinar_registrant USING GIN (custom_questions);
CREATE INDEX ix_zwr_zoho_pending   ON zoom_webinar_registrant (zoho_sync_status) WHERE zoho_sync_status <> 'synced';

-- ---------------------------------------------------------------------
-- 5. FILE UPLOAD LEADS
--    One row per uploaded file + one row per lead in it (CSV template:
--    samples/lead-upload-template.csv).
-- ---------------------------------------------------------------------
CREATE TABLE file_upload_batch (
    upload_id          BIGSERIAL     PRIMARY KEY,
    file_name          VARCHAR(255),
    uploaded_by        VARCHAR(100),
    row_count          INTEGER       NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);

CREATE TABLE file_upload_lead (
    lead_id            BIGSERIAL     PRIMARY KEY,
    lead_source_id     SMALLINT      NOT NULL REFERENCES lead_source,
    upload_id          BIGINT        REFERENCES file_upload_batch ON DELETE SET NULL,  -- latest upload containing this lead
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
    -- Zoho Campaigns sync
    zoho_sync_status   zoho_sync_status NOT NULL DEFAULT 'pending',
    zoho_contact_id    VARCHAR(64),
    zoho_synced_at     TIMESTAMPTZ,
    zoho_sync_error    TEXT,
    -- audit
    raw_payload        JSONB,
    ingested_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ux_ful_email   ON file_upload_lead (email);
CREATE INDEX ix_ful_upload         ON file_upload_lead (upload_id);
CREATE INDEX ix_ful_zoho_pending   ON file_upload_lead (zoho_sync_status) WHERE zoho_sync_status <> 'synced';

-- ---------------------------------------------------------------------
-- 5b. APOLLO.IO LEADS
--     People found in Apollo (origin 'search', email revealed with credits)
--     or contacts saved in the Apollo account (origin 'saved_contact').
-- ---------------------------------------------------------------------
CREATE TABLE apollo_lead (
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
    -- Zoho Campaigns sync
    zoho_sync_status   zoho_sync_status NOT NULL DEFAULT 'pending',
    zoho_contact_id    VARCHAR(64),
    zoho_synced_at     TIMESTAMPTZ,
    zoho_sync_error    TEXT,
    -- audit
    raw_payload        JSONB,
    ingested_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ux_apl_email   ON apollo_lead (email);
CREATE INDEX ix_apl_person         ON apollo_lead (apollo_person_id);
CREATE INDEX ix_apl_zoho_pending   ON apollo_lead (zoho_sync_status) WHERE zoho_sync_status <> 'synced';

-- updated_at triggers
CREATE TRIGGER trg_ls_upd   BEFORE UPDATE ON lead_source             FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_wsc_upd  BEFORE UPDATE ON web_scraping_company    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_wsl_upd  BEFORE UPDATE ON web_scraping_lead       FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_bl_upd   BEFORE UPDATE ON bitrix_lead             FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_zw_upd   BEFORE UPDATE ON zoom_webinar            FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_zwr_upd  BEFORE UPDATE ON zoom_webinar_registrant FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_fub_upd  BEFORE UPDATE ON file_upload_batch       FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_ful_upd  BEFORE UPDATE ON file_upload_lead        FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_apl_upd  BEFORE UPDATE ON apollo_lead             FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------------------------------------------------------------------
-- 6. UNIFIED VIEW -> what the Zoho Campaigns sync job reads
-- ---------------------------------------------------------------------
CREATE VIEW v_campaign_contact AS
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
