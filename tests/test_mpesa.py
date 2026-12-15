import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from gateways import make_gateway

from bwh_payments_core.connectors import GatewayUnavailableError
from bwh_payments_core.connectors.mpesa.gateway import (
	MPESA_REFERENCE_HEADER,
	MPESA_TOKEN_HEADER,
	MpesaGateway,
	format_account_reference,
	format_mpesa_phone,
	sign_callback_token,
)
from bwh_payments_core.connectors.mpesa.live import LiveMpesaClient
from bwh_payments_core.connectors.mpesa.stub import StubMpesaClient, build_stk_callback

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
		for bad in (None, "", "12345", "+919876543210", "0201234567", "          071234567899"):
			with self.subTest(phone=bad):
				with self.assertRaises(frappe.ValidationError):
					self.settings.create_session(100, "KES", reference="GPR-4", customer={"phone": bad})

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

		StubMpesaClient.fail(checkout_id, result_code="1")
		self.assertEqual(self.settings.get_payment_status(checkout_id), "Not Paid")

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
		self.assertEqual(event.transaction_ref, "LGR7OWQX0R")
		self.assertEqual(event.reference, "GPR-1")
		self.assertTrue(event.event_id)

	def test_signed_header_callback_is_accepted_with_matching_reference(self):
		payload = build_stk_callback("ws_CO_456", result_code=1032, result_desc="Cancelled by user")
		token = sign_callback_token(WEBHOOK_SECRET, "GPR-2")

		event = self.deliver_callback(payload, token=token, reference="GPR-2", via_query=False)

		self.assertEqual(event.session_id, "ws_CO_456")
		self.assertEqual(event.status, "Cancelled")
		self.assertTrue(event.sync_status)
		self.assertEqual(event.reference, "GPR-2")
		self.assertIsNone(event.transaction_ref)

	def test_callback_maps_timeout_and_failure_codes(self):
		token = sign_callback_token(WEBHOOK_SECRET, "GPR-3")
		for code, expected in [(1037, "Expired"), (1025, "Expired"), (1, "Not Paid"), (2001, "Not Paid")]:
			with self.subTest(code=code):
				payload = build_stk_callback("ws_CO_789", result_code=code)
				event = self.deliver_callback(payload, token=token, reference="GPR-3")
				self.assertEqual(event.status, expected)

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


class TestLiveMpesaClient(unittest.TestCase):
	def setUp(self):
		frappe.integrations.utils.request_logs.clear()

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
		self.assertNotIn("tok_live", json.dumps(frappe.integrations.utils.request_logs))
		self.assertNotIn("secret", json.dumps(frappe.integrations.utils.request_logs))
