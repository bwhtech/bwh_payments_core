import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
import pytest
from gateways import make_gateway
from payment_requests import REASON_FIELDS, FakeIntegrationRequest, FakePaymentRequest, FakeReferenceDocument

from bwh_payments_core.connectors import GatewayUnavailableError
from bwh_payments_core.connectors.mpesa.base import (
	MpesaCredentialsError,
	MpesaMerchantSetupError,
	MpesaSubscriberBusyError,
)
from bwh_payments_core.connectors.mpesa.gateway import (
	MPESA_REFERENCE_HEADER,
	MPESA_RESULT_STATUS_MAP,
	MPESA_TOKEN_HEADER,
	MpesaGateway,
	format_account_reference,
	format_mpesa_phone,
	format_mpesa_phone_for_display,
	get_daraja_transaction_type,
	get_mpesa_result,
	mask_mpesa_phone,
	normalize_mpesa_phone,
	sign_callback_token,
)
from bwh_payments_core.connectors.mpesa.live import LiveMpesaClient
from bwh_payments_core.connectors.mpesa.stub import (
	StubMpesaClient,
	build_reversal_result,
	build_stk_callback,
)
from bwh_payments_core.contract import PaymentGatewayBase
from bwh_payments_core.engine import webhook
from bwh_payments_core.models import WebhookEvent

WEBHOOK_SECRET = "mpesa_webhook_secret_token"
PASSKEY = "bfb279f9aa9bdbcf158e97dd71a467cd2e0c893059b10f78e6b72ada1ed2c919"
CALLBACK_URL = "https://shop.test/api/method/payments.handle_webhook?gateway=M-Pesa"
SUCCESS_URL = "https://shop.test/en/account/orders/confirmation"
RETURN_URL = "https://shop.test/api/method/payments.return_from_gateway?request=GPR-1"


class FakeHttpResponse:
	def __init__(self, status_code: int, body: dict | str):
		self.status_code = status_code
		self._body = body

	def json(self):
		if isinstance(self._body, str):
			raise ValueError("not json")
		return self._body

	def raise_for_status(self):
		if self.status_code >= 400:
			raise FakeHttpError(self)


class FakeHttpError(Exception):
	def __init__(self, response: FakeHttpResponse | None = None):
		super().__init__("HTTP error")
		self.response = response


class TestMpesaGateway(unittest.TestCase):
	def setUp(self):
		StubMpesaClient.reset()
		self.settings = make_gateway(MpesaGateway)
		self.settings.update(
			{
				"consumer_key": "zz_consumer_key",
				"consumer_secret": "zz_consumer_secret",
				"online_passkey": PASSKEY,
				"business_shortcode": "174379",
				"till_number": "",
				"transaction_type": "Pay Bill",
				"test_mode": 1,
				"webhook_secret": WEBHOOK_SECRET,
				"callback_url": CALLBACK_URL,
				"success_url": SUCCESS_URL,
			}
		)

	def test_create_session_sends_daraja_stk_push_and_returns_confirmation_redirect(self):
		session = self.settings.create_session(
			500,
			"KES",
			reference="GPR-0001",
			customer={"phone": "0712 345 678"},
		)

		self.assertIn(session.session_id, StubMpesaClient.requests)
		self.assertIn("reference_id=GPR-0001", session.redirect_url)
		self.assertEqual(session.redirect_url, session.success_url)

		sent = StubMpesaClient.created_requests[-1]
		self.assertEqual(sent["BusinessShortCode"], "174379")
		self.assertEqual(sent["TransactionType"], "CustomerPayBillOnline")
		self.assertEqual(sent["Amount"], 500)
		self.assertEqual(sent["PartyA"], 254712345678)
		self.assertEqual(sent["PartyB"], "174379")
		self.assertEqual(sent["PhoneNumber"], 254712345678)
		self.assertEqual(sent["AccountReference"], "GPR0001")
		self.assertLessEqual(len(sent["TransactionDesc"]), 13)

		decoded_password = base64.b64decode(sent["Password"]).decode("utf-8")
		self.assertEqual(decoded_password, f"174379{PASSKEY}{sent['Timestamp']}")

		parsed_callback = urlparse(sent["CallBackURL"])
		query = parse_qs(parsed_callback.query)
		self.assertEqual(query["gateway"], ["M-Pesa"])
		self.assertEqual(query["reference"], ["GPR-0001"])
		self.assertEqual(query["token"], [sign_callback_token(WEBHOOK_SECRET, "GPR-0001")])

	def test_buy_goods_uses_till_number_as_party_b(self):
		self.settings.update(
			{
				"business_shortcode": "600999",
				"till_number": "123456",
				"transaction_type": "Buy Goods",
				"test_mode": 0,
			}
		)

		self.settings.create_session(250, "KES", reference="GPR-0002", customer={"phone": "+254712345678"})

		sent = StubMpesaClient.created_requests[-1]
		self.assertEqual(sent["TransactionType"], "CustomerBuyGoodsOnline")
		self.assertEqual(sent["BusinessShortCode"], "600999")
		self.assertEqual(sent["PartyB"], "123456")

		self.settings.update({"till_number": " "})
		with self.assertRaises(frappe.ValidationError) as raised:
			self.settings.create_session(250, "KES", reference="GPR-0002", customer={"phone": "0712345678"})
		self.assertIn("Enter the Till Number to use Buy Goods", str(raised.exception))
		self.assertEqual(len(StubMpesaClient.created_requests), 1)

	def test_return_url_overrides_success_url(self):
		self.settings.update({"success_url": ""})

		session = self.settings.create_session(
			100,
			"KES",
			reference="GPR-1",
			customer={"phone": "0712345678"},
			return_url=RETURN_URL,
		)

		self.assertEqual(session.redirect_url, RETURN_URL)

	def test_non_kes_currency_is_refused_before_calling_daraja(self):
		self.assertEqual(self.settings.supported_currencies(), ("KES",))

		with self.assertRaises(frappe.ValidationError):
			self.settings.create_session(100, "USD", reference="GPR-3", customer={"phone": "0712345678"})

		self.assertEqual(StubMpesaClient.created_requests, [])

	def test_kenyan_phone_formats_normalise_to_msisdn(self):
		for raw, expected in [
			("0712345678", "254712345678"),
			("0712 345 678", "254712345678"),
			("0112345678", "254112345678"),
			("+254712345678", "254712345678"),
			("+254 0712 345 678", "254712345678"),
			("254712345678", "254712345678"),
			("712345678", "254712345678"),
			("112345678", "254112345678"),
		]:
			with self.subTest(raw=raw):
				self.assertEqual(format_mpesa_phone(raw), expected)

	def test_invalid_or_missing_phone_is_rejected_before_calling_daraja(self):
		for bad, message in [
			(None, "Enter your M-Pesa phone number."),
			("", "Enter your M-Pesa phone number."),
			("   ", "Enter your M-Pesa phone number."),
			("12345", "Enter a Kenyan mobile number, for example 0712 345 678."),
			("+919876543210", "Enter a Kenyan mobile number, for example 0712 345 678."),
			("0201234567", "Enter a Kenyan mobile number, for example 0712 345 678."),
			("          071234567899", "Enter a Kenyan mobile number, for example 0712 345 678."),
		]:
			with self.subTest(phone=bad):
				with self.assertRaises(frappe.ValidationError) as raised:
					self.settings.create_session(100, "KES", reference="GPR-4", customer={"phone": bad})
				self.assertEqual(str(raised.exception), message)

		self.assertEqual(StubMpesaClient.created_requests, [])

	def test_amounts_under_one_kes_are_rejected_and_fractional_kes_rounds_up(self):
		with self.assertRaises(frappe.ValidationError):
			self.settings.create_session(0.4, "KES", reference="GPR-5", customer={"phone": "0712345678"})

		self.assertEqual(StubMpesaClient.created_requests, [])

		self.settings.create_session(100.01, "KES", reference="GPR-5B", customer={"phone": "0712345678"})
		self.assertEqual(StubMpesaClient.created_requests[-1]["Amount"], 101)

	def test_signed_callback_requires_a_reference_and_never_emits_raw_webhook_secret(self):
		with self.assertRaises(frappe.ValidationError):
			self.settings.create_session(100, "KES", reference=None, customer={"phone": "0712345678"})

		self.assertEqual(StubMpesaClient.created_requests, [])

	def test_account_reference_is_alphanumeric_and_capped_at_twelve_chars(self):
		self.assertEqual(format_account_reference("GPR-2026-00012345"), "GPR202600012")
		self.assertEqual(format_account_reference(None), "Order")

	def test_get_payment_status_maps_daraja_result_codes(self):
		checkout_id = StubMpesaClient.add_request()
		self.assertEqual(self.settings.get_payment_status(checkout_id), "Pending")

		StubMpesaClient.pay(checkout_id)
		self.assertEqual(self.settings.get_payment_status(checkout_id), "Paid")

		StubMpesaClient.cancel(checkout_id)
		self.assertEqual(self.settings.get_payment_status(checkout_id), "Cancelled")

		StubMpesaClient.expire(checkout_id)
		self.assertEqual(self.settings.get_payment_status(checkout_id), "Expired")

		for code, status, reason_code in [
			("1", "Not Paid", "insufficient_funds"),
			("2001", "Not Paid", "wrong_pin"),
			("1025", "Expired", "prompt_not_sent"),
		]:
			with self.subTest(code=code):
				StubMpesaClient.fail(checkout_id, result_code=code)
				result = self.settings.get_payment_result(checkout_id)
				self.assertEqual((result.status, result.reason_code), (status, reason_code))
				self.assertEqual(self.settings.get_payment_status(checkout_id), status)

	def test_a_query_reports_the_reason_and_the_daraja_text(self):
		checkout_id = StubMpesaClient.add_request()
		StubMpesaClient.expire(checkout_id)

		result = self.settings.get_payment_result(checkout_id)

		self.assertEqual(result.status, "Expired")
		self.assertEqual(result.reason_code, "phone_unreachable")
		self.assertEqual(result.gateway_code, "1037")
		self.assertEqual(result.gateway_message, "DS timeout user cannot be reached")

	def test_a_processing_query_stays_pending(self):
		checkout_id = StubMpesaClient.add_request()
		StubMpesaClient.processing(checkout_id)

		result = self.settings.get_payment_result(checkout_id)

		self.assertEqual((result.status, result.reason_code), ("Pending", "processing"))

	def test_rejected_stk_push_throws_validation_error(self):
		StubMpesaClient.reject_next_push("Invalid Access Token")

		with self.assertRaises(frappe.ValidationError) as raised:
			self.settings.create_session(100, "KES", reference="GPR-6", customer={"phone": "0712345678"})

		self.assertIn("Invalid Access Token", str(raised.exception))

	def deliver_callback(
		self,
		payload: bytes,
		token: str | None = None,
		reference: str | None = None,
		via_query: bool = True,
	):
		previous_request = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", previous_request)

		headers = {}
		if via_query:
			args = {}
			if token is not None:
				args["token"] = token
			if reference is not None:
				args["reference"] = reference
			frappe.local.request = SimpleNamespace(args=args)
		else:
			frappe.local.request = None
			if token is not None:
				headers[MPESA_TOKEN_HEADER] = token
			if reference is not None:
				headers[MPESA_REFERENCE_HEADER] = reference

		return self.settings.handle_webhook(payload, headers)

	def test_signed_stk_callback_extracts_paid_status_receipt_and_requests_status_sync(self):
		payload = build_stk_callback("ws_CO_123", result_code=0, amount=500, receipt_number="LGR7OWQX0R")
		token = sign_callback_token(WEBHOOK_SECRET, "GPR-1")

		event = self.deliver_callback(payload, token=token, reference="GPR-1")

		self.assertEqual(event.session_id, "ws_CO_123")
		self.assertEqual(event.status, "Paid")
		self.assertTrue(event.sync_status)
		self.assertIsNone(event.reason_code)
		self.assertEqual(event.transaction_ref, "LGR7OWQX0R")
		self.assertEqual(event.reference, "GPR-1")
		self.assertTrue(event.event_id)

	def test_signed_header_callback_is_accepted_with_matching_reference(self):
		payload = build_stk_callback("ws_CO_456", result_code=1032, result_desc="Cancelled by user")
		token = sign_callback_token(WEBHOOK_SECRET, "GPR-2")

		event = self.deliver_callback(payload, token=token, reference="GPR-2", via_query=False)

		self.assertEqual(event.session_id, "ws_CO_456")
		self.assertEqual(event.status, "Cancelled")
		self.assertFalse(event.sync_status)
		self.assertEqual(event.reason_code, "cancelled_by_user")
		self.assertEqual(event.reference, "GPR-2")
		self.assertIsNone(event.transaction_ref)

	def test_callback_maps_timeout_and_failure_codes(self):
		token = sign_callback_token(WEBHOOK_SECRET, "GPR-3")
		for code, expected, reason_code in [
			(1037, "Expired", "phone_unreachable"),
			(1025, "Expired", "prompt_not_sent"),
			(1, "Not Paid", "insufficient_funds"),
			(2001, "Not Paid", "wrong_pin"),
		]:
			with self.subTest(code=code):
				payload = build_stk_callback("ws_CO_789", result_code=code, result_desc="Daraja text")
				event = self.deliver_callback(payload, token=token, reference="GPR-3")
				self.assertEqual(event.status, expected)
				self.assertFalse(event.sync_status)
				self.assertEqual(event.reason_code, reason_code)
				self.assertEqual(event.gateway_code, str(code))
				self.assertEqual(event.gateway_message, "Daraja text")

	def test_callback_rejects_missing_wrong_raw_secret_or_non_ascii_token(self):
		payload = build_stk_callback("ws_CO_123", result_code=0)

		for token, reference in [
			(None, "GPR-1"),
			("wrong-token", "GPR-1"),
			("héllo", "GPR-1"),
			# Raw webhook_secret must never be accepted without a signed reference.
			(WEBHOOK_SECRET, None),
			(WEBHOOK_SECRET, "GPR-1"),
			# A token signed for GPR-1 must not pass without its matching reference.
			(sign_callback_token(WEBHOOK_SECRET, "GPR-1"), None),
			(sign_callback_token(WEBHOOK_SECRET, "GPR-1"), "GPR-2"),
		]:
			with self.subTest(token=token, reference=reference):
				with self.assertRaises(frappe.ValidationError):
					self.deliver_callback(payload, token=token, reference=reference)

	def test_callback_handles_non_ascii_secret_and_malformed_json_shapes_safely(self):
		self.settings.update({"webhook_secret": "sëcrët_key"})
		token = sign_callback_token("sëcrët_key", "GPR-9")

		self.assertIsNone(self.deliver_callback(b"[1, 2, 3]", token=token, reference="GPR-9"))
		self.assertIsNone(self.deliver_callback(b'{"Body": "not-a-dict"}', token=token, reference="GPR-9"))
		bad_code = json.dumps(
			{"Body": {"stkCallback": {"CheckoutRequestID": "ws_CO_1", "ResultCode": True}}}
		).encode()
		with self.assertRaises(frappe.ValidationError):
			self.deliver_callback(bad_code, token=token, reference="GPR-9")

	def test_callback_is_rejected_when_webhook_secret_is_not_configured(self):
		self.settings.update({"webhook_secret": None})
		payload = build_stk_callback("ws_CO_123", result_code=0)

		with self.assertRaises(frappe.ValidationError):
			self.deliver_callback(payload, token=WEBHOOK_SECRET, reference="GPR-1")

	def test_non_stk_callback_body_is_ignored(self):
		payload = json.dumps({"Result": {"ResultCode": 0}}).encode()
		token = sign_callback_token(WEBHOOK_SECRET, "GPR-1")

		self.assertIsNone(self.deliver_callback(payload, token=token, reference="GPR-1"))

	def test_refund_payment_explains_manual_reversal(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self.settings.refund_payment("ws_CO_123", 100, "KES")

		self.assertIn("automatic refunds", str(raised.exception))

	def enable_reversals(self):
		self.settings.update({"initiator_name": "shop_api", "security_credential": "encrypted"})
		return frappe._dict(name="GPR-1", amount=100.5, gateway_transaction_ref="LGR7OWQX0R")

	def test_a_refund_reverses_the_whole_payment_and_waits_for_the_result(self):
		request = self.enable_reversals()

		result = self.settings.refund_payment("ws_CO_123", 100.5, "KES", request=request)

		[reversal] = StubMpesaClient.created_reversals
		self.assertEqual(result.status, "pending")
		self.assertEqual(reversal["TransactionID"], "LGR7OWQX0R")
		# What the shopper was charged: M-Pesa takes whole shillings, rounded up.
		self.assertEqual(reversal["Amount"], 101)
		self.assertIn("token=", reversal["ResultURL"])
		self.assertNotIn(WEBHOOK_SECRET, reversal["ResultURL"])

	def test_a_reversal_daraja_cannot_make_is_refused_here(self):
		request = self.enable_reversals()
		for amount, receipt in [(50, "LGR7OWQX0R"), (100.5, None)]:
			request.gateway_transaction_ref = receipt
			with self.subTest(amount=amount, receipt=receipt), self.assertRaises(frappe.ValidationError):
				self.settings.refund_payment("ws_CO_123", amount, "KES", request=request)

		request.gateway_transaction_ref = "LGR7OWQX0R"
		self.settings.update({"webhook_secret": None})
		with self.assertRaises(frappe.ValidationError):
			self.settings.refund_payment("ws_CO_123", 100.5, "KES", request=request)
		self.assertEqual(StubMpesaClient.created_reversals, [])

	def test_a_reversal_result_settles_the_refund_it_names(self):
		token = sign_callback_token(WEBHOOK_SECRET, "GPR-1")
		for result_code, status in [(0, "processed"), (2001, "failed")]:
			with self.subTest(result_code=result_code):
				event = self.deliver_callback(
					build_reversal_result("AG_1", result_code), token=token, reference="GPR-1"
				)
				self.assertEqual((event.refund_id, event.status, event.reference), ("AG_1", status, "GPR-1"))

		without_code = json.dumps({"Result": {"ConversationID": "AG_1"}}).encode()
		with self.assertRaises(frappe.ValidationError):
			self.deliver_callback(without_code, token=token, reference="GPR-1")


class TestLiveMpesaClient(unittest.TestCase):
	def test_live_client_authenticates_and_maps_processing_500_to_pending(self):
		client = LiveMpesaClient("key", "secret", test_mode=True)
		processing_response = FakeHttpResponse(
			500,
			{
				"requestId": "req-1",
				"errorCode": "500.001.1001",
				"errorMessage": "The transaction is being processed",
			},
		)
		fake_session = SimpleNamespace(post=lambda *args, **kwargs: processing_response)

		with (
			patch(
				"bwh_payments_core.connectors.mpesa.live.make_get_request",
				return_value={"access_token": "tok_123"},
			) as get_mock,
			patch(
				"bwh_payments_core.connectors.mpesa.live.get_request_session",
				return_value=fake_session,
			),
		):
			result = client.query_stk_push({"CheckoutRequestID": "ws_CO_pending"})

		self.assertEqual(result.checkout_request_id, "ws_CO_pending")
		self.assertIsNone(result.result_code)
		self.assertIn("sandbox.safaricom.co.ke", get_mock.call_args.args[0])
		self.assertEqual(get_mock.call_args.kwargs["timeout"], 15)

	def test_live_client_raises_gateway_unavailable_on_server_outage(self):
		client = LiveMpesaClient("key", "secret", test_mode=False)
		outage = FakeHttpError(FakeHttpResponse(503, {"errorMessage": "Service Unavailable"}))

		with (
			patch(
				"bwh_payments_core.connectors.mpesa.live.make_get_request",
				return_value={"access_token": "tok_live"},
			) as get_mock,
			patch(
				"bwh_payments_core.connectors.mpesa.live.make_post_request", side_effect=outage
			) as post_mock,
			self.assertRaises(GatewayUnavailableError),
		):
			client.stk_push({"Amount": 100})

		self.assertIn("api.safaricom.co.ke", get_mock.call_args.args[0])
		self.assertEqual(post_mock.call_args.kwargs["timeout"], 15)
		# Secrets must never reach Integration Request logs.
		self.assertNotIn("tok_live", dump_logs())
		self.assertNotIn("secret", dump_logs())


def dump_logs() -> str:
	return json.dumps([*frappe.inserted_docs, *frappe.deferred_docs, *frappe.error_logs], default=str)


def patch_live(get=None, post=None, session_post=None):
	"""Patch the HTTP calls LiveMpesaClient makes. Each argument is a return value or an exception."""

	def as_mock(value):
		return {"side_effect": value} if isinstance(value, (Exception, list)) else {"return_value": value}

	session = SimpleNamespace(post=lambda *args, **kwargs: session_post)
	return (
		patch("bwh_payments_core.connectors.mpesa.live.make_get_request", **as_mock(get)),
		patch("bwh_payments_core.connectors.mpesa.live.make_post_request", **as_mock(post)),
		patch("bwh_payments_core.connectors.mpesa.live.get_request_session", return_value=session),
	)


def http_error(status_code: int, body: dict | str = "") -> FakeHttpError:
	return FakeHttpError(FakeHttpResponse(status_code, body))


TOKEN = {"access_token": "tok_123", "expires_in": "3599"}
ACCEPTED_PUSH = {"CheckoutRequestID": "ws_CO_1", "ResponseCode": "0", "MerchantRequestID": "mr_1"}
SECURITY_CREDENTIAL = "A" * 342 + "=="

DARAJA_RESULTS = [
	("0", "Paid", None),
	("1", "Not Paid", "insufficient_funds"),
	("2", "Not Paid", "amount_below_minimum"),
	("3", "Not Paid", "amount_above_maximum"),
	("4", "Not Paid", "daily_limit_exceeded"),
	("8", "Not Paid", "merchant_setup"),
	("17", "Not Paid", "duplicate_request"),
	("1001", "Not Paid", "subscriber_busy"),
	("1019", "Expired", "expired"),
	("1025", "Expired", "prompt_not_sent"),
	("1032", "Cancelled", "cancelled_by_user"),
	("1037", "Expired", "phone_unreachable"),
	("1038", "Not Paid", "declined"),
	("2001", "Not Paid", "wrong_pin"),
	("2028", "Not Paid", "merchant_setup"),
	("SFC_IC0003", "Not Paid", "merchant_setup"),
	("8006", "Not Paid", "account_locked"),
	("4999", "Pending", "processing"),
]


@pytest.mark.parametrize("is_callback", [True, False])
@pytest.mark.parametrize(("code", "status", "reason_code"), DARAJA_RESULTS)
def test_every_daraja_result_code_maps_to_its_status_and_reason(code, status, reason_code, is_callback):
	for value in {code, int(code)} if code.isdigit() else {code}:
		result = get_mpesa_result(value, "Daraja text", is_callback=is_callback)

		assert (result.status, result.reason_code, result.gateway_code) == (status, reason_code, code)
		assert result.is_terminal is (status != "Pending")
		assert result.gateway_message == "Daraja text"
		assert MPESA_RESULT_STATUS_MAP[code] == status


@pytest.mark.parametrize("code", [None, "", " ", 4999, "4999"])
def test_an_empty_or_processing_code_stays_pending(code):
	for is_callback in (True, False):
		result = get_mpesa_result(code, None, is_callback=is_callback)

		assert (result.status, result.reason_code, result.is_terminal) == ("Pending", "processing", False)


def test_an_unknown_code_stays_pending_from_a_query_and_fails_from_a_callback():
	first = get_mpesa_result(9999, "Something new", is_callback=False)
	second = get_mpesa_result("9999", "Something new", is_callback=False)
	from_callback = get_mpesa_result(9999, "Something new", is_callback=True)

	assert (first.status, first.reason_code, first.is_terminal) == ("Pending", "unknown_result", False)
	assert second.status == "Pending"
	assert (from_callback.status, from_callback.reason_code) == ("Not Paid", "unknown_result")
	assert len(frappe.error_logs) == 1
	assert "9999" in frappe.error_logs[0]["title"]
	assert frappe.error_logs[0]["defer_insert"] is True
	assert frappe.cache.expiry["bwh_payments:mpesa_unknown_code:9999"] == 86400


def test_the_daraja_text_is_cut_to_255_characters():
	assert len(get_mpesa_result(1, "x" * 400, is_callback=True).gateway_message) == 255


def test_a_merchant_setup_code_writes_an_error_log_once():
	get_mpesa_result("SFC_IC0003", "Invalid shortcode", is_callback=True)
	get_mpesa_result("SFC_IC0003", "Invalid shortcode", is_callback=False)

	assert len(frappe.error_logs) == 1


@pytest.mark.parametrize(
	("raw", "expected"),
	[
		("0712345678", "254712345678"),
		("0712 345 678", "254712345678"),
		("0112345678", "254112345678"),
		("+254712345678", "254712345678"),
		("+254 0712 345 678", "254712345678"),
		("254712345678", "254712345678"),
		("712345678", "254712345678"),
		("112345678", "254112345678"),
		(None, None),
		("", None),
		("12345", None),
		("+919876543210", None),
		("0201234567", None),
		("          071234567899", None),
	],
)
def test_a_kenyan_mobile_number_is_normalised_or_refused(raw, expected):
	assert normalize_mpesa_phone(raw) == expected


def test_a_phone_number_is_shown_in_full_or_masked():
	assert format_mpesa_phone_for_display("254708374149") == "0708 374 149"
	assert format_mpesa_phone_for_display("+254 708 374 149") == "0708 374 149"
	assert format_mpesa_phone_for_display("12345") == "12345"
	assert mask_mpesa_phone("254708374149") == "0708 ••• 149"
	assert mask_mpesa_phone("12345") == ""


def test_a_phone_with_non_ascii_digits_is_refused():
	assert normalize_mpesa_phone("2547\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668") is None
	assert normalize_mpesa_phone("0712345678") == "254712345678"


def test_mpesa_expires_a_request_still_pending_after_fifteen_minutes():
	assert MpesaGateway.pending_timeout_seconds == 900


def test_mpesa_asks_for_a_phone_names_its_receipt_and_verifies_late_payments():
	assert MpesaGateway.collects_phone is True
	assert MpesaGateway.receipt_label == "M-Pesa receipt"
	assert MpesaGateway.verify_late_payment is True
	assert PaymentGatewayBase.collects_phone is False
	assert PaymentGatewayBase.receipt_label is None
	assert PaymentGatewayBase.verify_late_payment is False


def test_an_unknown_transaction_type_is_refused():
	assert get_daraja_transaction_type(" Buy Goods ") == "CustomerBuyGoodsOnline"
	for value in ("Send Money", "CustomerSendMoney"):
		with pytest.raises(frappe.ValidationError, match="Select Pay Bill or Buy Goods"):
			get_daraja_transaction_type(value)


def test_an_empty_transaction_type_stays_pay_bill():
	for value in (None, "", " "):
		assert get_daraja_transaction_type(value) == "CustomerPayBillOnline"


class MpesaSettingsTestCase(unittest.TestCase):
	def setUp(self):
		StubMpesaClient.reset()
		self.settings = make_gateway(MpesaGateway)
		self.settings.update(
			{
				"consumer_key": "zz_consumer_key",
				"consumer_secret": "zz_consumer_secret",
				"online_passkey": PASSKEY,
				"business_shortcode": "174379",
				"till_number": "",
				"transaction_type": "Pay Bill",
				"test_mode": 1,
				"webhook_secret": WEBHOOK_SECRET,
				"callback_url": CALLBACK_URL,
				"success_url": SUCCESS_URL,
			}
		)

	def callback(self, checkout_id: str, result_code: int, **kwargs) -> WebhookEvent:
		previous_request = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", previous_request)
		frappe.local.request = SimpleNamespace(
			args={"token": sign_callback_token(WEBHOOK_SECRET, "GPR-1"), "reference": "GPR-1"}
		)
		return self.settings.handle_webhook(build_stk_callback(checkout_id, result_code, **kwargs), {})


class TestMpesaPaymentFlow(MpesaSettingsTestCase):
	def make_request(self, **values) -> FakePaymentRequest:
		checkout_id = StubMpesaClient.add_request()
		return FakePaymentRequest(self.settings, fields=REASON_FIELDS, order_ref=checkout_id, **values)

	def test_a_processing_query_then_a_paid_callback_ends_paid(self):
		payment_request = self.make_request()
		StubMpesaClient.processing(payment_request.order_ref)
		payment_request.sync_status()
		self.assertEqual(payment_request.status, "Pending")

		StubMpesaClient.pay(payment_request.order_ref)
		event = self.callback(payment_request.order_ref, 0, receipt_number="SLK4H7ABCD")
		webhook.apply_event_as_administrator(payment_request, event)

		self.assertEqual(payment_request.status, "Paid")
		self.assertEqual(payment_request.gateway_transaction_ref, "SLK4H7ABCD")

	def test_a_failure_callback_applies_without_a_query(self):
		payment_request = self.make_request()
		event = self.callback(
			payment_request.order_ref, 1037, result_desc="DS timeout user cannot be reached"
		)

		webhook.apply_event_as_administrator(payment_request, event)

		self.assertEqual(payment_request.status, "Expired")
		self.assertEqual(payment_request.status_reason_code, "phone_unreachable")
		self.assertEqual(payment_request.status_reason, "DS timeout user cannot be reached")
		self.assertEqual(StubMpesaClient.queried_requests, [])

	def test_the_receipt_is_kept_when_the_poll_settled_the_payment_first(self):
		payment_request = self.make_request()
		StubMpesaClient.pay(payment_request.order_ref)
		payment_request.sync_status()
		self.assertEqual(payment_request.status, "Paid")
		self.assertIsNone(payment_request.gateway_transaction_ref)

		event = self.callback(payment_request.order_ref, 0, receipt_number="SLK4H7ABCD")
		webhook.apply_event_as_administrator(payment_request, event)

		self.assertEqual(payment_request.gateway_transaction_ref, "SLK4H7ABCD")
		self.assertEqual(payment_request.saves, ["Paid", "Paid"])

	def test_a_paid_callback_on_an_expired_request_is_recorded(self):
		payment_request = self.make_request(status="Expired")
		order = FakeReferenceDocument()
		StubMpesaClient.pay(payment_request.order_ref)
		event = self.callback(payment_request.order_ref, 0, receipt_number="SLK4H7ABCD")
		log = FakeIntegrationRequest(event)

		webhook.process_webhook(log.name)

		self.assertEqual(payment_request.status, "Expired")
		self.assertEqual(payment_request.gateway_transaction_ref, "SLK4H7ABCD")
		self.assertEqual(order.calls, ["on_late_payment"])
		self.assertEqual(len(frappe.error_logs), 1)
		self.assertNotIn("254712345678", dump_logs())
		self.assertEqual(log.status, "Failed")

	def test_a_paid_callback_on_an_expired_request_is_ignored_when_the_query_says_not_paid(self):
		payment_request = self.make_request(status="Expired")
		order = FakeReferenceDocument()
		StubMpesaClient.expire(payment_request.order_ref)
		log = FakeIntegrationRequest(self.callback(payment_request.order_ref, 0))

		webhook.process_webhook(log.name)

		self.assertIsNone(payment_request.gateway_transaction_ref)
		self.assertEqual(order.calls, [])
		self.assertEqual(frappe.error_logs, [])
		self.assertEqual(log.status, "Completed")


class TestMpesaConnection(MpesaSettingsTestCase):
	def accept(self, *credentials: tuple[str, str, bool]):
		StubMpesaClient.accepted_credentials = set(credentials)

	def test_accepted_keys_report_the_environment(self):
		self.accept(("zz_consumer_key", "zz_consumer_secret", True))

		result = self.settings.test_connection()

		self.assertEqual(result["environment"], "Sandbox")
		self.assertIn("passkey", result["note"])
		self.assertNotIn("zz_consumer_secret", json.dumps(result))
		self.assertEqual(StubMpesaClient.token_requests, ["Sandbox"])

	def test_a_security_credential_is_refused_without_a_call(self):
		self.settings.update({"consumer_secret": SECURITY_CREDENTIAL})

		with self.assertRaises(MpesaCredentialsError) as raised:
			self.settings.test_connection()

		self.assertIn("looks like a Security Credential", str(raised.exception))
		self.assertEqual(StubMpesaClient.token_requests, [])

	def test_sandbox_keys_with_test_mode_off_are_named(self):
		self.settings.update({"test_mode": 0})
		self.accept(("zz_consumer_key", "zz_consumer_secret", True))

		with self.assertRaises(MpesaCredentialsError) as raised:
			self.settings.test_connection()

		self.assertIn("belong to the Daraja sandbox, but Test Mode is off", str(raised.exception))
		self.assertEqual(StubMpesaClient.token_requests, ["Production", "Sandbox"])
		self.assertEqual(frappe.message_log, [str(raised.exception)])

	def test_production_keys_with_test_mode_on_are_named(self):
		self.accept(("zz_consumer_key", "zz_consumer_secret", False))

		with self.assertRaises(MpesaCredentialsError) as raised:
			self.settings.test_connection()

		self.assertIn("belong to a Production app, but Test Mode is on", str(raised.exception))

	def test_keys_rejected_everywhere_raise_the_credentials_error(self):
		self.accept()

		with self.assertRaises(MpesaCredentialsError) as raised:
			self.settings.test_connection()

		self.assertIn(
			"did not accept the Consumer Key and Consumer Secret for the Daraja sandbox",
			str(raised.exception),
		)
		self.assertEqual(StubMpesaClient.token_requests, ["Sandbox", "Production"])
		self.assertEqual(StubMpesaClient.created_requests, [])
		self.assertEqual(frappe.message_log, [str(raised.exception)])

	def test_the_live_check_makes_at_most_two_oauth_calls_and_logs_no_secret(self):
		get_patch, post_patch, session_patch = patch_live(get=[http_error(400), http_error(401)])
		with (
			patch.object(frappe, "in_test", False),
			get_patch as get_mock,
			post_patch as post_mock,
			session_patch,
			self.assertRaises(MpesaCredentialsError),
		):
			self.settings.test_connection()

		self.assertEqual(get_mock.call_count, 2)
		post_mock.assert_not_called()
		self.assertNotIn("zz_consumer_secret", dump_logs())

	def test_another_error_in_the_other_environment_keeps_the_first_error(self):
		other_error = http_error(404, {"errorCode": "404.001.04", "errorMessage": "Invalid Authentication"})
		get_patch, post_patch, session_patch = patch_live(get=[http_error(401), other_error])
		with (
			patch.object(frappe, "in_test", False),
			get_patch,
			post_patch,
			session_patch,
			self.assertRaises(MpesaCredentialsError) as raised,
		):
			self.settings.test_connection()

		self.assertIn("for the Daraja sandbox", str(raised.exception))
		self.assertEqual(frappe.message_log, [str(raised.exception)])

	def test_a_successful_check_caches_the_new_token(self):
		client = self.settings.get_client()
		live_client = LiveMpesaClient(client.consumer_key, client.consumer_secret, True)
		frappe.cache.set_value(live_client.token_cache_key, "tok_old")
		get_patch, post_patch, session_patch = patch_live(get=TOKEN)

		with patch.object(frappe, "in_test", False), get_patch, post_patch, session_patch:
			self.settings.test_connection()

		self.assertEqual(frappe.cache.get_value(live_client.token_cache_key), "tok_123")


class TestMpesaSettingsValidation(MpesaSettingsTestCase):
	def assert_refused(self, message: str, **values):
		self.settings.update(values)
		with self.assertRaises(frappe.ValidationError) as raised:
			self.settings.validate_mpesa_settings()
		self.assertIn(message, str(raised.exception))

	def test_valid_settings_pass(self):
		self.settings.validate_mpesa_settings()

		self.assertEqual(frappe.message_log, [])

	def test_shortcode_and_till_must_be_digits(self):
		self.assert_refused("Business Shortcode must contain only digits", business_shortcode="17 43a")
		self.assert_refused(
			"Till Number must contain only digits", business_shortcode="174379", till_number="12-34"
		)

	def test_buy_goods_needs_a_till(self):
		self.assert_refused("Enter the Till Number to use Buy Goods", transaction_type="Buy Goods")

	def test_the_sandbox_shortcode_needs_test_mode(self):
		self.assert_refused("174379 is the Daraja sandbox shortcode", test_mode=0)

	def test_a_new_secret_is_checked_but_a_masked_one_is_not(self):
		self.assert_refused("looks like a Security Credential", consumer_secret=SECURITY_CREDENTIAL)
		self.assert_refused("are the same", consumer_secret="zz_consumer_key")

		self.settings.update({"consumer_secret": "*" * 20})
		self.settings.validate_mpesa_settings()

	def test_a_short_passkey_only_warns_and_a_masked_one_is_not_checked(self):
		self.settings.update({"online_passkey": "zz_mpesa_passkey"})
		self.settings.validate_mpesa_settings()
		self.assertEqual(len(frappe.message_log), 1)
		self.assertIn("usually has 64 characters", frappe.message_log[0])

		frappe.message_log.clear()
		self.settings.update({"online_passkey": "*" * 64})
		self.settings.validate_mpesa_settings()
		self.assertEqual(frappe.message_log, [])

	def test_an_unknown_transaction_type_is_refused(self):
		self.assert_refused("Select Pay Bill or Buy Goods.", transaction_type="Send Money")


class TestLiveMpesaClientErrors(unittest.TestCase):
	def push(self, client: LiveMpesaClient, post):
		get_patch, post_patch, session_patch = patch_live(get=TOKEN, post=post)
		with get_patch, post_patch, session_patch:
			return client.stk_push({"Amount": 100, "PhoneNumber": 254712345678})

	def query(self, client: LiveMpesaClient, response: FakeHttpResponse):
		get_patch, post_patch, session_patch = patch_live(get=TOKEN, session_post=response)
		with get_patch, post_patch, session_patch:
			return client.query_stk_push({"CheckoutRequestID": "ws_CO_1"})

	def test_refused_keys_raise_a_credentials_error_that_names_the_environment(self):
		for status_code in (400, 401, 403):
			with self.subTest(status_code=status_code):
				frappe.cache.values.clear()
				client = LiveMpesaClient("key", "secret", test_mode=False)
				get_patch, post_patch, session_patch = patch_live(get=http_error(status_code))
				with get_patch, post_patch, session_patch, self.assertRaises(MpesaCredentialsError) as raised:
					client.get_access_token()
				self.assertIn("for Production", str(raised.exception))
				self.assertEqual(raised.exception.error_code, "credentials")

	def test_a_daraja_outage_during_oauth_stays_retryable(self):
		client = LiveMpesaClient("key", "secret", test_mode=False)
		get_patch, post_patch, session_patch = patch_live(get=http_error(503, {"errorMessage": "Down"}))

		with get_patch, post_patch, session_patch, self.assertRaises(GatewayUnavailableError):
			client.get_access_token()

	def test_keys_are_sent_stripped_and_never_logged(self):
		client = LiveMpesaClient(" key\n", " secret\n", test_mode=True)
		get_patch, post_patch, session_patch = patch_live(get=http_error(400, {"errorCode": "400.008.01"}))

		with (
			get_patch as get_mock,
			post_patch,
			session_patch,
			self.assertRaises(MpesaCredentialsError) as raised,
		):
			client.get_access_token()

		self.assertEqual(get_mock.call_args.kwargs["auth"], ("key", "secret"))
		self.assertNotIn("secret", str(raised.exception))
		self.assertNotIn("secret", dump_logs())
		self.assertEqual(len(frappe.deferred_docs), 1)
		log_data = json.loads(frappe.deferred_docs[0]["data"])
		self.assertEqual(log_data["operation"], "oauth")
		self.assertEqual(log_data["http_status"], 400)
		self.assertEqual(log_data["error_code"], "400.008.01")
		self.assertEqual(log_data["environment"], "Sandbox")

	def test_a_push_never_commits_the_transaction(self):
		self.push(LiveMpesaClient("key", "secret"), ACCEPTED_PUSH)

		self.assertEqual(frappe.db.commits, 0)
		self.assertEqual(frappe.integrations.utils.request_logs, [])
		self.assertEqual([log["status"] for log in frappe.inserted_docs], ["Completed"])

	def test_a_failed_result_log_carries_the_daraja_text(self):
		result = self.query(
			LiveMpesaClient("key", "secret"),
			FakeHttpResponse(200, {"ResultCode": "1037", "ResultDesc": "DS timeout user cannot be reached"}),
		)

		self.assertEqual(result.result_code, "1037")
		output = json.loads(frappe.inserted_docs[-1]["output"])
		self.assertEqual(output["result_desc"], "DS timeout user cannot be reached")

	def test_a_pending_query_writes_no_log(self):
		for body in ({"ResultCode": "4999", "ResultDesc": "Still processing"}, {"ResponseCode": "0"}):
			with self.subTest(body=body):
				result = self.query(LiveMpesaClient("key", "secret"), FakeHttpResponse(200, body))
				self.assertIn(result.result_code, ("4999", None))

		self.assertEqual(frappe.inserted_docs, [])
		self.assertEqual(frappe.deferred_docs, [])

	def test_a_processing_query_error_still_reads_as_pending(self):
		result = self.query(
			LiveMpesaClient("key", "secret"),
			FakeHttpResponse(500, {"errorCode": "500.001.1001", "errorMessage": "Unable to lock subscriber"}),
		)

		self.assertIsNone(result.result_code)

	def test_a_push_refused_for_the_store_setup_raises_the_setup_error(self):
		for message in ("Merchant does not exist", "Wrong credentials"):
			with self.subTest(message=message):
				frappe.error_logs.clear()
				error = http_error(500, {"errorCode": "500.001.1001", "errorMessage": message})
				with self.assertRaises(MpesaMerchantSetupError) as raised:
					self.push(LiveMpesaClient("key", "secret"), error)
				self.assertIn("not available for this store", str(raised.exception))
				self.assertEqual(frappe.error_logs[-1]["message"], message)
				self.assertTrue(frappe.error_logs[-1]["defer_insert"])

	def test_a_push_to_a_busy_phone_raises_the_busy_error(self):
		message = "Unable to lock subscriber, a transaction is already in process for the current subscriber"
		error = http_error(500, {"errorCode": "500.001.1001", "errorMessage": message})

		with self.assertRaises(MpesaSubscriberBusyError) as raised:
			self.push(LiveMpesaClient("key", "secret"), error)

		self.assertEqual(raised.exception.error_code, "subscriber_busy")

	def test_an_unknown_push_error_stays_retryable(self):
		error = http_error(500, {"errorCode": "500.001.1001", "errorMessage": "System busy"})

		with self.assertRaises(GatewayUnavailableError):
			self.push(LiveMpesaClient("key", "secret"), error)

	def test_the_stub_raises_the_same_push_errors(self):
		StubMpesaClient.reset()
		StubMpesaClient.reject_next_push("Wrong credentials")

		with self.assertRaises(MpesaMerchantSetupError):
			StubMpesaClient().stk_push({})


class TestMpesaTokenCache(unittest.TestCase):
	def test_two_clients_share_one_token(self):
		get_patch, post_patch, session_patch = patch_live(get=TOKEN, post=ACCEPTED_PUSH)

		with get_patch as get_mock, post_patch, session_patch:
			LiveMpesaClient("key", "secret").stk_push({})
			LiveMpesaClient("key", "secret").stk_push({})

		self.assertEqual(get_mock.call_count, 1)
		key = LiveMpesaClient("key", "secret").token_cache_key
		self.assertEqual(frappe.cache.expiry[key], 3599 - 60)

	def test_an_invalid_token_is_replaced_once(self):
		invalid = http_error(404, {"errorCode": "404.001.03", "errorMessage": "Invalid Access Token"})
		get_patch, post_patch, session_patch = patch_live(
			get=[TOKEN, {"access_token": "tok_new", "expires_in": "3599"}], post=[invalid, ACCEPTED_PUSH]
		)

		with get_patch as get_mock, post_patch as post_mock, session_patch:
			response = LiveMpesaClient("key", "secret").stk_push({})

		self.assertEqual(response.checkout_request_id, "ws_CO_1")
		self.assertEqual(get_mock.call_count, 2)
		self.assertEqual(post_mock.call_args.kwargs["headers"]["Authorization"], "Bearer tok_new")

	def test_a_second_invalid_token_raises(self):
		invalid = http_error(404, {"errorCode": "404.001.03", "errorMessage": "Invalid Access Token"})
		get_patch, post_patch, session_patch = patch_live(get=[TOKEN, TOKEN], post=[invalid, invalid])

		with get_patch, post_patch as post_mock, session_patch:
			with self.assertRaises(frappe.ValidationError) as raised:
				LiveMpesaClient("key", "secret").stk_push({})

		self.assertEqual(post_mock.call_count, 2)
		self.assertIn("Invalid Access Token", str(raised.exception))
		self.assertNotIsInstance(raised.exception, MpesaCredentialsError)

	def test_an_invalid_token_on_a_query_is_replaced_once(self):
		responses = iter(
			[
				FakeHttpResponse(404, {"errorCode": "404.001.03", "errorMessage": "Invalid Access Token"}),
				FakeHttpResponse(200, {"ResultCode": "0", "ResultDesc": "Paid"}),
			]
		)
		session = SimpleNamespace(post=lambda *args, **kwargs: next(responses))
		with (
			patch("bwh_payments_core.connectors.mpesa.live.make_get_request", return_value=TOKEN) as get_mock,
			patch("bwh_payments_core.connectors.mpesa.live.get_request_session", return_value=session),
		):
			result = LiveMpesaClient("key", "secret").query_stk_push({"CheckoutRequestID": "ws_CO_1"})

		self.assertEqual(result.result_code, "0")
		self.assertEqual(get_mock.call_count, 2)

	def test_the_cache_key_holds_no_secret_and_changes_with_the_secret(self):
		key = LiveMpesaClient("key", "secret").token_cache_key

		self.assertNotIn("secret", key)
		self.assertNotIn("key:", key.removeprefix("bwh_payments:mpesa_token:"))
		self.assertTrue(key.startswith("bwh_payments:mpesa_token:sandbox:"))
		self.assertNotEqual(key, LiveMpesaClient("key", "secret2").token_cache_key)
		self.assertNotEqual(key, LiveMpesaClient("key", "secret", test_mode=False).token_cache_key)


def test_a_reversal_result_finds_its_request_before_the_refund_id_is_saved(monkeypatch):
	rows = {("Gateway Payment Request", "GPR-1"): "GPR-1"}
	monkeypatch.setattr(
		type(frappe.db),
		"get_value",
		lambda self, doctype, filters, field: (
			rows.get((doctype, filters)) if isinstance(filters, str) else None
		),
		raising=False,
	)

	assert webhook.find_payment_request(WebhookEvent(refund_id="AG_1", status="processed")) is None
	event = WebhookEvent(refund_id="AG_1", status="processed", reference="GPR-1")
	assert webhook.find_payment_request(event) == "GPR-1"
