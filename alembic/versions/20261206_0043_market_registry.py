"""Create and seed the country registry and effective market policy schema."""

from alembic import op

revision = "20261206_0043"
down_revision = "20261206_0042"
branch_labels = None
depends_on = None

_REFERENCE_DDL = (
    """CREATE TABLE market.locale (
        locale_code varchar(12) PRIMARY KEY,
        language_code varchar(8) NOT NULL,
        language_name varchar(100) NOT NULL,
        native_name varchar(100) NOT NULL,
        direction char(3) NOT NULL CHECK (direction IN ('LTR', 'RTL')),
        status varchar(20) NOT NULL
    )""",
    """CREATE TABLE market.currency (
        currency_code char(3) PRIMARY KEY CHECK (currency_code ~ '^[A-Z]{3}$'),
        name varchar(100) NOT NULL,
        symbol varchar(12) NOT NULL,
        minor_unit smallint NOT NULL CHECK (minor_unit BETWEEN 0 AND 4),
        rounding_increment numeric(19,4) NOT NULL CHECK (rounding_increment > 0),
        status varchar(20) NOT NULL
    )""",
    """CREATE TABLE market.country (
        country_id uuid PRIMARY KEY,
        code char(2) NOT NULL UNIQUE CHECK (code ~ '^[A-Z]{2}$'),
        name varchar(100) NOT NULL,
        default_locale_code varchar(12) NOT NULL REFERENCES market.locale,
        default_currency_code char(3) NOT NULL REFERENCES market.currency,
        timezone varchar(64) NOT NULL,
        phone_country_code varchar(8) NOT NULL CHECK (phone_country_code ~ '^[+][0-9]+$'),
        status varchar(20) NOT NULL CHECK (status IN ('DRAFT', 'ACTIVE', 'SUSPENDED')),
        checkout_enabled boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE market.country_locale (
        country_id uuid REFERENCES market.country,
        locale_code varchar(12) REFERENCES market.locale,
        is_default boolean NOT NULL DEFAULT false,
        is_enabled boolean NOT NULL DEFAULT true,
        sort_order smallint NOT NULL DEFAULT 0,
        PRIMARY KEY (country_id, locale_code),
        CHECK (NOT is_default OR is_enabled)
    )""",
    """CREATE UNIQUE INDEX uq_market_default_locale
        ON market.country_locale (country_id) WHERE is_default""",
    """CREATE TABLE market.country_currency (
        country_id uuid REFERENCES market.country,
        currency_code char(3) REFERENCES market.currency,
        currency_role varchar(20) CHECK (currency_role IN ('TRANSACTION','DISPLAY','SETTLEMENT')),
        is_default boolean NOT NULL DEFAULT false,
        enabled boolean NOT NULL DEFAULT true,
        PRIMARY KEY (country_id, currency_code, currency_role),
        CHECK (NOT is_default OR enabled)
    )""",
    """CREATE UNIQUE INDEX uq_market_default_currency_role
        ON market.country_currency (country_id, currency_role) WHERE is_default""",
    """CREATE TABLE market.fx_rate (
        fx_rate_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        base_currency char(3) NOT NULL REFERENCES market.currency,
        quote_currency char(3) NOT NULL REFERENCES market.currency,
        rate numeric(24,10) NOT NULL CHECK (rate > 0),
        provider varchar(64) NOT NULL,
        effective_at timestamptz NOT NULL,
        expires_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK (base_currency <> quote_currency),
        CHECK (expires_at IS NULL OR expires_at > effective_at),
        UNIQUE (base_currency, quote_currency, effective_at, provider)
    )""",
)

_POLICY_DDL = (
    """CREATE TABLE market.country_policy (
        country_policy_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        country_id uuid NOT NULL REFERENCES market.country,
        policy_type varchar(64) NOT NULL,
        version int NOT NULL CHECK (version > 0),
        payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
        effective_from timestamptz NOT NULL,
        effective_to timestamptz,
        status varchar(20) NOT NULL CHECK (status IN ('DRAFT','APPROVED','ACTIVE','RETIRED')),
        created_by uuid NOT NULL REFERENCES iam.user_account,
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK (effective_to IS NULL OR effective_to > effective_from),
        UNIQUE (country_id, policy_type, version)
    )""",
    """CREATE INDEX ix_market_active_policy
        ON market.country_policy (country_id, policy_type, effective_from DESC)
        WHERE status = 'ACTIVE'""",
    """CREATE TABLE market.geography_area (
        geography_area_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        country_id uuid NOT NULL REFERENCES market.country,
        parent_id uuid,
        area_type varchar(32) NOT NULL,
        code varchar(64),
        name varchar(160) NOT NULL,
        localized_names jsonb,
        postal_code_pattern varchar(128),
        latitude numeric(10,7) CHECK (latitude BETWEEN -90 AND 90),
        longitude numeric(10,7) CHECK (longitude BETWEEN -180 AND 180),
        status varchar(20) NOT NULL,
        sort_order int NOT NULL DEFAULT 0,
        UNIQUE (country_id, geography_area_id),
        FOREIGN KEY (country_id, parent_id)
            REFERENCES market.geography_area (country_id, geography_area_id),
        CHECK (parent_id IS DISTINCT FROM geography_area_id)
    )""",
    """CREATE TABLE market.tax_rule (
        tax_rule_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        country_id uuid NOT NULL REFERENCES market.country,
        category_id uuid REFERENCES catalog.category,
        vendor_id uuid REFERENCES vendor.vendor,
        tax_type varchar(32) NOT NULL,
        rate numeric(9,6) NOT NULL CHECK (rate >= 0),
        price_includes_tax boolean NOT NULL,
        effective_from timestamptz NOT NULL,
        effective_to timestamptz,
        status varchar(20) NOT NULL,
        CHECK (effective_to IS NULL OR effective_to > effective_from)
    )""",
    """CREATE TABLE market.feature_flag (
        feature_flag_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        key varchar(100) NOT NULL,
        scope_type varchar(20) NOT NULL CHECK (scope_type IN ('GLOBAL','COUNTRY','VENDOR','USER')),
        scope_id uuid,
        enabled boolean NOT NULL,
        configuration jsonb,
        effective_from timestamptz,
        effective_to timestamptz,
        created_by uuid NOT NULL REFERENCES iam.user_account,
        CHECK ((scope_type = 'GLOBAL') = (scope_id IS NULL)),
        CHECK (effective_to IS NULL OR effective_from IS NULL OR effective_to > effective_from)
    )""",
)

_REFERENCE_SEED = (
    """INSERT INTO market.locale VALUES
        ('ne', 'ne', 'Nepali', 'नेपाली', 'LTR', 'ACTIVE'),
        ('ne-NP', 'ne', 'Nepali', 'नेपाली', 'LTR', 'ACTIVE'),
        ('en', 'en', 'English', 'English', 'LTR', 'ACTIVE'),
        ('en-US', 'en', 'English', 'English', 'LTR', 'ACTIVE'),
        ('en-NP', 'en', 'English', 'English', 'LTR', 'ACTIVE'),
        ('en-AE', 'en', 'English', 'English', 'LTR', 'ACTIVE'),
        ('ar-AE', 'ar', 'Arabic', 'العربية', 'RTL', 'ACTIVE'),
        ('vi', 'vi', 'Vietnamese', 'Tiếng Việt', 'LTR', 'ACTIVE'),
        ('vi-VN', 'vi', 'Vietnamese', 'Tiếng Việt', 'LTR', 'ACTIVE'),
        ('en-VN', 'en', 'English', 'English', 'LTR', 'ACTIVE'),
        ('km', 'km', 'Khmer', 'ខ្មែរ', 'LTR', 'ACTIVE'),
        ('km-KH', 'km', 'Khmer', 'ខ្មែរ', 'LTR', 'ACTIVE'),
        ('en-KH', 'en', 'English', 'English', 'LTR', 'ACTIVE')""",
    """INSERT INTO market.currency VALUES
        ('NPR', 'Nepalese Rupee', 'रु', 2, 0.01, 'ACTIVE'),
        ('AED', 'UAE Dirham', 'د.إ', 2, 0.01, 'ACTIVE'),
        ('VND', 'Vietnamese Dong', '₫', 0, 1, 'ACTIVE'),
        ('KHR', 'Cambodian Riel', '៛', 2, 0.01, 'ACTIVE'),
        ('USD', 'US Dollar', '$', 2, 0.01, 'ACTIVE')""",
    """INSERT INTO market.country
        (country_id, code, name, default_locale_code, default_currency_code, timezone,
         phone_country_code, status)
        VALUES
        ('4e500000-0000-0000-0000-000000000000', 'NP', 'Nepal',
         'ne', 'NPR', 'Asia/Kathmandu', '+977', 'ACTIVE'),
        ('41450000-0000-0000-0000-000000000000', 'AE', 'United Arab Emirates',
         'en', 'AED', 'Asia/Dubai', '+971', 'ACTIVE'),
        ('564e0000-0000-0000-0000-000000000000', 'VN', 'Vietnam',
         'vi', 'VND', 'Asia/Ho_Chi_Minh', '+84', 'ACTIVE'),
        ('4b480000-0000-0000-0000-000000000000', 'KH', 'Cambodia',
         'km', 'KHR', 'Asia/Phnom_Penh', '+855', 'ACTIVE')""",
    """INSERT INTO market.country_locale (country_id, locale_code, is_default, sort_order)
        SELECT country_id, locale_code, locale_code = default_locale_code, ordering
        FROM market.country JOIN (VALUES
            ('NP','ne',0), ('NP','ne-NP',1), ('NP','en-NP',2), ('NP','en',3), ('NP','en-US',4),
            ('AE','en',0), ('AE','ar-AE',1), ('AE','en-AE',2), ('AE','en-US',3),
            ('VN','vi',0), ('VN','vi-VN',1), ('VN','en-VN',2), ('VN','en',3), ('VN','en-US',4),
            ('KH','km',0), ('KH','km-KH',1), ('KH','en-KH',2), ('KH','en',3), ('KH','en-US',4)
        ) AS enabled(market_code, locale_code, ordering) ON code = market_code""",
    """INSERT INTO market.country_currency (country_id, currency_code, currency_role, is_default)
        SELECT country_id, default_currency_code, role, true FROM market.country
        CROSS JOIN (VALUES ('TRANSACTION'), ('DISPLAY'), ('SETTLEMENT')) AS roles(role)""",
)

_GRANT_RUNTIME = """
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sukilo_runtime') THEN
        GRANT USAGE ON SCHEMA market TO sukilo_runtime;
        GRANT SELECT ON ALL TABLES IN SCHEMA market TO sukilo_runtime;
    END IF;
END $$;
"""


def upgrade() -> None:
    """Create the ten market tables and seed the supported country selector."""
    op.execute("CREATE SCHEMA market")
    for sql in (*_REFERENCE_DDL, *_POLICY_DDL, *_REFERENCE_SEED, _GRANT_RUNTIME):
        op.execute(sql)


def downgrade() -> None:
    """Drop the market tables in dependency order."""
    for table in (
        "feature_flag", "tax_rule", "geography_area", "country_policy", "fx_rate",
        "country_currency", "country_locale", "country", "currency", "locale",
    ):
        op.drop_table(table, schema="market")
    op.execute("DROP SCHEMA market")
