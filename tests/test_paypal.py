import frappe
import pytest
from gateways import make_gateway

from bwh_payments_core.connectors import GatewayUnavailableError
from bwh_payments_core.connectors.paypal.gateway import PayPalGateway, format_paypal_amount
from bwh_payments_core.connectors.paypal.stub import (
	SIGNATURE_HEADERS,
	StubPayPalClient,
	build_capture_completed_event,
	build_order_approved_event,
	build_refund,
	build_refund_event,
)


@pytest.fixture
def gateway():
	StubPayPalClient.reset()
	return make_gateway(
		PayPalGateway,
		currency="USD",
		webhook_id="WH-1",
		success_url="/paid?lang=en",
		cancelled_url="/cancelled",
	)


def test_the_checkout_charges_a_decimal_string_and_opens_the_approval_link(gateway):
	session = gateway.create_session(12.5, "USD", reference="GPR-1")

	[order] = StubPayPalClient.created_orders
	assert order["purchase_units"][0]["amount"] == {"currency_code": "USD", "value": "12.50"}
	assert session.redirect_url.endswith(f"token={session.session_id}")
	assert session.success_url == "/paid?lang=en&reference_id=GPR-1"


def test_whole_amount_currencies(gateway):
	assert format_paypal_amount(1000, "JPY") == "1000"
	with pytest.raises(frappe.ValidationError):
		format_paypal_amount(1000.5, "HUF")


def test_a_currency_paypal_cannot_settle_is_refused(gateway):
	with pytest.raises(frappe.ValidationError):
		gateway.create_session(100, "INR", reference="GPR-1")


def test_an_approved_order_is_captured_before_it_is_paid(gateway):
	order_id = StubPayPalClient.add_order("APPROVED")

	assert gateway.get_payment_status(order_id) == "Paid"
	assert StubPayPalClient.captured_orders == [order_id]


def test_losing_the_capture_race_is_still_paid(gateway):
	order_id = StubPayPalClient.add_order("APPROVED")
	StubPayPalClient.lose_next_capture_race = True

	assert gateway.get_payment_status(order_id) == "Paid"
	assert StubPayPalClient.captured_orders == []


@pytest.mark.parametrize(
	"capture_status, status", [("PENDING", "Pending"), ("DECLINED", "Not Paid"), ("REFUNDED", "Paid")]
)
def test_a_completed_order_is_read_from_its_capture(gateway, capture_status, status):
	order_id = StubPayPalClient.add_order("COMPLETED")
	StubPayPalClient.add_capture(order_id, capture_status)

	assert gateway.get_payment_status(order_id) == status


def test_a_capture_paypal_did_not_answer_can_be_retried(gateway):
	order_id = StubPayPalClient.add_order("APPROVED")
	StubPayPalClient.capture_unavailable = True

	with pytest.raises(GatewayUnavailableError):
		gateway.get_payment_status(order_id)


def test_a_refund_goes_against_the_capture(gateway):
	order_id = StubPayPalClient.add_order()
	capture_id = StubPayPalClient.pay(order_id)

	result = gateway.refund_payment(order_id, 5, "USD")

	assert (result.status, result.amount) == ("processed", 5)
	assert StubPayPalClient.refunds == [
		{"capture_id": capture_id, "amount": {"currency_code": "USD", "value": "5.00"}}
	]


def test_a_refused_refund_raises(gateway):
	order_id = StubPayPalClient.add_order()
	with pytest.raises(frappe.ValidationError):
		gateway.refund_payment(order_id, 5, "USD")

	StubPayPalClient.pay(order_id)
	StubPayPalClient.next_refund_status = "FAILED"
	with pytest.raises(frappe.ValidationError):
		gateway.refund_payment(order_id, 5, "USD")


def test_webhook_events(gateway):
	approved = gateway.handle_webhook(build_order_approved_event("ORDER-1"), SIGNATURE_HEADERS)
	captured = gateway.handle_webhook(build_capture_completed_event("ORDER-1"), SIGNATURE_HEADERS)
	refund = build_refund("CAPTURE-1", value="7.00")
	refunded = gateway.handle_webhook(build_refund_event(refund), SIGNATURE_HEADERS)

	assert (approved.session_id, approved.status, approved.sync_status) == ("ORDER-1", "Pending", True)
	assert (captured.session_id, captured.status) == ("ORDER-1", "Paid")
	assert (refunded.refund_id, refunded.status, refunded.refund_amount, refunded.transaction_ref) == (
		refund.id,
		"processed",
		7,
		"CAPTURE-1",
	)


def test_an_event_paypal_does_not_vouch_for_is_rejected(gateway):
	payload = build_order_approved_event("ORDER-1")
	with pytest.raises(frappe.ValidationError):
		gateway.handle_webhook(payload, {})

	StubPayPalClient.next_verification_status = "FAILURE"
	with pytest.raises(frappe.ValidationError):
		gateway.handle_webhook(payload, SIGNATURE_HEADERS)
