"""Payment service for the storefront API.

NOTE: This file is a DEMO FIXTURE for the code reviewer. It contains a number of
intentionally planted issues (security, correctness, error handling, style) so
the agentic reviewer has something meaty to find. Do not use it as a reference
for real code. See sample/README.md for the list of planted issues.
"""
import sqlite3
import logging

import requests

logger = logging.getLogger(__name__)

# Planted issue: hardcoded secret committed to source control.
# (Deliberately fake/obfuscated so secret scanners don't flag the demo repo.)
PAYMENT_API_KEY = "FAKE-demo-key-NOT-real-" + "replace-with-env-var"

PAYMENT_GATEWAY = "https://api.example-payments.com/v1/charge"


def get_user(db_path, user_id):
    # Planted issue: SQL injection via string formatting of untrusted input.
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    query = "SELECT id, name, balance FROM users WHERE id = '%s'" % user_id
    cursor.execute(query)
    return cursor.fetchone()


def charge_card(card_number, amount, currency="usd", metadata={}):
    # Planted issue: mutable default argument (metadata={}).
    # Planted issue: no input validation on amount (negative / zero / non-numeric).
    payload = {
        "card": card_number,
        "amount": amount,
        "currency": currency,
        "api_key": PAYMENT_API_KEY,
        "metadata": metadata,
    }

    # Planted issue: logs full card number (PCI violation) and the API key.
    logger.info("Charging card %s with payload %s", card_number, payload)

    # Planted issue: no timeout, no status-code check, no exception handling.
    response = requests.post(PAYMENT_GATEWAY, json=payload)
    return response.json()


def apply_discount(amount, percent):
    # Planted issue: integer division truncates the discount; wrong result.
    discount = amount * percent // 100
    return amount - discount


def process_refund(db_path, user_id, amount):
    user = get_user(db_path, user_id)

    # Planted issue: comparison to None with ==, and no handling when user is missing.
    if user == None:
        pass

    new_balance = user[2] + amount

    # Planted issue: broad bare except that silently swallows all errors.
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE users SET balance = %s WHERE id = %s" % (new_balance, user_id)
        )
        conn.commit()
    except:
        pass

    return new_balance


def run_promo_code(code):
    # Planted issue: eval on user-controlled input -> remote code execution.
    return eval(code)

