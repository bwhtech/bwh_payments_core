# Copyright (c) 2026, Build With Hussain and contributors
# For license information, please see license.txt

import base64
import datetime
import hashlib
import hmac
import re
from decimal import ROUND_CEILING, Decimal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import frappe
from frappe import _
from frappe.utils.data import flt

from bwh_payments_core.connectors.mpesa.base import BaseMpesaClient
from bwh_payments_core.connectors.mpesa.live import LiveMpesaClient
from bwh_payments_core.connectors.mpesa.stub import StubMpesaClient
from bwh_payments_core.contract import PaymentGatewayBase
from bwh_payments_core.currency import validate_transaction_currency
from bwh_payments_core.models import CheckoutSession, RefundResult, WebhookEvent
from bwh_payments_core.utils import add_reference_id

MPESA_SUPPORTED_CURRENCIES = ("KES",)
EAT_TIMEZONE = datetime.timezone(datetime.timedelta(hours=3))

KENYAN_MOBILE = re.compile(r"254[17]\d{8}")
PHONE_INPUT_LIMIT = 20
ACCOUNT_REFERENCE_LIMIT = 12
TRANSACTION_DESC_LIMIT = 13

# Daraja STK Push / Query result codes. Anything non-zero outside these is a failed payment.
MPESA_RESULT_STATUS_MAP = {
	"0": "Paid",
	"1032": "Cancelled",
	"1037": "Expired",
	"1025": "Expired",
	"1019": "Expired",
}

TRANSACTION_TYPE_MAP = {
	"pay bill": "CustomerPayBillOnline",
	"customerpaybillonline": "CustomerPayBillOnline",
	"buy goods": "CustomerBuyGoodsOnline",
	"customerbuygoodsonline": "CustomerBuyGoodsOnline",
}

MPESA_TOKEN_HEADER = "X-Mpesa-Webhook-Token"
MPESA_REFERENCE_HEADER = "X-Mpesa-Webhook-Reference"


class MpesaGateway(PaymentGatewayBase):
	label = "M-Pesa"
	credential_fields = (
		"consumer_key",
		"consumer_secret",
		"online_passkey",
		"business_shortcode",
		"till_number",
		"transaction_type",
		"test_mode",
		"webhook_secret",
		"callback_url",
		"success_url",
	)
	logo_file = "mpesa.svg"
	description = "Mobile money STK Push. Kenya."
	docs_url = "https://developer.safaricom.co.ke/"

	def get_gateway_name(self) -> str:
		return "M-Pesa"

	def get_client(self) -> BaseMpesaClient:
		if frappe.in_test:
			return StubMpesaClient()

		return LiveMpesaClient(
			self.consumer_key,
			self.get_password("consumer_secret"),
			bool(self.test_mode),
		)

	def create_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		return_url: str | None = None,
	) -> CheckoutSession:
		validate_transaction_currency(currency)
		validate_mpesa_currency(currency)

		phone = format_mpesa_phone((customer or {}).get("phone"))
		whole_amount = format_mpesa_amount(amount)
		shortcode = self.get_business_shortcode()
		transaction_type = get_daraja_transaction_type(self.transaction_type)
		party_b = (
			str(self.till_number).strip()
			if transaction_type == "CustomerBuyGoodsOnline" and self.till_number
			else shortcode
		)
		timestamp = get_daraja_timestamp()
		password = build_daraja_password(shortcode, self.get_password("online_passkey"), timestamp)
		callback_url = self.build_callback_url(reference)
		redirect_url = return_url or self.build_success_url(reference)

		payload = {
			"BusinessShortCode": shortcode,
			"Password": password,
			"Timestamp": timestamp,
			"TransactionType": transaction_type,
			"Amount": whole_amount,
			"PartyA": int(phone),
			"PartyB": party_b,
			"PhoneNumber": int(phone),
			"CallBackURL": callback_url,
			"AccountReference": format_account_reference(reference),
			"TransactionDesc": format_transaction_desc(_("Order Payment")),
		}

		response = self.get_client().stk_push(payload)
		return CheckoutSession(
			session_id=response.checkout_request_id,
			redirect_url=redirect_url,
			success_url=redirect_url,
		)

	def get_payment_status(self, session_id: str) -> str:
		shortcode = self.get_business_shortcode()
		timestamp = get_daraja_timestamp()
		password = build_daraja_password(shortcode, self.get_password("online_passkey"), timestamp)
		result = self.get_client().query_stk_push(
			{
				"BusinessShortCode": shortcode,
				"Password": password,
				"Timestamp": timestamp,
				"CheckoutRequestID": session_id,
			}
		)
		return map_result_code(result.result_code)

	def handle_webhook(self, payload: bytes, headers: dict) -> WebhookEvent | None:
		webhook_secret = self.get_password("webhook_secret")
		if not webhook_secret:
			frappe.throw(_("Webhook secret is not configured in M-Pesa Gateway Settings"))

		reference = validate_callback_token(webhook_secret, headers)

		try:
			body = frappe.parse_json(payload.decode())
		except ValueError:
			frappe.throw(_("M-Pesa callback carried an unreadable body"))

		if not isinstance(body, dict):
			return None
		envelope = body.get("Body")
		stk_callback = envelope.get("stkCallback") if isinstance(envelope, dict) else None
		if not isinstance(stk_callback, dict):
			return None

		checkout_request_id = stk_callback.get("CheckoutRequestID")
		if not isinstance(checkout_request_id, str) or not checkout_request_id.strip():
			frappe.throw(_("M-Pesa callback carried no CheckoutRequestID"))

		result_code = stk_callback.get("ResultCode")
		if isinstance(result_code, bool) or not isinstance(result_code, (int, str)):
			frappe.throw(_("M-Pesa callback carried no ResultCode"))

		status = map_result_code(result_code)
		receipt = get_callback_item(stk_callback, "MpesaReceiptNumber") if status == "Paid" else None
		# Daraja callbacks are unsigned, so sync_status verifies settlement directly with Safaricom.
		return WebhookEvent(
			session_id=checkout_request_id.strip(),
			status=status,
			sync_status=True,
			event_id=get_webhook_event_id(checkout_request_id.strip(), result_code),
			transaction_ref=str(receipt) if receipt else None,
			reference=reference,
		)

	def refund_payment(self, session_id: str, amount: float, currency: str | None = None) -> RefundResult:
		frappe.throw(
			_(
				"M-Pesa does not support automatic refunds from here. Reverse the transaction from the"
				" M-Pesa portal and record the refund manually."
			)
		)

	def supported_currencies(self) -> tuple[str, ...]:
		return MPESA_SUPPORTED_CURRENCIES

	def get_business_shortcode(self) -> str:
		shortcode = str(self.business_shortcode or "").strip()
		if not shortcode:
			frappe.throw(_("Please set the Business Shortcode in M-Pesa Gateway Settings"))
		return shortcode

	def build_callback_url(self, reference: str | None) -> str:
		if not self.callback_url:
			frappe.throw(_("Please set the Callback URL in M-Pesa Gateway Settings"))

		webhook_secret = self.get_password("webhook_secret", raise_exception=False)
		if not webhook_secret:
			return self.callback_url
		# Never emit the raw master webhook_secret in a URL; every callback URL signs a specific reference.
		if not reference:
			frappe.throw(_("M-Pesa requires a payment reference to sign the callback URL"))

		params = [
			("reference", reference),
			("token", sign_callback_token(webhook_secret, reference)),
		]
		return append_query_params(self.callback_url, params)

	def build_success_url(self, reference: str | None) -> str:
		if not self.success_url:
			frappe.throw(_("Please set the Success URL in M-Pesa Gateway Settings"))
		return add_reference_id(self.success_url, reference)


def validate_mpesa_currency(currency: str):
	if (currency or "").strip().upper() not in MPESA_SUPPORTED_CURRENCIES:
		frappe.throw(
			_("M-Pesa cannot take payment in {0}. It supports {1}.").format(
				frappe.bold(currency), ", ".join(MPESA_SUPPORTED_CURRENCIES)
			)
		)


def format_mpesa_phone(phone: str | None) -> str:
	raw = str(phone or "").strip()
	if len(raw) > PHONE_INPUT_LIMIT:
		frappe.throw(_("Enter a valid Kenyan mobile number (e.g. 0712 345 678) to pay with M-Pesa."))

	digits = re.sub(r"\D", "", raw)
	if digits.startswith("2540") and len(digits) == 13:
		digits = "254" + digits[4:]
	elif digits.startswith("0") and len(digits) == 10:
		digits = "254" + digits[1:]
	elif len(digits) == 9 and digits[0] in ("1", "7"):
		digits = "254" + digits

	if not KENYAN_MOBILE.fullmatch(digits):
		frappe.throw(_("Enter a valid Kenyan mobile number (e.g. 0712 345 678) to pay with M-Pesa."))
	return digits


def format_mpesa_amount(amount: float) -> int:
	value = Decimal(str(flt(amount, 2)))
	if value < 1:
		frappe.throw(_("M-Pesa requires an amount of at least 1 KES."))
	return int(value.quantize(Decimal("1"), rounding=ROUND_CEILING))


def get_daraja_transaction_type(transaction_type: str | None) -> str:
	key = (transaction_type or "").strip().casefold()
	return TRANSACTION_TYPE_MAP.get(key, "CustomerPayBillOnline")


def get_daraja_timestamp() -> str:
	return datetime.datetime.now(EAT_TIMEZONE).strftime("%Y%m%d%H%M%S")


def build_daraja_password(shortcode: str, passkey: str, timestamp: str) -> str:
	if not passkey:
		frappe.throw(_("Please set the Online Passkey in M-Pesa Gateway Settings"))
	raw = f"{shortcode}{passkey.strip()}{timestamp}"
	return base64.b64encode(raw.encode("utf-8")).decode("utf-8")


def format_account_reference(reference: str | None) -> str:
	cleaned = re.sub(r"[^A-Za-z0-9]", "", str(reference or ""))
	return (cleaned or "Order")[:ACCOUNT_REFERENCE_LIMIT]


def format_transaction_desc(description: str) -> str:
	return (description or "Order Payment")[:TRANSACTION_DESC_LIMIT]


def map_result_code(result_code: int | str | None) -> str:
	if result_code is None or str(result_code).strip() == "":
		return "Pending"
	return MPESA_RESULT_STATUS_MAP.get(str(result_code).strip(), "Not Paid")


def sign_callback_token(secret: str, reference: str) -> str:
	return hmac.new(secret.encode("utf-8"), reference.encode("utf-8"), hashlib.sha256).hexdigest()


def validate_callback_token(webhook_secret: str, headers: dict) -> str:
	token, reference = get_callback_credentials(headers)
	if not token:
		frappe.throw(_("Missing M-Pesa callback token"))
	if not reference:
		frappe.throw(_("Missing M-Pesa callback reference"))

	expected = sign_callback_token(webhook_secret, reference)
	if not hmac.compare_digest(expected.encode("utf-8"), token.encode("utf-8")):
		frappe.throw(_("M-Pesa callback token does not match"))
	return reference


def get_callback_credentials(headers: dict) -> tuple[str | None, str | None]:
	"""Read token and reference from the same transport (query args or headers) to prevent mixing."""
	request = getattr(frappe.local, "request", None)
	args = getattr(request, "args", None) if request is not None else None
	if args and (args.get("token") or args.get("reference")):
		return args.get("token"), args.get("reference")
	return headers.get(MPESA_TOKEN_HEADER), headers.get(MPESA_REFERENCE_HEADER)


def get_callback_item(stk_callback: dict, name: str):
	metadata = stk_callback.get("CallbackMetadata")
	items = metadata.get("Item") if isinstance(metadata, dict) else None
	if not isinstance(items, list):
		return None
	for item in items:
		if isinstance(item, dict) and item.get("Name") == name:
			return item.get("Value")
	return None


def get_webhook_event_id(checkout_request_id: str, result_code: int | str) -> str:
	fingerprint = f"{checkout_request_id}|{str(result_code).strip()}"
	return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def append_query_params(url: str, extra: list[tuple[str, str]]) -> str:
	parts = urlsplit(url)
	query = [*parse_qsl(parts.query), *extra]
	return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
