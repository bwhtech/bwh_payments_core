import json

import frappe
import pytest

from bwh_payments_core.connectors.payu.gateway import build_split_refund, build_split_request
from bwh_payments_core.engine.payment_request import GatewayPaymentRequestMixin
from bwh_payments_core.engine.splits import SplitPaymentRequestMixin
from bwh_payments_core.splits import SplitRefund, allocate_refund


def take(paid: int, refunded_before: int, refund: int, amount: int, taken: int = 0) -> int:
	return allocate_refund(paid, refunded_before, refund, [(amount, taken)])[0]


def test_a_full_refund_takes_the_whole_split():
	assert allocate_refund(100000, 0, 100000, [(90000, 0), (5000, 0)]) == [90000, 5000]


def test_two_partial_refunds_add_up_exactly():
	first = take(100000, 0, 33333, 90000)
	second = take(100000, 33333, 66667, 90000, taken=first)

	assert first + second == 90000


def test_a_retry_after_a_failed_refund_takes_nothing_twice():
	assert take(100000, 33333, 33333, 90000, taken=29999) == 30000


def test_the_takes_never_add_up_to_more_than_the_refund():
	assert allocate_refund(100, 0, 2, [(45, 0), (45, 0)]) == [0, 0]
	assert allocate_refund(100, 2, 1, [(45, 0), (45, 0)]) == [1, 0]


def test_a_host_that_lists_document_first_is_refused():
	class Document:
		def update_child_table(self, fieldname, df=None):
			pass

	with pytest.raises(TypeError, match="must list SplitPaymentRequestMixin before Document"):
		type("PaymentRequest", (Document, SplitPaymentRequestMixin), {})

	host = type("PaymentRequest", (SplitPaymentRequestMixin, Document), {})
	# The controller Frappe builds for a customised doctype extends the host's class.
	assert issubclass(type("CustomPaymentRequest", (host,), {}), SplitPaymentRequestMixin)


def test_the_platform_share_goes_on_the_first_payee():
	request = frappe._dict(
		amount=1000,
		currency_code="INR",
		splits=[
			frappe._dict(account_id="child_a", transfer_id="txn-1", amount=600),
			frappe._dict(account_id="child_b", transfer_id="txn-2", amount=300),
		],
	)

	assert json.loads(build_split_request(request)) == {
		"type": "absolute",
		"splitInfo": {
			"child_a": {
				"aggregatorSubTxnId": "txn-1",
				"aggregatorSubAmt": "600.00",
				"aggregatorCharges": "100.00",
			},
			"child_b": {
				"aggregatorSubTxnId": "txn-2",
				"aggregatorSubAmt": "300.00",
				"aggregatorCharges": "0.00",
			},
		},
	}


def test_split_refund_amounts_add_up_to_the_refund():
	split_refunds = [SplitRefund("a", "child_a", 0), SplitRefund("b", "child_b", 3000)]

	assert build_split_refund(40, "INR", split_refunds) == {
		"child_a": {"amount": "10.00", "aggregatorRefundAmount": "10.00"},
		"child_b": {"amount": "30.00", "aggregatorRefundAmount": "0.00"},
	}


@pytest.mark.parametrize(
	"splits, resend, commits", [(["split"], True, 1), (["split"], False, 0), ([], True, 0)]
)
def test_each_resent_split_refund_is_committed_before_the_next(monkeypatch, splits, resend, commits):
	monkeypatch.setattr(GatewayPaymentRequestMixin, "dispatch_refund", lambda *args: None)
	payment_request = SplitPaymentRequestMixin()
	payment_request.splits = splits

	payment_request.dispatch_refund(None, None, resend)

	assert frappe.db.commits == commits
