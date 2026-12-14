"""SIMULATED payment gateway for the GovEase workshop.

TEST TRANSACTIONS ONLY. No money moves, and no card number, expiry date, CVV or
cardholder name is ever accepted or stored. The citizen picks a named test
outcome; this module plays the gateway and signs its result. The backend then
verifies the signature before marking anything paid, the same way a real
integration would verify a gateway webhook. A real gateway would replace
charge() with the provider's hosted checkout and verify() with its signature check.
"""
import hashlib
import hmac
import secrets
from decimal import Decimal

GATEWAY_NAME = "GOVEASE_SIMULATED_TEST_GATEWAY"
# Test outcome -> (payment status, failure reason). These are not card numbers.
TEST_OUTCOMES = {
    "TEST_APPROVED": ("PAID", None),
    "TEST_DECLINED": ("FAILED", "Declined by the simulated gateway (test outcome)"),
    "TEST_INSUFFICIENT_FUNDS": ("FAILED", "Insufficient funds (test outcome)"),
    "TEST_GATEWAY_ERROR": ("FAILED", "Simulated gateway unavailable (test outcome)"),
}


def new_secret() -> str:
    """Per-payment signing secret, stored server-side only (never returned to any client)."""
    return secrets.token_hex(32)


def transaction_reference() -> str:
    return f"SIM-TXN-{secrets.token_hex(6).upper()}"


def _message(payment_id: str, amount, currency, status: str, gateway_reference: str) -> bytes:
    return f"{payment_id}|{Decimal(str(amount)):.2f}|{currency or '-'}|{status}|{gateway_reference}".encode()


def charge(payment: dict, secret: str, outcome: str) -> dict:
    """Simulate the gateway processing a test transaction and return its signed result."""
    status, reason = TEST_OUTCOMES[outcome]
    gateway_reference = f"SIMGW-{secrets.token_hex(8).upper()}"
    signature = hmac.new(secret.encode(), _message(payment["payment_id"], payment["amount"], payment.get("currency"),
                                                   status, gateway_reference), hashlib.sha256).hexdigest()
    return {"payment_id": payment["payment_id"], "amount": str(payment["amount"]), "currency": payment.get("currency"),
            "status": status, "failure_reason": reason, "gateway_reference": gateway_reference,
            "signature": signature, "gateway": GATEWAY_NAME, "test_mode": True}


def verify(result: dict, payment: dict, secret: str) -> bool:
    """The result must be signed for this payment, amount and currency."""
    expected = hmac.new(secret.encode(), _message(payment["payment_id"], payment["amount"], payment.get("currency"),
                                                  result.get("status", ""), result.get("gateway_reference", "")),
                        hashlib.sha256).hexdigest()
    return (hmac.compare_digest(expected, str(result.get("signature", ""))) and
            result.get("payment_id") == payment["payment_id"] and
            Decimal(str(result.get("amount"))) == Decimal(str(payment["amount"])))
