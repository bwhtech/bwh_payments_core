import hashlib
import json
from urllib.parse import parse_qsl, urlencode

import frappe
import pytest
from gateways import make_gateway

from bwh_payments_core.connectors import GatewayRefusedError
from bwh_payments_core.connectors.payu.gateway import PayUGateway
from bwh_payments_core.connectors.payu.stub import StubPayUClient, build_payment_event, build_refund_event
from bwh_payments_core.models import LinkedAccountDetails

KEY = "payu_key"
SALT = "payu_salt"
ENDPOINT = "/api/method/shop.payu"
CUSTOMER = {"email": "asha@example.com", "phone": "9876543210"}
ACCOUNT_DETAILS = {
	"business_type": "proprietorship",
	"legal_name": "Asha Crafts",
	"contact_name": "Asha",
	"email": "asha@example.com",
	"phone": "9876543210",
	"pan": "ABCDE1234F",
	"address": {"line1": "1 Main Road", "city": "Pune", "state": "Maharashtra", "postal_code": "411001"},
	"bank_account_number": "123456789012",
	"ifsc_code": "HDFC0000001",
	"beneficiary_name": "Asha Crafts",
	"terms_accepted": True,
}


class FakeAccount(frappe._dict):
	def db_set(self, fieldname, value):
		self[fieldname] = value


@pytest.fixture(autouse=True)
def reset_payu():
	StubPayUClient.reset()


@pytest.fixture
def gateway():
	return make_gateway(
		PayUGateway,
		checkout_endpoint=ENDPOINT,
		merchant_key=KEY,
		merchant_salt=SALT,
		test_mode=1,
		success_url="/paid",
		failure_url="/failed",
		parent_mid="8000001",
	)


def make_request(**fields):
	return frappe._dict(
		{
			"name": "GPR-1",
			"order_ref": "txn_1",
			"amount": 100,
			"currency_code": "INR",
			"customer_forenames": "Asha",
			"customer_email": "asha@example.com",
			"customer_phone": "9876543210",
			**fields,
		}
	)


def test_the_checkout_opens_on_the_host_endpoint(gateway):
	session = gateway.create_session(100, "INR", reference="GPR-1", customer=CUSTOMER)

	assert session.redirect_url.endswith(f"{ENDPOINT}.start_checkout?request=GPR-1")
	assert session.success_url == "/paid?reference_id=GPR-1"


def test_a_host_without_an_endpoint_is_told(gateway):
	gateway.checkout_endpoint = None

	with pytest.raises(NotImplementedError):
		gateway.create_session(100, "INR", reference="GPR-1", customer=CUSTOMER)


@pytest.mark.parametrize("currency, customer", [("USD", CUSTOMER), ("INR", {"email": "asha@example.com"})])
def test_a_checkout_payu_would_refuse_is_refused_here(gateway, currency, customer):
	with pytest.raises(frappe.ValidationError):
		gateway.create_session(100, currency, reference="GPR-1", customer=customer)


@pytest.mark.parametrize(
	"test_mode, host", [(1, "https://test.payu.in/_payment"), (0, "https://secure.payu.in/_payment")]
)
def test_the_form_is_signed_with_the_documented_hash(gateway, test_mode, host):
	gateway.test_mode = test_mode

	action, fields = gateway.build_checkout_form(make_request())

	signed = f"{KEY}|txn_1|100.00|GPR-1|Asha|asha@example.com|||||||||||{SALT}"
	assert action == host
	assert fields["hash"] == hashlib.sha512(signed.encode()).hexdigest()


def test_the_split_request_is_signed_after_the_salt(gateway):
	split = frappe._dict(account_id="child_a", transfer_id="txn_1-1", amount=90)

	fields = gateway.build_checkout_form(make_request(splits=[split]))[1]

	signed = f"{KEY}|txn_1|100.00|GPR-1|Asha|asha@example.com|||||||||||{SALT}|{fields['splitRequest']}"
	assert fields["hash"] == hashlib.sha512(signed.encode()).hexdigest()


@pytest.mark.parametrize(
	"unmappedstatus, status",
	[
		(" Captured ", "Paid"),
		("userCancelled", "Cancelled"),
		("autorefund", "Not Paid"),
		("failed", "Pending"),
		("who_knows", "Pending"),
	],
)
def test_the_status_map(gateway, unmappedstatus, status):
	StubPayUClient.set_status("txn_1", unmappedstatus)

	assert gateway.get_payment_status("txn_1") == status


@pytest.mark.parametrize(
	"extra", [{}, {"additional_charges": "12.50"}, {"split_info": '{"splitStatus":"success"}'}]
)
def test_a_signed_event_is_accepted(gateway, extra):
	event = gateway.handle_webhook(build_payment_event("txn_1", KEY, SALT, **extra), {})

	assert (event.session_id, event.status) == ("txn_1", "Paid")


def test_a_forged_or_foreign_event_is_rejected(gateway):
	forged = dict(parse_qsl(build_payment_event("txn_1", KEY, SALT).decode())) | {"amount": "1.00"}

	for payload in (
		urlencode(forged).encode(),
		build_payment_event("txn_1", KEY, "wrong_salt"),
		build_payment_event("txn_1", "other_key", SALT),
	):
		with pytest.raises(frappe.ValidationError):
			gateway.handle_webhook(payload, {})


def test_an_unsigned_refund_event_is_read_back_from_payu(gateway):
	mihpayid = StubPayUClient.pay("txn_1")
	StubPayUClient.add_refund("1001", "SUCCESS", mihpayid, "40.00")

	event = gateway.handle_webhook(build_refund_event("1001", amt="999.00"), {})

	assert (event.refund_id, event.status, event.refund_amount) == ("1001", "processed", 40)


def test_a_refund_event_that_names_the_capture_is_ignored(gateway):
	StubPayUClient.pay("txn_1")
	[capture] = StubPayUClient.refunds

	assert gateway.handle_webhook(build_refund_event(capture), {}) is None


def test_a_refund_carries_the_key_payu_dedupes_on(gateway):
	mihpayid = StubPayUClient.pay("txn_1")

	result = gateway.refund_payment("txn_1", 40, "INR", idempotency_key="GR-1", transaction_ref=mihpayid)

	assert result.status == "pending"
	assert StubPayUClient.created_refunds == [{"var1": mihpayid, "var2": "GR-1", "var3": "40.00"}]


def test_a_payment_that_was_not_captured_is_refused(gateway):
	with pytest.raises(GatewayRefusedError):
		gateway.refund_payment("txn_1", 40, "INR")


def test_splits_are_off_until_the_host_enables_them(gateway):
	assert gateway.split_currencies() == ()
	gateway.enable_splits = 1
	assert gateway.split_currencies() == ("INR",)


def test_a_resubmitted_payee_keeps_its_child_merchant(gateway):
	account = FakeAccount(name="GLA-1")
	details = LinkedAccountDetails(**ACCOUNT_DETAILS)
	StubPayUClient.fail_next_onboarding_call("bank")
	with pytest.raises(frappe.ValidationError):
		gateway.submit_linked_account(account, details)

	gateway.submit_linked_account(account, details)

	reference = json.loads(account.gateway_reference)
	assert len(StubPayUClient.created_children) == 1
	assert [update["uuid"] for update in StubPayUClient.bank_updates] == [reference["uuid"]]


def test_a_payee_is_active_only_with_a_key_to_pay(gateway):
	account = FakeAccount(gateway_reference=json.dumps({"uuid": "u", "mid": "42"}))
	reasons = [{"field": "pan", "reason": "blurred"}]

	for completed, pg_key, rejections, status in (
		(True, "child_key", [], "Active"),
		(True, None, [], "Pending"),
		(False, None, reasons, "Needs Clarification"),
	):
		StubPayUClient.set_sub_account("42", completed, pg_key, rejections)
		assert gateway.get_linked_account_state(account).status == status
