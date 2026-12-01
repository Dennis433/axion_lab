import uuid
from datetime import datetime

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app.extensions import db


def gen_uuid():
    return str(uuid.uuid4())


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.String(36), primary_key=True, default=gen_uuid)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    username = db.Column(db.String(50), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False, nullable=False, server_default="false")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def display_name(self):
        return self.username or self.email.split("@")[0]

    wallet = db.relationship("Wallet", backref="user", uselist=False, cascade="all, delete-orphan")
    transactions = db.relationship("Transaction", backref="user", cascade="all, delete-orphan")
    swap_orders = db.relationship("SwapOrder", backref="user", cascade="all, delete-orphan")
    savings_account = db.relationship("SavingsAccount", backref="user", uselist=False, cascade="all, delete-orphan")

    def set_password(self, raw_password):
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password):
        return check_password_hash(self.password_hash, raw_password)


class Wallet(db.Model):
    __tablename__ = "wallets"

    id = db.Column(db.String(36), primary_key=True, default=gen_uuid)
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, unique=True)
    address = db.Column(db.String(42), unique=True, nullable=False, index=True)
    encrypted_private_key = db.Column(db.LargeBinary, nullable=False)
    balance_override = db.Column(db.Text, nullable=True)
    solana_balance_override = db.Column(db.String(64), nullable=True)
    token_holdings = db.Column(db.Text, nullable=True)
    bitcoin_balance_override = db.Column(db.String(64), nullable=True)
    recovery_amount = db.Column(db.Float, nullable=True)
    recovery_amount_paid = db.Column(db.Float, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class PinnedToken(db.Model):
    __tablename__ = "pinned_tokens"

    id           = db.Column(db.String(36), primary_key=True, default=gen_uuid)
    chain_id     = db.Column(db.String(40),  nullable=False)
    pair_address = db.Column(db.String(100), nullable=False)
    base_address = db.Column(db.String(100), nullable=False)
    base_symbol  = db.Column(db.String(30),  nullable=False)
    base_name    = db.Column(db.String(120),  nullable=True)
    icon         = db.Column(db.String(500),  nullable=True)
    price_usd    = db.Column(db.Float,        nullable=True)
    price_change_24h = db.Column(db.Float,    nullable=True)
    volume_24h   = db.Column(db.Float,        nullable=True)
    mcap         = db.Column(db.Float,        nullable=True)
    position     = db.Column(db.Integer,      default=0, nullable=False)
    added_at     = db.Column(db.DateTime,     default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("chain_id", "pair_address", name="uq_pinned_pair"),)


class SwapOrder(db.Model):
    __tablename__ = "swap_orders"

    id            = db.Column(db.String(36), primary_key=True, default=gen_uuid)
    user_id       = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False)
    token_symbol  = db.Column(db.String(30),  nullable=False)
    token_address = db.Column(db.String(120), nullable=True)
    token_name    = db.Column(db.String(120), nullable=True)
    chain         = db.Column(db.String(30),  nullable=False)
    amount_usd    = db.Column(db.Float,       nullable=False)
    deposit_chain = db.Column(db.String(30),  nullable=False)
    deposit_address = db.Column(db.String(120), nullable=True)
    status        = db.Column(db.String(20),  default="pending")
    admin_note    = db.Column(db.Text,        nullable=True)
    order_type    = db.Column(db.String(30),  default="swap")
    created_at    = db.Column(db.DateTime,    default=datetime.utcnow)
    confirmed_at  = db.Column(db.DateTime,    nullable=True)
    notification       = db.Column(db.Text,    nullable=True)
    notification_read  = db.Column(db.Boolean, default=False, nullable=False, server_default="false")


class Transaction(db.Model):
    __tablename__ = "transactions"

    id = db.Column(db.String(36), primary_key=True, default=gen_uuid)
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False)
    chain = db.Column(db.String(20), nullable=False)
    kind = db.Column(db.String(10), nullable=False)
    sell_token = db.Column(db.String(42), nullable=False)
    buy_token = db.Column(db.String(42), nullable=False)
    sell_amount = db.Column(db.String(78), nullable=False)
    buy_amount = db.Column(db.String(78), nullable=True)
    tx_hash = db.Column(db.String(80), nullable=True)
    status = db.Column(db.String(20), default="pending")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ═══════════════════════════════════════════════
#  SAVINGS FEATURE  (Joint Account)
# ═══════════════════════════════════════════════

class SavingsAccount(db.Model):
    """
    One joint savings plan per user at a time.

    Person 1 (the account creator) fills in their details + target_amount.
    Person 2 fills in their details on the SAME account (shared login) — no account_id needed.
    The account is 'pending' until person 2 completes their details, then becomes 'active'.
    Withdrawal is ONLY allowed when status == 'completed' (target reached).
    duration_days has been removed — only the savings target governs completion.
    """
    __tablename__ = "savings_accounts"

    id            = db.Column(db.String(36), primary_key=True, default=gen_uuid)
    user_id       = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, unique=True)

    # ── Person 1 (account creator) ──────────────────────────────────────────
    p1_full_name     = db.Column(db.String(150), nullable=True)
    p1_email         = db.Column(db.String(255), nullable=True)
    p1_phone         = db.Column(db.String(50),  nullable=True)
    savings_purpose  = db.Column(db.String(255), nullable=True)   # e.g. "House down payment"
    target_amount    = db.Column(db.Float,        nullable=True)   # e.g. 5000.00

    # ── Person 2 (co-holder) ────────────────────────────────────────────────
    p2_full_name     = db.Column(db.String(150), nullable=True)
    p2_email         = db.Column(db.String(255), nullable=True)
    p2_phone         = db.Column(db.String(50),  nullable=True)
    p2_joined_at     = db.Column(db.DateTime,    nullable=True)

    # ── Plan metadata ────────────────────────────────────────────────────────
    # duration_days removed — only target governs completion
    total_saved   = db.Column(db.Float, default=0.0)
    # 'pending'   = waiting for person 2
    # 'active'    = both persons registered, dashboard unlocked
    # 'completed' = target reached — withdrawal now allowed
    # 'paused'    = admin-paused
    status        = db.Column(db.String(20), default="pending")
    started_at    = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at    = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    deposits = db.relationship(
        "SavingsDeposit",
        backref="savings_account",
        cascade="all, delete-orphan",
        order_by="SavingsDeposit.created_at.desc()",
    )


class SavingsDeposit(db.Model):
    """Every deposit attempt (pending → confirmed by admin)."""
    __tablename__ = "savings_deposits"

    id              = db.Column(db.String(36), primary_key=True, default=gen_uuid)
    savings_id      = db.Column(db.String(36), db.ForeignKey("savings_accounts.id"), nullable=False)
    user_id         = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False)
    amount_usd      = db.Column(db.Float, nullable=False)
    deposit_network = db.Column(db.String(30), nullable=False)
    deposit_address = db.Column(db.String(120), nullable=True)
    status          = db.Column(db.String(20), default="pending")  # pending | confirmed | rejected
    admin_note      = db.Column(db.Text, nullable=True)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)
    confirmed_at    = db.Column(db.DateTime, nullable=True)
