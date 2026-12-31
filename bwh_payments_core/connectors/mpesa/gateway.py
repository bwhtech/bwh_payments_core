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
from frappe.utils.data import cstr, flt

from bwh_payments_core.connectors.mpesa.base import BaseMpesaClient, MpesaCredentialsError
from bwh_payments_core.connectors.mpesa.live import LiveMpesaClient
from bwh_payments_core.connectors.mpesa.results import (
	MPESA_NO_DEBIT_REASONS,
	MPESA_RESULT_STATUS_MAP,
	MPESA_RESULT_TABLE,
	MpesaResult,
	get_mpesa_result,
)
from bwh_payments_core.connectors.mpesa.stub import StubMpesaClient
from bwh_payments_core.contract import PaymentGatewayBase
from bwh_payments_core.currency import validate_transaction_currency
from bwh_payments_core.models import CheckoutSession, PaymentResult, RefundResult, WebhookEvent
from bwh_payments_core.utils import add_reference_id

MPESA_SUPPORTED_CURRENCIES = ("KES",)
EAT_TIMEZONE = datetime.timezone(datetime.timedelta(hours=3))

KENYAN_MOBILE = re.compile(r"254[17]\d{8}", re.ASCII)
PHONE_INPUT_LIMIT = 20
ACCOUNT_REFERENCE_LIMIT = 12
TRANSACTION_DESC_LIMIT = 13
SANDBOX_SHORTCODE = "174379"
# The value Daraja documents for a reversal.
REVERSAL_RECEIVER_TYPE = "11"
DIGITS = re.compile(r"[0-9]+")
PASSKEY_SHAPE = re.compile(r"[0-9a-fA-F]{64}")
BASE64_TEXT = re.compile(r"[A-Za-z0-9+/]+={1,2}")
SECURITY_CREDENTIAL_MIN_LENGTH = 300

PAY_BILL = "CustomerPayBillOnline"
BUY_GOODS = "CustomerBuyGoodsOnline"
TRANSACTION_TYPE_MAP = {
	"pay bill": PAY_BILL,
	"customerpaybillonline": PAY_BILL,
	"buy goods": BUY_GOODS,
	"customerbuygoodsonline": BUY_GOODS,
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
	# Both are needed for refunds. Without them a refund is made in the M-Pesa portal.
	optional_credential_fields = ("initiator_name", "security_credential")
	refund_needs_request = True
	logo_file = "mpesa.svg"
	description = "Mobile money STK Push. Kenya."
	docs_url = "https://developer.safaricom.co.ke/"
	collects_phone = True
	receipt_label = "M-Pesa receipt"
	verify_late_payment = True
	# The prompt lasts about a minute; Daraja can still say 4999 long after.
	pending_timeout_seconds = 900

	def get_gateway_name(self) -> str:
		return "M-Pesa"

	def get_client(self, test_mode: bool | None = None) -> BaseMpesaClient:
		"""With `test_mode`, use that Safaricom environment instead of the saved one."""
		client_class = StubMpesaClient if frappe.in_test else LiveMpesaClient
		return client_class(
			self.consumer_key,
			self.get_password("consumer_secret"),
			bool(self.test_mode) if test_mode is None else test_mode,
		)

	def test_connection(self) -> dict:
		"""Request one OAuth token. The passkey and shortcode are checked on the first payment."""
		if problem := get_credential_problem(self.consumer_key, self.get_password("consumer_secret")):
			frappe.throw(problem, exc=MpesaCredentialsError)

		client = self.get_client()
		try:
			client.get_access_token(refresh=True)
		except MpesaCredentialsError:
			if self.has_access_in_other_environment():
				frappe.clear_last_message()
				frappe.throw(get_environment_mismatch_message(client.test_mode), exc=MpesaCredentialsError)
			raise

		return {
			"environment": client.environment,
			"note": _("M-Pesa checks the passkey and shortcode on the first payment."),
		}

	def has_access_in_other_environment(self) -> bool:
		try:
			self.get_client(test_mode=not self.test_mode).get_access_token(refresh=True)
		except frappe.ValidationError:
			frappe.clear_last_message()
			return False
		return True

	def validate_mpesa_settings(self):
		"""Refuse settings Daraja would reject. Masked passwords are not checked."""
		self.validate_mpesa_numbers()

		secret = cstr(self.consumer_secret)
		if secret and not self.is_dummy_password(secret):
			if problem := get_credential_problem(self.consumer_key, secret):
				frappe.throw(problem, exc=MpesaCredentialsError)

		passkey = cstr(self.online_passkey).strip()
		if passkey and not self.is_dummy_password(passkey) and not PASSKEY_SHAPE.fullmatch(passkey):
			frappe.msgprint(
				_(
					"The Online Passkey usually has 64 characters (0-9 and a-f). Make sure that you copied"
					" all of it."
				),
				indicator="orange",
			)

	def validate_mpesa_numbers(self):
		shortcode = cstr(self.business_shortcode).strip()
		till_number = cstr(self.till_number).strip()
		if shortcode and not DIGITS.fullmatch(shortcode):
			frappe.throw(_("The Business Shortcode must contain only digits."))
		if till_number and not DIGITS.fullmatch(till_number):
			frappe.throw(_("The Till Number must contain only digits."))
		if get_daraja_transaction_type(self.transaction_type) == BUY_GOODS:
			self.get_till_number()
		if not self.test_mode and shortcode == SANDBOX_SHORTCODE:
			frappe.throw(
				_(
					"174379 is the Daraja sandbox shortcode. Enter your Paybill or Store Number, or turn on"
					" Test Mode."
				)
			)

	def create_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		return_url: str | None = None,
		description: str | None = None,
	) -> CheckoutSession:
		validate_transaction_currency(currency)
		validate_mpesa_currency(currency)

		phone = format_mpesa_phone((customer or {}).get("phone"))
		whole_amount = format_mpesa_amount(amount)
		shortcode = self.get_business_shortcode()
		transaction_type = get_daraja_transaction_type(self.transaction_type)
		party_b = self.get_till_number() if transaction_type == BUY_GOODS else shortcode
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
		return self.get_payment_result(session_id).status

	def get_payment_result(self, session_id: str) -> PaymentResult:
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
		mpesa_result = get_mpesa_result(result.result_code, result.result_desc, is_callback=False)
		return PaymentResult(
			status=mpesa_result.status,
			reason_code=mpesa_result.reason_code,
			gateway_code=mpesa_result.gateway_code,
			gateway_message=mpesa_result.gateway_message,
		)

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
		result = body.get("Result")
		if isinstance(result, dict) and result.get("ConversationID"):
			return read_reversal_result(result, reference)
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

		result = get_mpesa_result(result_code, stk_callback.get("ResultDesc"), is_callback=True)
		event = {
			"session_id": checkout_request_id.strip(),
			"status": result.status,
			"event_id": get_webhook_event_id(checkout_request_id.strip(), result_code),
			"reference": reference,
		}
		if result.status != "Paid":
			# A failure moves no money, so the signed callback applies directly.
			return WebhookEvent(
				**event,
				reason_code=result.reason_code,
				gateway_code=result.gateway_code,
				gateway_message=result.gateway_message,
			)

		receipt = get_callback_item(stk_callback, "MpesaReceiptNumber")
		# Daraja callbacks are unsigned, so sync_status verifies settlement directly with Safaricom.
		return WebhookEvent(**event, sync_status=True, transaction_ref=str(receipt) if receipt else None)

	def refund_payment(
		self, session_id: str, amount: float, currency: str | None = None, *, request=None
	) -> RefundResult:
		"""Queue a reversal of the whole payment. Only the result callback settles it.

		Daraja has no status call for a reversal, so when the result never arrives the refund stays Pending and
		keeps its amount reserved. Check it in the M-PESA Org Portal, then settle it with
		`apply_gateway_status("processed")` (or `"failed"`) on the refund.
		"""
		credentials = self.get_reversal_credentials()
		if not (credentials and request):
			frappe.throw(
				_(
					"M-Pesa does not support automatic refunds from here. Reverse the transaction from the"
					" M-Pesa portal and record the refund manually."
				)
			)
		# Only the paid callback names the receipt; Daraja cannot be asked for it later.
		if not request.gateway_transaction_ref:
			frappe.throw(
				_(
					"M-Pesa never sent the receipt number for this payment, so it cannot be reversed here."
					" Reverse it from the M-PESA Org Portal."
				)
			)
		if flt(amount, 2) != flt(request.amount, 2):
			frappe.throw(
				_("M-Pesa can only refund the whole payment of {0} KES, not {1}").format(
					flt(request.amount, 2), flt(amount, 2)
				)
			)
		# Without it the result callback is refused, and the refund could never settle.
		if not self.get_password("webhook_secret", raise_exception=False):
			frappe.throw(_("Webhook secret is not configured in M-Pesa Gateway Settings"))

		callback_url = self.build_callback_url(request.name)
		reversal = self.get_client().reverse_transaction(
			{
				**credentials,
				"CommandID": "TransactionReversal",
				"TransactionID": request.gateway_transaction_ref,
				"Amount": format_mpesa_amount(amount),
				"ReceiverParty": self.get_business_shortcode(),
				# The misspelt key is Daraja's own.
				"RecieverIdentifierType": REVERSAL_RECEIVER_TYPE,
				"ResultURL": callback_url,
				"QueueTimeOutURL": callback_url,
				"Remarks": "Refund",
				"Occasion": session_id,
			}
		)
		return RefundResult(refund_id=reversal.conversation_id, status="pending", amount=flt(amount))

	def get_reversal_credentials(self) -> dict | None:
		initiator = cstr(getattr(self, "initiator_name", None)).strip()
		security_credential = initiator and self.get_password("security_credential", raise_exception=False)
		if not security_credential:
			return None
		return {"Initiator": initiator, "SecurityCredential": security_credential.strip()}

	def supported_currencies(self) -> tuple[str, ...]:
		return MPESA_SUPPORTED_CURRENCIES

	def get_till_number(self) -> str:
		till_number = cstr(self.till_number).strip()
		if not till_number:
			frappe.throw(
				_(
					"Enter the Till Number to use Buy Goods. If your till and store number are the same,"
					" enter the number in both fields."
				)
			)
		return till_number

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


def normalize_mpesa_phone(phone: str | None) -> str | None:
	"""The 2547XXXXXXXX or 2541XXXXXXXX form of a Kenyan mobile number, or None."""
	raw = cstr(phone).strip()
	if not raw or len(raw) > PHONE_INPUT_LIMIT:
		return None

	digits = re.sub(r"\D", "", raw, flags=re.ASCII)
	if digits.startswith("2540") and len(digits) == 13:
		digits = "254" + digits[4:]
	elif digits.startswith("0") and len(digits) == 10:
		digits = "254" + digits[1:]
	elif len(digits) == 9 and digits[0] in ("1", "7"):
		digits = "254" + digits

	return digits if KENYAN_MOBILE.fullmatch(digits) else None


def format_mpesa_phone(phone: str | None) -> str:
	if not cstr(phone).strip():
		frappe.throw(_("Enter your M-Pesa phone number."))
	if msisdn := normalize_mpesa_phone(phone):
		return msisdn
	frappe.throw(_("Enter a Kenyan mobile number, for example 0712 345 678."))


def format_mpesa_phone_for_display(phone: str | None) -> str:
	"""0708 374 149. A number that is not a Kenyan mobile number comes back unchanged."""
	msisdn = normalize_mpesa_phone(phone)
	if not msisdn:
		return cstr(phone).strip()
	local = f"0{msisdn[3:]}"
	return f"{local[:4]} {local[4:7]} {local[7:]}"


def mask_mpesa_phone(phone: str | None) -> str:
	"""0708 ••• 149. A number that is not a Kenyan mobile number gives an empty string."""
	msisdn = normalize_mpesa_phone(phone)
	if not msisdn:
		return ""
	local = f"0{msisdn[3:]}"
	return f"{local[:4]} ••• {local[7:]}"


def get_credential_problem(consumer_key: str | None, consumer_secret: str | None) -> str | None:
	"""Catch keys pasted from the wrong Daraja field, with no network call."""
	key = cstr(consumer_key).strip()
	secret = cstr(consumer_secret).strip()
	if len(secret) >= SECURITY_CREDENTIAL_MIN_LENGTH and BASE64_TEXT.fullmatch(secret):
		return _(
			"The Consumer Secret looks like a Security Credential. Use the Consumer Secret of your app on"
			" the Daraja portal (My Apps)."
		)
	if key and key == secret:
		return _(
			"The Consumer Key and Consumer Secret are the same. Copy each value again from the Daraja portal."
		)
	return None


def get_environment_mismatch_message(test_mode: bool) -> str:
	if test_mode:
		return _(
			"These keys belong to a Production app, but Test Mode is on. Turn off Test Mode to take real payments."
		)
	return _(
		"These keys belong to the Daraja sandbox, but Test Mode is off. Turn on Test Mode, or use the keys"
		" of your Production app."
	)


def format_mpesa_amount(amount: float) -> int:
	value = Decimal(str(flt(amount, 2)))
	if value < 1:
		frappe.throw(_("M-Pesa requires an amount of at least 1 KES."))
	return int(value.quantize(Decimal("1"), rounding=ROUND_CEILING))


def get_daraja_transaction_type(transaction_type: str | None) -> str:
	# Empty means Pay Bill, the first option of the settings field, as before 0.2.1.
	key = cstr(transaction_type).strip().casefold() or "pay bill"
	if key not in TRANSACTION_TYPE_MAP:
		frappe.throw(_("Select Pay Bill or Buy Goods."))
	return TRANSACTION_TYPE_MAP[key]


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


def read_reversal_result(result: dict, reference: str) -> WebhookEvent:
	result_code = cstr(result.get("ResultCode")).strip()
	if not result_code:
		frappe.throw(_("M-Pesa callback carried no ResultCode"))

	return WebhookEvent(
		refund_id=result["ConversationID"],
		status="processed" if result_code == "0" else "failed",
		event_id=result["ConversationID"],
		reference=reference,
	)


def get_webhook_event_id(checkout_request_id: str, result_code: int | str) -> str:
	fingerprint = f"{checkout_request_id}|{str(result_code).strip()}"
	return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def append_query_params(url: str, extra: list[tuple[str, str]]) -> str:
	parts = urlsplit(url)
	query = [*parse_qsl(parts.query), *extra]
	return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
