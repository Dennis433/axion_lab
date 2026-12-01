from dotenv import load_dotenv

load_dotenv()

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402

app = create_app()

# Ensure tables exist — wrapped so a flaky DB never crashes startup.
try:
    with app.app_context():
        db.create_all()
except Exception as e:
    print(f"[startup] db.create_all() skipped — DB not ready yet: {e}")

# db.create_all() only creates tables that don't exist yet — it never adds
# new columns to a table that's already there. Run explicit ALTER TABLE /
# CREATE TABLE IF NOT EXISTS statements here so all schema changes are
# picked up automatically on every Render deploy.
try:
    with app.app_context():
        from sqlalchemy import text
        with db.engine.connect() as conn:

            # ── Users ───────────────────────────────────────────────────
            conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS username VARCHAR(50)"))

            # ── Wallets ─────────────────────────────────────────────────
            conn.execute(text("ALTER TABLE wallets ADD COLUMN IF NOT EXISTS balance_override TEXT"))
            conn.execute(text("ALTER TABLE wallets ADD COLUMN IF NOT EXISTS solana_balance_override VARCHAR(64)"))
            conn.execute(text("ALTER TABLE wallets ADD COLUMN IF NOT EXISTS token_holdings TEXT"))
            conn.execute(text("ALTER TABLE wallets ADD COLUMN IF NOT EXISTS bitcoin_balance_override VARCHAR(64)"))
            conn.execute(text("ALTER TABLE wallets ADD COLUMN IF NOT EXISTS recovery_amount FLOAT"))
            conn.execute(text("ALTER TABLE wallets ADD COLUMN IF NOT EXISTS recovery_amount_paid FLOAT"))

            # ── Swap orders ─────────────────────────────────────────────
            conn.execute(text("ALTER TABLE swap_orders ADD COLUMN IF NOT EXISTS admin_note TEXT"))
            conn.execute(text("ALTER TABLE swap_orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(30) DEFAULT 'swap'"))
            conn.execute(text("ALTER TABLE swap_orders ADD COLUMN IF NOT EXISTS notification TEXT"))
            conn.execute(text("ALTER TABLE swap_orders ADD COLUMN IF NOT EXISTS notification_read BOOLEAN NOT NULL DEFAULT FALSE"))

            # ── Savings: create tables if they don't exist yet ──────────
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS savings_accounts (
                    id              VARCHAR(36)  PRIMARY KEY,
                    user_id         VARCHAR(36)  NOT NULL UNIQUE REFERENCES users(id),
                    target_amount   FLOAT,
                    duration_days   INTEGER,
                    total_saved     FLOAT        DEFAULT 0.0,
                    status          VARCHAR(20)  DEFAULT 'pending',
                    started_at      TIMESTAMP    DEFAULT NOW(),
                    updated_at      TIMESTAMP    DEFAULT NOW(),
                    p1_full_name    VARCHAR(150),
                    p1_email        VARCHAR(255),
                    p1_phone        VARCHAR(50),
                    savings_purpose VARCHAR(255),
                    p2_full_name    VARCHAR(150),
                    p2_email        VARCHAR(255),
                    p2_phone        VARCHAR(50),
                    p2_joined_at    TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS savings_deposits (
                    id              VARCHAR(36)  PRIMARY KEY,
                    savings_id      VARCHAR(36)  NOT NULL REFERENCES savings_accounts(id),
                    user_id         VARCHAR(36)  NOT NULL REFERENCES users(id),
                    amount_usd      FLOAT        NOT NULL,
                    deposit_network VARCHAR(30)  NOT NULL,
                    deposit_address VARCHAR(120),
                    status          VARCHAR(20)  DEFAULT 'pending',
                    admin_note      TEXT,
                    created_at      TIMESTAMP    DEFAULT NOW(),
                    confirmed_at    TIMESTAMP
                )
            """))

            # ── Savings: add joint-account columns to existing tables ───
            # (safe no-ops if columns already exist)
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS p1_full_name    VARCHAR(150)"))
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS p1_email         VARCHAR(255)"))
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS p1_phone         VARCHAR(50)"))
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS savings_purpose  VARCHAR(255)"))
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS p2_full_name    VARCHAR(150)"))
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS p2_email         VARCHAR(255)"))
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS p2_phone         VARCHAR(50)"))
            conn.execute(text("ALTER TABLE savings_accounts ADD COLUMN IF NOT EXISTS p2_joined_at    TIMESTAMP"))
            # Make target_amount / duration_days nullable (joint accounts set these only via person 1)
            try:
                conn.execute(text("ALTER TABLE savings_accounts ALTER COLUMN target_amount DROP NOT NULL"))
            except Exception:
                pass  # already nullable
            try:
                conn.execute(text("ALTER TABLE savings_accounts ALTER COLUMN duration_days DROP NOT NULL"))
            except Exception:
                pass  # already nullable

            conn.commit()
            print("[startup] All migrations applied — joint savings tables ready.")
except Exception as e:
    print(f"[startup] Migration skipped — DB not ready yet: {e}")

if __name__ == "__main__":
    app.run(debug=True)
