-- FaktuPro SaaS — schéma PostgreSQL 15+ (cible de migration, voir tools/migrate_sqlite_to_postgres.py)
-- Les horodatages restent stockés en texte UTC "YYYY-MM-DD HH:MM:SS" pour rester compatibles
-- avec les requêtes applicatives existantes.

CREATE OR REPLACE FUNCTION faktupro_utc_now() RETURNS TEXT AS $$
    SELECT to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
$$ LANGUAGE sql STABLE;

CREATE OR REPLACE FUNCTION faktupro_round(x DOUBLE PRECISION) RETURNS BIGINT AS $$
    SELECT CAST(ROUND(x::numeric) AS BIGINT)
$$ LANGUAGE sql IMMUTABLE;

CREATE TABLE IF NOT EXISTS plans (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    price_monthly BIGINT NOT NULL DEFAULT 0 CHECK (price_monthly >= 0),
    price_yearly BIGINT NOT NULL DEFAULT 0 CHECK (price_yearly >= 0),
    max_users INTEGER,
    max_clients INTEGER,
    max_products INTEGER,
    max_invoices_month INTEGER,
    multi_currency INTEGER NOT NULL DEFAULT 0 CHECK (multi_currency IN (0, 1)),
    advanced_reports INTEGER NOT NULL DEFAULT 0 CHECK (advanced_reports IN (0, 1)),
    exports INTEGER NOT NULL DEFAULT 1 CHECK (exports IN (0, 1)),
    support_level TEXT NOT NULL DEFAULT 'email',
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS currencies (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    decimals INTEGER NOT NULL DEFAULT 2 CHECK (decimals >= 0 AND decimals <= 4),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS users (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'agent' CHECK (role IN ('admin', 'agent', 'manager', 'cashier')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    session_epoch INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    last_login TEXT,
    is_superadmin INTEGER NOT NULL DEFAULT 0 CHECK (is_superadmin IN (0, 1)),
    email_verified_at TEXT,
    last_company_id BIGINT,
    totp_enabled INTEGER NOT NULL DEFAULT 0 CHECK (totp_enabled IN (0, 1)),
    totp_secret TEXT NOT NULL DEFAULT '',
    totp_confirmed_at TEXT,
    totp_last_step BIGINT NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_lower ON users (LOWER(email));

CREATE TABLE IF NOT EXISTS companies (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    legal_form TEXT NOT NULL DEFAULT '',
    base_currency TEXT NOT NULL DEFAULT 'XOF',
    country TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'Africa/Dakar',
    locale TEXT NOT NULL DEFAULT 'fr',
    owner_user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_companies_slug_lower ON companies (LOWER(slug));

CREATE TABLE IF NOT EXISTS memberships (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'agent' CHECK (role IN ('admin', 'agent', 'manager', 'cashier')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    UNIQUE (company_id, user_id)
);

CREATE TABLE IF NOT EXISTS settings (
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (company_id, key)
);

CREATE TABLE IF NOT EXISTS company_currencies (
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    currency_code TEXT NOT NULL REFERENCES currencies(code),
    rate_to_base DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK (rate_to_base > 0),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    PRIMARY KEY (company_id, currency_code)
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
    plan_code TEXT NOT NULL REFERENCES plans(code),
    status TEXT NOT NULL DEFAULT 'trialing'
        CHECK (status IN ('trialing', 'active', 'past_due', 'suspended', 'cancelled')),
    billing_cycle TEXT NOT NULL DEFAULT 'monthly' CHECK (billing_cycle IN ('monthly', 'yearly')),
    trial_ends_at TEXT,
    current_period_start TEXT,
    current_period_end TEXT,
    cancel_at_period_end INTEGER NOT NULL DEFAULT 0 CHECK (cancel_at_period_end IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS billing_transactions (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    subscription_id BIGINT REFERENCES subscriptions(id) ON DELETE SET NULL,
    reference TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL DEFAULT 'manual',
    provider_ref TEXT NOT NULL DEFAULT '',
    plan_code TEXT NOT NULL REFERENCES plans(code),
    billing_cycle TEXT NOT NULL DEFAULT 'monthly' CHECK (billing_cycle IN ('monthly', 'yearly')),
    amount BIGINT NOT NULL CHECK (amount >= 0),
    currency_code TEXT NOT NULL DEFAULT 'XOF',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'paid', 'failed', 'cancelled')),
    checkout_url TEXT NOT NULL DEFAULT '',
    paid_at TEXT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS clients (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    ninea TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    credit_limit BIGINT NOT NULL DEFAULT 0,
    reminders_off INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS products (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    sku TEXT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL DEFAULT 'pièce',
    price BIGINT NOT NULL DEFAULT 0 CHECK (price >= 0),
    cost BIGINT NOT NULL DEFAULT 0 CHECK (cost >= 0),
    stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),
    stock_alert INTEGER NOT NULL DEFAULT 5 CHECK (stock_alert >= 0),
    is_service INTEGER NOT NULL DEFAULT 0 CHECK (is_service IN (0, 1)),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    is_public INTEGER NOT NULL DEFAULT 0 CHECK (is_public IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_products_company_sku_lower
    ON products (company_id, LOWER(sku)) WHERE sku IS NOT NULL AND sku <> '';

CREATE TABLE IF NOT EXISTS invoices (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    number TEXT NOT NULL,
    client_id BIGINT NOT NULL REFERENCES clients(id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'sent', 'partial', 'paid', 'cancelled')),
    issue_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    subtotal BIGINT NOT NULL DEFAULT 0 CHECK (subtotal >= 0),
    discount BIGINT NOT NULL DEFAULT 0 CHECK (discount >= 0),
    tax_rate DOUBLE PRECISION NOT NULL DEFAULT 18 CHECK (tax_rate >= 0 AND tax_rate <= 100),
    tax_amount BIGINT NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
    total BIGINT NOT NULL DEFAULT 0 CHECK (total >= 0),
    amount_paid BIGINT NOT NULL DEFAULT 0 CHECK (amount_paid >= 0),
    currency_code TEXT NOT NULL DEFAULT 'XOF',
    exchange_rate DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK (exchange_rate > 0),
    snapshot TEXT,
    created_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    sent_at TEXT,
    cancelled_at TEXT,
    UNIQUE (company_id, number)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_id_company ON invoices(id, company_id);

CREATE TABLE IF NOT EXISTS invoice_items (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    product_id BIGINT REFERENCES products(id) ON DELETE SET NULL,
    description TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price BIGINT NOT NULL CHECK (unit_price >= 0),
    line_total BIGINT NOT NULL CHECK (line_total >= 0),
    position INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS quotes (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    number TEXT NOT NULL,
    client_id BIGINT NOT NULL REFERENCES clients(id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'accepted', 'refused', 'converted')),
    issue_date TEXT NOT NULL,
    valid_until TEXT,
    notes TEXT NOT NULL DEFAULT '',
    subtotal BIGINT NOT NULL DEFAULT 0 CHECK (subtotal >= 0),
    discount BIGINT NOT NULL DEFAULT 0 CHECK (discount >= 0),
    tax_rate DOUBLE PRECISION NOT NULL DEFAULT 18 CHECK (tax_rate >= 0 AND tax_rate <= 100),
    tax_amount BIGINT NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
    total BIGINT NOT NULL DEFAULT 0 CHECK (total >= 0),
    currency_code TEXT NOT NULL DEFAULT 'XOF',
    exchange_rate DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK (exchange_rate > 0),
    created_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    accepted_at TEXT,
    refused_at TEXT,
    converted_at TEXT,
    invoice_id BIGINT,
    UNIQUE (company_id, number),
    CHECK (valid_until IS NULL OR valid_until >= issue_date),
    CHECK ((status = 'converted' AND invoice_id IS NOT NULL) OR (status <> 'converted' AND invoice_id IS NULL)),
    FOREIGN KEY (invoice_id, company_id) REFERENCES invoices(id, company_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS quote_items (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    quote_id BIGINT NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
    product_id BIGINT REFERENCES products(id) ON DELETE SET NULL,
    description TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price BIGINT NOT NULL CHECK (unit_price >= 0),
    line_total BIGINT NOT NULL CHECK (line_total >= 0),
    position INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS payments (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    amount BIGINT NOT NULL CHECK (amount > 0),
    currency_code TEXT NOT NULL DEFAULT 'XOF',
    method TEXT NOT NULL,
    reference TEXT NOT NULL DEFAULT '',
    paid_at TEXT NOT NULL,
    idempotency_key TEXT,
    created_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS activity_log (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT REFERENCES companies(id) ON DELETE CASCADE,
    user_id BIGINT,
    user_name TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    entity TEXT NOT NULL DEFAULT '',
    entity_id BIGINT,
    details TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS invitations (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'agent' CHECK (role IN ('admin', 'agent', 'manager', 'cashier')),
    token_hash TEXT NOT NULL UNIQUE,
    invited_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    expires_at TEXT NOT NULL,
    accepted_at TEXT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);
CREATE INDEX IF NOT EXISTS idx_invitations_company_email ON invitations (company_id, LOWER(email));

CREATE TABLE IF NOT EXISTS login_attempts (
    id BIGSERIAL PRIMARY KEY,
    scope_key TEXT NOT NULL,
    attempted_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS email_outbox (
    id BIGSERIAL PRIMARY KEY,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS user_sessions (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    last_seen_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS user_backup_codes (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL UNIQUE,
    used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS totp_pending (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    secret TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE TABLE IF NOT EXISTS branding_files (
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    data BYTEA NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    PRIMARY KEY (company_id, filename)
);

CREATE INDEX IF NOT EXISTS idx_memberships_user ON memberships(user_id, is_active);
CREATE INDEX IF NOT EXISTS idx_memberships_company ON memberships(company_id, is_active);
CREATE INDEX IF NOT EXISTS idx_clients_company ON clients(company_id, LOWER(name));
CREATE INDEX IF NOT EXISTS idx_products_company ON products(company_id, LOWER(name));
CREATE INDEX IF NOT EXISTS idx_invoices_company ON invoices(company_id, status);
CREATE INDEX IF NOT EXISTS idx_invoices_client ON invoices(client_id);
CREATE INDEX IF NOT EXISTS idx_invoices_issue_date ON invoices(company_id, issue_date);
CREATE INDEX IF NOT EXISTS idx_invoice_items_invoice ON invoice_items(invoice_id);
CREATE INDEX IF NOT EXISTS idx_invoice_items_company ON invoice_items(company_id);
CREATE INDEX IF NOT EXISTS idx_quotes_company ON quotes(company_id, status);
CREATE INDEX IF NOT EXISTS idx_quotes_client ON quotes(client_id);
CREATE INDEX IF NOT EXISTS idx_quotes_issue_date ON quotes(company_id, issue_date);
CREATE UNIQUE INDEX IF NOT EXISTS uq_quotes_company_invoice ON quotes(company_id, invoice_id)
    WHERE invoice_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_quote_items_quote ON quote_items(quote_id);
CREATE INDEX IF NOT EXISTS idx_quote_items_company ON quote_items(company_id);
CREATE INDEX IF NOT EXISTS idx_payments_invoice ON payments(invoice_id);
CREATE INDEX IF NOT EXISTS idx_payments_company ON payments(company_id, paid_at);
CREATE INDEX IF NOT EXISTS idx_activity_company ON activity_log(company_id, created_at);
CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(user_id, purpose);
CREATE INDEX IF NOT EXISTS idx_invitations_company ON invitations(company_id, email);
CREATE INDEX IF NOT EXISTS idx_login_attempts_key ON login_attempts(scope_key, attempted_at);
CREATE INDEX IF NOT EXISTS idx_billing_company ON billing_transactions(company_id, status);
CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions(user_id, revoked_at);
CREATE INDEX IF NOT EXISTS idx_backup_codes_user ON user_backup_codes(user_id, used_at);

CREATE TABLE IF NOT EXISTS reminders (
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    step INTEGER NOT NULL,
    sent_at TEXT,
    recipient_email TEXT,
    UNIQUE (invoice_id, step)
);

CREATE TABLE IF NOT EXISTS expenses (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    expense_date TEXT NOT NULL,
    category TEXT NOT NULL,
    label TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    payment_method TEXT NOT NULL,
    reference TEXT NOT NULL DEFAULT '',
    created_by BIGINT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE INDEX IF NOT EXISTS idx_expenses_company_date ON expenses(company_id, expense_date);

CREATE TABLE IF NOT EXISTS credit_approvals (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL,
    requested_by BIGINT NOT NULL,
    requested_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by BIGINT,
    decided_at TEXT,
    decision_note TEXT NOT NULL DEFAULT '',
    invoice_total BIGINT NOT NULL DEFAULT 0 CHECK (invoice_total >= 0),
    client_exposure BIGINT NOT NULL DEFAULT 0 CHECK (client_exposure >= 0),
    fingerprint TEXT NOT NULL,
    consumed_at TEXT,
    consumed_by BIGINT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_approvals_pending_invoice
    ON credit_approvals(company_id, invoice_id) WHERE status = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_approvals_approved_invoice
    ON credit_approvals(company_id, invoice_id) WHERE status = 'approved' AND consumed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_credit_approvals_company_status
    ON credit_approvals(company_id, status);
CREATE INDEX IF NOT EXISTS idx_credit_approvals_invoice
    ON credit_approvals(invoice_id);

CREATE TABLE IF NOT EXISTS credit_notes (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL,
    number TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    currency_code TEXT NOT NULL DEFAULT 'XOF',
    exchange_rate DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK (exchange_rate > 0),
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'valid'
        CHECK (status IN ('valid', 'cancelled')),
    created_by BIGINT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    cancelled_by BIGINT,
    cancelled_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_notes_company_number
    ON credit_notes(company_id, number);
CREATE INDEX IF NOT EXISTS idx_credit_notes_company_invoice
    ON credit_notes(company_id, invoice_id);
CREATE INDEX IF NOT EXISTS idx_credit_notes_company
    ON credit_notes(company_id);

CREATE TABLE IF NOT EXISTS stock_movements (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    product_id BIGINT NOT NULL,
    product_label TEXT NOT NULL,
    movement_type TEXT NOT NULL
        CHECK (movement_type IN ('initial', 'adjustment', 'invoice_sale', 'invoice_cancel')),
    quantity_delta INTEGER NOT NULL CHECK (quantity_delta <> 0),
    stock_after INTEGER NOT NULL,
    invoice_id BIGINT,
    note TEXT DEFAULT '' CHECK (note IS NULL OR length(note) <= 300),
    created_by BIGINT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE INDEX IF NOT EXISTS idx_stock_movements_company_product
    ON stock_movements(company_id, product_id);
CREATE INDEX IF NOT EXISTS idx_stock_movements_company_created
    ON stock_movements(company_id, created_at);

CREATE TABLE IF NOT EXISTS suppliers (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    contact_name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    tax_id TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE INDEX IF NOT EXISTS idx_suppliers_company ON suppliers(company_id, LOWER(name));

CREATE TABLE IF NOT EXISTS supplier_invoices (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    supplier_id BIGINT NOT NULL REFERENCES suppliers(id),
    supplier_invoice_number TEXT NOT NULL,
    issue_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    amount_paid BIGINT NOT NULL DEFAULT 0 CHECK (amount_paid >= 0),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'open', 'partial', 'paid', 'cancelled')),
    notes TEXT NOT NULL DEFAULT '',
    created_by BIGINT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    CHECK (amount_paid <= amount)
);

CREATE INDEX IF NOT EXISTS idx_supplier_invoices_company_supplier
    ON supplier_invoices(company_id, supplier_id);
CREATE INDEX IF NOT EXISTS idx_supplier_invoices_company_status_due
    ON supplier_invoices(company_id, status, due_date);

CREATE TABLE IF NOT EXISTS supplier_payments (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    supplier_invoice_id BIGINT NOT NULL REFERENCES supplier_invoices(id) ON DELETE CASCADE,
    supplier_id BIGINT NOT NULL REFERENCES suppliers(id),
    amount BIGINT NOT NULL CHECK (amount > 0),
    payment_method TEXT NOT NULL,
    payment_date TEXT NOT NULL,
    reference TEXT NOT NULL DEFAULT '',
    created_by BIGINT,
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE INDEX IF NOT EXISTS idx_supplier_payments_company_invoice
    ON supplier_payments(company_id, supplier_invoice_id);
CREATE INDEX IF NOT EXISTS idx_supplier_payments_company_supplier_date
    ON supplier_payments(company_id, supplier_id, payment_date);

CREATE TABLE IF NOT EXISTS payment_receipts (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    payment_id BIGINT NOT NULL,
    number TEXT NOT NULL,
    issued_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    issued_by BIGINT,
    note TEXT NOT NULL DEFAULT '' CHECK (note IS NULL OR length(note) <= 200)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_company_number
    ON payment_receipts(company_id, number);
CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_company_payment
    ON payment_receipts(company_id, payment_id);

CREATE TABLE IF NOT EXISTS public_profiles (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    is_published INTEGER NOT NULL DEFAULT 0 CHECK (is_published IN (0, 1)),
    sector TEXT NOT NULL DEFAULT '',
    headline TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    public_extra_items TEXT,
    city TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    whatsapp TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    website TEXT NOT NULL DEFAULT '',
    show_prices INTEGER NOT NULL DEFAULT 1 CHECK (show_prices IN (0, 1)),
    accept_requests INTEGER NOT NULL DEFAULT 1 CHECK (accept_requests IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_public_profiles_slug_lower
    ON public_profiles (LOWER(slug));
CREATE INDEX IF NOT EXISTS idx_public_profiles_published
    ON public_profiles(is_published, sector);
CREATE INDEX IF NOT EXISTS idx_products_company_public
    ON products(company_id, is_public);

CREATE TABLE IF NOT EXISTS quote_requests (
    id BIGSERIAL PRIMARY KEY,
    company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    product_id BIGINT REFERENCES products(id) ON DELETE SET NULL,
    client_id BIGINT REFERENCES clients(id) ON DELETE SET NULL,
    quote_id BIGINT REFERENCES quotes(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    requested_items TEXT NOT NULL DEFAULT '[]',
    requested_items_json TEXT,
    source TEXT NOT NULL DEFAULT 'web'
        CHECK (source IN ('web', 'qr', 'annuaire', 'whatsapp', 'manual', 'other')),
    status TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new', 'contacted', 'quote_preparing', 'quote_sent', 'won', 'lost', 'spam', 'archived')),
    internal_note TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
    updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
);

CREATE INDEX IF NOT EXISTS idx_quote_requests_company_status
    ON quote_requests(company_id, status);
CREATE INDEX IF NOT EXISTS idx_quote_requests_company_created
    ON quote_requests(company_id, created_at);
CREATE INDEX IF NOT EXISTS idx_quote_requests_ip_created
    ON quote_requests(ip, created_at);