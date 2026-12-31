from urllib.parse import urlencode

import frappe
import jinja2
import pytest
from gateways import make_gateway

from bwh_payments_core.connectors.braintree import gateway as braintree_gateway
from bwh_payments_core.connectors.braintree.gateway import CHECKOUT_TEMPLATE, BraintreeGateway
from bwh_payments_core.connectors.braintree.stub import (
	NO_THREE_D_SECURE_NONCE,
	VALID_NONCE,
	StubBraintreeClient,
)

ENDPOINT = "/api/method/shop.braintree"


@pytest.fixture
def gateway():
	StubBraintreeClient.reset()
	StubBraintreeClient.add_merchant_account("shop_usd")
	return make_gateway(
		BraintreeGateway,
		checkout_endpoint=ENDPOINT,
		merchant_accounts=[frappe._dict(idx=1, currency="USD", merchant_account_id="shop_usd")],
		merchant_id="merchant",
		public_key="public",
		private_key="private",
		success_url="/paid",
		cancelled_url="/cancelled",
	)


def test_the_checkout_opens_on_the_host_endpoint(gateway):
	session = gateway.create_session(100, "USD", reference="GPR-1")

	assert len(session.session_id) == 32
	assert session.redirect_url.endswith(f"{ENDPOINT}.start_checkout?session={session.session_id}")
	gateway.checkout_endpoint = None
	with pytest.raises(NotImplementedError):
		gateway.create_session(100, "USD", reference="GPR-1")


def test_a_currency_without_a_merchant_account_is_refused(gateway):
	assert gateway.supported_currencies() == ("USD",)
	with pytest.raises(frappe.ValidationError):
		gateway.create_session(100, "EUR", reference="GPR-1")


def test_settings_braintree_would_refuse_cannot_be_enabled(gateway):
	gateway.validate_braintree_settings(enabled=True)

	account = gateway.merchant_accounts[0]
	for accounts in ([], [account, account], [frappe._dict(account, merchant_account_id="unknown")]):
		gateway.merchant_accounts = accounts
		with pytest.raises(frappe.ValidationError):
			gateway.validate_braintree_settings(enabled=True)


def test_three_d_secure_is_required_on_the_sale(gateway):
	gateway.three_d_secure = 1

	assert not gateway.charge("session", 100, "USD", NO_THREE_D_SECURE_NONCE).is_success
	assert gateway.charge("session", 100, "USD", VALID_NONCE).is_success
	assert StubBraintreeClient.sales[-1]["amount"] == "100.00"
	assert StubBraintreeClient.sales[-1]["merchant_account_id"] == "shop_usd"


def test_a_retry_after_a_decline_is_paid(gateway):
	assert gateway.get_payment_status("session") == "Pending"
	StubBraintreeClient.add_transaction("session", status="processor_declined")
	assert gateway.get_payment_status("session") == "Pending"
	StubBraintreeClient.add_transaction("session")
	assert gateway.get_payment_status("session") == "Paid"


def test_a_settled_sale_takes_a_partial_refund(gateway):
	StubBraintreeClient.add_transaction("session", status="settled")

	assert gateway.refund_payment("session", 4, "USD").status == "processed"
	assert StubBraintreeClient.refunds[0]["amount"] == "4.00"
	assert StubBraintreeClient.voids == []


def test_an_unsettled_sale_is_only_voided_whole(gateway):
	sale = StubBraintreeClient.add_transaction("session")
	with pytest.raises(frappe.ValidationError):
		gateway.refund_payment("session", 4, "USD")
	assert StubBraintreeClient.voids == []

	assert gateway.refund_payment("session", 10, "USD").status == "processed"
	assert StubBraintreeClient.voids == [sale]


def test_a_webhook_is_verified_with_our_keys(gateway):
	notification = gateway.get_braintree_gateway().webhook_testing.sample_notification("check", "1")

	assert gateway.handle_webhook(urlencode(notification).encode(), {}) is None
	forged = notification | {"bt_signature": "public|forged"}
	with pytest.raises(Exception):
		gateway.handle_webhook(urlencode(forged).encode(), {})


def test_the_page_posts_the_card_to_the_host_and_escapes_what_it_shows(gateway, monkeypatch):
	template = jinja2.Environment().from_string(CHECKOUT_TEMPLATE.read_text())
	template.globals["_"] = lambda text: text

	html = template.render(
		title="Pay",
		session="s",
		amount="1.00",
		currency="USD",
		email="</script><script>alert(1)</script>",
		three_d_secure=True,
		cancel_url='"><script>alert(2)</script>',
		client_token="token",
		csrf_token="csrf",
		pay_url=f"{ENDPOINT}.pay",
	)

	assert f'fetch("{ENDPOINT}.pay"' in html
	assert "<script>alert" not in html


class FakePayment:
	name = "GPR-1"
	order_ref = "session"
	amount = 10
	currency_code = "USD"
	status = "Pending"
	success_url = "/paid"
	gateway_transaction_ref = None

	def lock_row(self):
		pass

	def db_set(self, fieldname, value, update_modified=True):
		setattr(self, fieldname, value)

	def save(self, ignore_permissions=False):
		pass


def test_a_shopper_is_charged_once(gateway, monkeypatch):
	monkeypatch.setattr(frappe, "get_single", lambda doctype: gateway, raising=False)
	payment = FakePayment()

	assert braintree_gateway.charge_request(payment, VALID_NONCE) == {"redirect_url": "/paid"}
	assert payment.status == "Paid"
	assert braintree_gateway.charge_request(payment, VALID_NONCE) == {"redirect_url": "/paid"}
	assert len(StubBraintreeClient.sales) == 1


def test_a_charge_whose_order_failed_is_not_charged_again(gateway, monkeypatch):
	monkeypatch.setattr(frappe, "get_single", lambda doctype: gateway, raising=False)
	payment = FakePayment()
	payment.gateway_transaction_ref = "sale_1"

	braintree_gateway.charge_request(payment, VALID_NONCE)

	assert StubBraintreeClient.sales == []
	assert payment.status == "Paid"
