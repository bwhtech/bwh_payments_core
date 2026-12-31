# Refunds and webhook logs commit: use without_commits(), or remove_test_gateway() after rollback.

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from bwh_payments_core.connectors.razorpay.stub import (
	StubRazorpayClient,
	build_refund_event,
	sign_checkout_payment,
	sign_payload,
)
from bwh_payments_core.currency import to_minor_units
from bwh_payments_core.engine import DEFAULT_DOCTYPES, webhook
from bwh_payments_core.utils import run_as_administrator

# Hosts import it from here.
from bwh_payments_core.utils import without_commits as without_commits

DOCTYPES = DEFAULT_DOCTYPES
TEST_GATEWAY = "Test Gateway"
SETTINGS = "Razorpay Gateway Settings"
WEBHOOK_SECRET = "bwh_payments_core_test_webhook_secret"
REFUND_STATUSES = {"Pending": "pending", "Processed": "processed", "Failed": "failed"}

# What GET /payments/{id} says for each payment method a caller can ask `pay` for.
PAYMENT_METHOD_RESPONSES = {
	"upi": {"method": "upi"},
	"card_credit": {"method": "card", "card": {"type": "credit"}},
	"card_debit": {"method": "card", "card": {"type": "debit"}},
	"netbanking": {"method": "netbanking"},
	"wallet": {"method": "wallet"},
	"emi": {"method": "emi"},
	"paylater": {"method": "paylater"},
}


def reset():
	StubRazorpayClient.reset()


def configure_test_gateway(name: str = TEST_GATEWAY) -> str:
	settings = frappe.get_single(SETTINGS)
	settings.update(
		{
			"key_id": "rzp_test_bwh_payments_core",
			"key_secret": "rzp_test_bwh_payments_core_secret",
			"webhook_secret": WEBHOOK_SECRET,
			"currency": "INR",
			"success_url": "/",
		}
	)
	settings.save(ignore_permissions=True)

	if not frappe.db.exists(DOCTYPES.profile, name):
		frappe.get_doc(
			{"doctype": DOCTYPES.profile, "name": name, "gateway_settings": SETTINGS, "enabled": 1}
		).insert(ignore_permissions=True)
	return name


def remove_test_gateway(name: str = TEST_GATEWAY):
	requests = frappe.get_all(DOCTYPES.payment_request, filters={"gateway": name}, pluck="name")
	if requests:
		frappe.db.delete(DOCTYPES.refund, {"payment_request": ["in", requests]})
		frappe.db.delete(DOCTYPES.payment_request, {"name": ["in", requests]})
	frappe.db.delete("Integration Request", {"integration_request_service": f"{name} Webhook"})
	frappe.delete_doc(DOCTYPES.profile, name, ignore_missing=True, ignore_permissions=True, force=True)


def pay(payment_request: str, payment_method: str = "upi"):
	"""`payment_method` is a key of PAYMENT_METHOD_RESPONSES."""
	doc = frappe.get_doc(DOCTYPES.payment_request, payment_request)
	StubRazorpayClient.pay(doc.order_ref, PAYMENT_METHOD_RESPONSES[payment_method])
	with run_as_administrator():
		doc.sync_status()


def complete_embedded_checkout(payment_request: str, payment_method: str = "upi") -> dict:
	"""The shopper pays in an embedded checkout. Returns what its script hands the page."""
	order_id = frappe.db.get_value(DOCTYPES.payment_request, payment_request, "order_ref")
	payment_id = StubRazorpayClient.pay(order_id, PAYMENT_METHOD_RESPONSES[payment_method])
	key_secret = frappe.get_single(SETTINGS).get_password("key_secret")
	return {
		"razorpay_payment_id": payment_id,
		"razorpay_order_id": order_id,
		"razorpay_signature": sign_checkout_payment(order_id, payment_id, key_secret),
	}


def set_next_refund_status(status: str):
	StubRazorpayClient.next_refund_status = REFUND_STATUSES[status]


def lose_next_refund_answer():
	"""The gateway makes the next refund, but its answer is lost on the way back."""
	StubRazorpayClient.lose_next_refund_answer = True


def set_refund_status(refund: str, status: str):
	StubRazorpayClient.set_refund_status(
		frappe.db.get_value(DOCTYPES.refund, refund, "refund_id"), REFUND_STATUSES[status]
	)


def send_refund_webhook(refund: str, status: str):
	gateway_refund = frappe.get_doc(DOCTYPES.refund, refund)
	payment_request = frappe.get_doc(DOCTYPES.payment_request, gateway_refund.payment_request)
	post_refund_event(
		payment_request,
		gateway_refund.refund_id,
		REFUND_STATUSES[status],
		gateway_refund.amount,
	)


def send_external_refund_webhook(payment_request: str, amount: float, status: str = "Processed") -> str:
	refund_id = f"rfnd_{frappe.generate_hash(length=12)}"
	post_refund_event(
		frappe.get_doc(DOCTYPES.payment_request, payment_request), refund_id, REFUND_STATUSES[status], amount
	)
	return refund_id


def post_refund_event(payment_request, refund_id: str, status: str, amount: float):
	payload = build_refund_event(
		refund_id,
		payment_request.gateway_transaction_ref,
		status,
		to_minor_units(amount, payment_request.currency_code),
		payment_request.currency_code,
	)
	post_webhook(
		payment_request.gateway,
		payload,
		{
			"X-Razorpay-Signature": sign_payload(payload, WEBHOOK_SECRET),
			"X-Razorpay-Event-Id": f"evt_{frappe.generate_hash(length=12)}",
		},
	)


def post_webhook(gateway: str, payload: bytes, headers: dict):
	original_request = getattr(frappe.local, "request", None)
	original_response = getattr(frappe.local, "response", None)
	builder = EnvironBuilder(method="POST", path="/api/method/payment_webhook", data=payload)
	builder.headers.extend({"Content-Type": "application/json", **headers})
	environ = builder.get_environ()
	environ["QUERY_STRING"] = f"gateway={gateway}"
	try:
		frappe.local.request = Request(environ)
		frappe.local.request_ip = "127.0.0.1"
		frappe.local.response = frappe._dict()
		webhook.handle()
		if frappe.local.response.get("http_status_code"):
			raise AssertionError(f"The test webhook was rejected: {frappe.local.response}")
	finally:
		frappe.local.request = original_request
		frappe.local.response = original_response
