import frappe
import pytest
import requests
from gateways import make_gateway
from payment_requests import FakeIntegrationRequest, FakePaymentRequest, FakeReferenceDocument

from bwh_payments_core.connectors import GatewayRefusedError, GatewayUnavailableError
from bwh_payments_core.connectors.razorpay import live
from bwh_payments_core.connectors.razorpay.gateway import RazorpayGateway
from bwh_payments_core.connectors.razorpay.stub import StubRazorpayClient
from bwh_payments_core.engine import webhook
from bwh_payments_core.engine.refund import GatewayRefundMixin
from bwh_payments_core.models import WebhookEvent


class FakeRefund(GatewayRefundMixin):
	doctype = "Gateway Refund"
	table = {}  # noqa: RUF012

	def __init__(self, values: dict):
		self.name = f"refund-{len(self.table) + 1:04}"
		self.status = "Pending"
		self.refund_id = self.payment_entry = self.last_webhook_event_id = self.error = None
		self.__dict__.update(values)
		self.flags = frappe._dict()
		self.saved_status = self.status

	def insert(self, ignore_permissions=False):
		self.table[self.name] = self
		return self

	def save(self, ignore_permissions=False):
		self.on_update()
		self.saved_status = self.status

	def has_value_changed(self, fieldname):
		return self.status != self.saved_status

	def lock_row(self):
		pass


@pytest.fixture
def refunds(monkeypatch):
	"""The Gateway Refund table, for the few queries the engine makes on it."""
	FakeRefund.table = {}
	StubRazorpayClient.reset()
	get_doc = frappe.get_doc

	def get_refund_or_doc(doctype, name=None, for_update=False):
		if isinstance(doctype, dict) and doctype["doctype"] == FakeRefund.doctype:
			return FakeRefund(doctype)
		return FakeRefund.table[name] if doctype == FakeRefund.doctype else get_doc(doctype, name)

	def get_all(doctype, filters=None, pluck=None):
		rows = [row for row in FakeRefund.table.values() if matches(row, filters)]
		return [getattr(row, pluck) for row in rows]

	monkeypatch.setattr(frappe, "get_doc", get_refund_or_doc)
	monkeypatch.setattr(frappe, "get_all", get_all, raising=False)
	monkeypatch.setattr(frappe, "has_permission", lambda *args, **kwargs: True, raising=False)
	monkeypatch.setattr(
		type(frappe.db),
		"get_value",
		lambda self, doctype, filters, field, for_update=False: next(
			iter(get_all(doctype, filters, field)), None
		),
		raising=False,
	)
	monkeypatch.setattr(
		type(frappe.db),
		"get_values",
		lambda self, doctype, filters, field, for_update=False, pluck=False: get_all(doctype, filters, field),
		raising=False,
	)
	return FakeRefund.table


def matches(row, filters: dict) -> bool:
	for fieldname, wanted in filters.items():
		value = getattr(row, fieldname)
		if isinstance(wanted, list):
			if bool(value) != (wanted[1] == "set"):
				return False
		elif value != wanted:
			return False
	return True


class PaidRequest(FakePaymentRequest):
	def __init__(self, amount: float = 1000, gateway_class=RazorpayGateway):
		link_id = StubRazorpayClient.add_link()
		payment_id = StubRazorpayClient.pay(link_id)
		super().__init__(
			make_gateway(gateway_class, currency="INR"),
			status="Paid",
			order_ref=link_id,
			gateway_transaction_ref=payment_id,
			amount=amount,
			currency_code="INR",
			gateway="Razorpay",
			refund_id=None,
		)
		FakeReferenceDocument.run_method = lambda *args: None
		FakeReferenceDocument()


class KeylessGateway(RazorpayGateway):
	"""A gateway that cannot tell a resend from a new refund."""

	idempotent_refunds = False


def test_a_refund_without_an_answer_stays_pending_and_keeps_its_amount(refunds):
	payment_request = PaidRequest(1000)
	StubRazorpayClient.lose_next_refund_answer = True

	refund = payment_request.create_refund(200)

	assert (refund.status, refund.refund_id) == ("Pending", None)
	assert payment_request.get_remaining_refundable_amount() == 800
	assert len(frappe.error_logs) == 1


def test_a_refund_without_an_answer_is_made_once_when_sent_again(refunds):
	payment_request = PaidRequest(1000)
	StubRazorpayClient.lose_next_refund_answer = True
	refund = payment_request.create_refund(200)

	payment_request.sync_refunds()

	assert len(StubRazorpayClient.created_refunds) == 1
	assert refund.status == "Processed"
	assert refund.refund_id in StubRazorpayClient.refunds
	assert payment_request.refund_amount == 200


def test_a_full_refund_without_an_answer_cannot_be_made_twice(refunds):
	payment_request = PaidRequest(1000)
	StubRazorpayClient.lose_next_refund_answer = True
	payment_request.create_refund()

	with pytest.raises(frappe.ValidationError):
		payment_request.create_refund(1000)

	assert len(StubRazorpayClient.created_refunds) == 1


def test_the_webhook_of_a_refund_without_an_answer_settles_it(refunds):
	payment_request = PaidRequest(1000)
	StubRazorpayClient.lose_next_refund_answer = True
	refund = payment_request.create_refund(200)
	refund_id = next(iter(StubRazorpayClient.refunds))
	log = FakeIntegrationRequest(WebhookEvent(refund_id=refund_id, status="processed", refund_amount=200))

	webhook.process_webhook(log.name)

	assert (log.status, refund.status, refund.refund_id) == ("Completed", "Processed", refund_id)
	assert list(refunds) == [refund.name]


def test_a_refused_refund_fails_and_frees_its_amount(refunds):
	payment_request = PaidRequest(1000)
	StubRazorpayClient.next_refund_status = "failed"

	with pytest.raises(GatewayRefusedError):
		payment_request.create_refund(200)

	assert [refund.status for refund in refunds.values()] == ["Failed"]
	assert payment_request.get_remaining_refundable_amount() == 1000


def test_a_gateway_without_refund_keys_still_fails_a_refund_on_any_error(refunds):
	payment_request = PaidRequest(1000, KeylessGateway)
	StubRazorpayClient.lose_next_refund_answer = True

	with pytest.raises(GatewayUnavailableError):
		payment_request.create_refund(200)

	assert [refund.status for refund in refunds.values()] == ["Failed"]


def http_error(status_code: int) -> requests.HTTPError:
	response = requests.Response()
	response.status_code = status_code
	response._content = b'{"error": {"description": "No"}}'
	return requests.HTTPError(response=response)


@pytest.mark.parametrize(
	("error", "raised"),
	[
		(requests.Timeout(), GatewayUnavailableError),
		(requests.ConnectionError(), GatewayUnavailableError),
		(http_error(408), GatewayUnavailableError),
		(http_error(409), GatewayUnavailableError),
		(http_error(429), GatewayUnavailableError),
		(http_error(502), GatewayUnavailableError),
		(http_error(400), GatewayRefusedError),
		(http_error(401), GatewayRefusedError),
	],
)
def test_only_a_razorpay_no_is_a_refusal(monkeypatch, error, raised):
	def fail(*args, **kwargs):
		raise error

	monkeypatch.setattr(live, "make_post_request", fail)

	with pytest.raises(raised):
		live.LiveRazorpayClient("key", "secret").create_refund("pay_1", 20000, "refund-0001")


def test_the_live_refund_carries_its_key(monkeypatch):
	calls = []

	def answer(url, **kwargs):
		calls.append(kwargs)
		return {"id": "rfnd_1", "status": "processed", "amount": 20000}

	monkeypatch.setattr(live, "make_post_request", answer)
	live.LiveRazorpayClient("key", "secret").create_refund("pay_1", 20000, "refund-0001")

	assert calls[0]["headers"]["X-Refund-Idempotency"] == "refund-0001"
	assert calls[0]["json"] == {"amount": 20000}
	assert calls[0]["timeout"] == 30


def refuse_requests(*args, **kwargs):
	live.throw_request_error("refund", http_error(401))


def test_a_refused_resend_keeps_the_refund_pending_and_its_amount_reserved(refunds, monkeypatch):
	payment_request = PaidRequest(1000)
	StubRazorpayClient.lose_next_refund_answer = True
	refund = payment_request.create_refund()

	with monkeypatch.context() as patch:
		patch.setattr(StubRazorpayClient, "create_refund", refuse_requests)
		payment_request.sync_refunds()
	payment_request.sync_refunds()

	assert (refund.status, refund.refund_id) == ("Pending", None)
	assert "rejected" in refund.error
	with pytest.raises(frappe.ValidationError):
		payment_request.create_refund(1000)
	assert len(StubRazorpayClient.created_refunds) == 1


def test_a_refused_first_send_fails_the_refund(refunds, monkeypatch):
	payment_request = PaidRequest(1000)
	monkeypatch.setattr(StubRazorpayClient, "create_refund", refuse_requests)

	with pytest.raises(GatewayRefusedError):
		payment_request.create_refund(200)

	assert [refund.status for refund in refunds.values()] == ["Failed"]


def test_a_refund_the_gateway_reports_failed_on_a_resend_is_failed(refunds):
	payment_request = PaidRequest(1000)
	StubRazorpayClient.lose_next_refund_answer = True
	refund = payment_request.create_refund(200)
	StubRazorpayClient.set_refund_status(next(iter(StubRazorpayClient.refunds)), "failed")

	payment_request.sync_refunds()

	assert refund.status == "Failed"
	assert payment_request.get_remaining_refundable_amount() == 1000
