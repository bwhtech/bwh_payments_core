import json

import frappe
import pytest
from gateways import make_gateway
from payment_requests import FakePaymentRequest, FakeReferenceDocument

from bwh_payments_core.connectors.razorpay.gateway import RazorpayGateway
from bwh_payments_core.connectors.razorpay.stub import (
	StubRazorpayClient,
	build_order_paid_event,
	sign_checkout_payment,
	sign_payload,
)
from bwh_payments_core.connectors.stripe.gateway import StripeGateway
from bwh_payments_core.connectors.stripe.stub import StubStripeClient

CHECKOUT_FIELDS = ("checkout", "checkout_options", "payment_method", "description")
KEY_SECRET = "rzp_secret"


@pytest.fixture(autouse=True)
def reset_stubs(monkeypatch):
	StubRazorpayClient.reset()
	StubStripeClient.reset()
	monkeypatch.setattr(frappe, "get_website_settings", lambda key: "My Shop", raising=False)


def make_razorpay():
	return make_gateway(
		RazorpayGateway,
		key_id="rzp_key",
		key_secret=KEY_SECRET,
		webhook_secret="hook",
		currency="INR",
		success_url="https://shop.test/paid",
	)


def open_checkout(settings=None, checkout="Embedded", fields=CHECKOUT_FIELDS, **values):
	request = FakePaymentRequest(
		settings or make_razorpay(),
		fields=fields,
		**{
			"checkout": checkout,
			"order_ref": None,
			"amount": 550,
			"currency_code": "INR",
			"redirect_to": None,
			"description": "Order 1",
			**values,
		},
	)
	request.get_customer_details = lambda: {}
	request.create_session()
	return request


def checkout_result(request, payment_id: str) -> dict:
	return {
		"razorpay_payment_id": payment_id,
		"razorpay_order_id": request.order_ref,
		"razorpay_signature": sign_checkout_payment(request.order_ref, payment_id, KEY_SECRET),
	}


def test_an_embedded_checkout_opens_an_order_and_gives_the_page_its_options():
	request = open_checkout()

	checkout = request.get_embedded_checkout()

	assert StubRazorpayClient.created_orders[0]["amount"] == 55000
	assert checkout.session_id == request.order_ref
	assert checkout.options["order_id"] == request.order_ref
	assert checkout.options["description"] == "Order 1"
	assert KEY_SECRET not in json.dumps(checkout.options)


def test_a_signed_payment_settles_the_request():
	FakeReferenceDocument()
	request = open_checkout()
	payment_id = StubRazorpayClient.pay(request.order_ref)

	assert request.confirm_embedded_payment(checkout_result(request, payment_id)) == "Paid"


@pytest.mark.parametrize("change", ["signature", "order", "missing"])
def test_a_payment_razorpay_did_not_sign_for_this_order_is_refused(change):
	request = open_checkout()
	result = checkout_result(request, StubRazorpayClient.pay(request.order_ref))
	if change == "signature":
		result["razorpay_signature"] = "0" * 64
	elif change == "order":
		result["razorpay_signature"] = sign_checkout_payment(
			"order_other", result["razorpay_payment_id"], KEY_SECRET
		)
	else:
		result = {}

	with pytest.raises(frappe.ValidationError):
		request.confirm_embedded_payment(result)
	assert request.status == "Pending"


def test_a_signed_payment_that_is_not_captured_stays_pending():
	request = open_checkout()
	payment_id = StubRazorpayClient.add_payment(request.order_ref, "authorized")

	assert request.confirm_embedded_payment(checkout_result(request, payment_id)) == "Pending"


def test_a_gateway_without_an_embedded_checkout_redirects():
	settings = make_gateway(
		StripeGateway, success_url="https://shop.test/paid", failure_url="https://shop.test/failed"
	)
	request = open_checkout(settings)

	assert request.checkout == "Redirect"
	assert request.order_url
	with pytest.raises(frappe.ValidationError):
		request.get_embedded_checkout()


def test_a_host_without_the_new_fields_still_redirects():
	settings = make_razorpay()
	request = FakePaymentRequest(settings, order_ref=None, amount=550, currency_code="INR", redirect_to=None)
	request.get_customer_details = lambda: {}

	request.create_session()

	assert request.order_ref.startswith("plink_")
	assert not hasattr(request, "checkout")


def test_an_order_event_counts_only_for_an_order_we_hold(monkeypatch):
	settings = make_razorpay()
	order_id = StubRazorpayClient.add_order(55000, "INR")
	payload = build_order_paid_event(order_id, "pay_1")
	headers = {"X-Razorpay-Signature": sign_payload(payload, "hook"), "X-Razorpay-Event-Id": "evt_1"}

	monkeypatch.setattr(type(frappe.db), "exists", lambda self, doctype, filters: False)
	assert settings.handle_webhook(payload, headers) is None

	monkeypatch.setattr(type(frappe.db), "exists", lambda self, doctype, filters: True)
	event = settings.handle_webhook(payload, headers)
	assert (event.session_id, event.status, event.transaction_ref) == (order_id, "Paid", "pay_1")


def test_an_order_is_refunded_against_its_payment_and_never_cancelled():
	settings = make_razorpay()
	order_id = StubRazorpayClient.add_order(55000, "INR")
	assert settings.cancel_session(order_id) is False
	payment_id = StubRazorpayClient.pay(order_id)

	settings.refund_payment(order_id, 100, "INR")

	assert StubRazorpayClient.created_refunds == [{"payment_id": payment_id, "amount": 10000}]


@pytest.mark.parametrize(
	("response", "method"),
	[
		({"method": "upi"}, "upi"),
		({"method": "card", "card": {"type": "credit"}}, "card_credit"),
		({"method": "card", "card": {"type": "debit"}}, "card_debit"),
		({"method": "card", "card": {"type": "unknown"}}, "card"),
		({"method": "cardless_emi"}, "emi"),
	],
)
def test_the_payment_method_is_read_from_the_settled_payment(response, method):
	settings = make_razorpay()
	link_id = StubRazorpayClient.add_link()
	StubRazorpayClient.pay(link_id, response)

	assert settings.get_payment_method(link_id) == method


def test_a_failed_method_lookup_does_not_block_the_payment():
	settings = make_razorpay()
	request = FakePaymentRequest(settings, order_ref="plink_missing")
	frappe.error_logs.clear()

	assert request.fetch_payment_method() is None
	assert len(frappe.error_logs) == 1
