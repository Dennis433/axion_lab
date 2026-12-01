"""Run once to add savings tables to the existing database."""
from run import app
from app.extensions import db
from app.models import SavingsAccount, SavingsDeposit

with app.app_context():
    db.create_all()
    print("✅ savings_accounts and savings_deposits tables created (if not existing).")
