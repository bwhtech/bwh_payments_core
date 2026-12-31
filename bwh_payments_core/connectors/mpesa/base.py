from abc import ABC, abstractmethod

import frappe
from frappe import _
from frappe.utils.data import cstr

from bwh_payments_core.connectors import GatewayModel

MERCHANT_SETUP_PUSH_ERRORS = ("merchant does not exist", "wrong credentials")
SUBSCRIBER_BUSY_PUSH_ERRORS = ("unable to lock subscriber",)


class MpesaCredentialsError(frappe.ValidationError):
	"""Safaricom refused the Consumer Key and Consumer Secret."""

	error_code = "credentials"


class MpesaMerchantSetupError(frappe.ValidationError):
	"""Safaricom refused the store's shortcode or passkey, so the shopper cannot pay with M-Pesa now."""

	error_code = "merchant_setup"


class MpesaSubscriberBusyError(frappe.ValidationError):
	"""Another M-Pesa prompt is open on the shopper's phone."""

	error_code = "subscriber_busy"


class MpesaStkPushResponse(GatewayModel):
	merchant_request_id: str | None = None
	checkout_request_id: str
	response_code: str | None = None
	response_description: str | None = None
	customer_message: str | None = None


class MpesaStkQueryResponse(GatewayModel):
	merchant_request_id: str | None = None
	checkout_request_id: str | None = None
	response_code: str | None = None
	response_description: str | None = None
	result_code: str | None = None
	result_desc: str | None = None


class MpesaReversalResponse(GatewayModel):
	conversation_id: str


class BaseMpesaClient(ABC):
	"""Safaricom Daraja M-Pesa Express (STK Push) and Reversal APIs. A rejected call raises `frappe.ValidationError`."""

	def __init__(
		self, consumer_key: str | None = None, consumer_secret: str | None = None, test_mode: bool = True
	):
		self.consumer_key = cstr(consumer_key).strip()
		self.consumer_secret = cstr(consumer_secret).strip()
		self.test_mode = bool(test_mode)

	@property
	def environment(self) -> str:
		return "Sandbox" if self.test_mode else "Production"

	@abstractmethod
	def get_access_token(self, refresh: bool = False) -> str:
		"""With `refresh`, request a new token even when one is cached."""

	@abstractmethod
	def stk_push(self, payload: dict) -> MpesaStkPushResponse: ...

	@abstractmethod
	def query_stk_push(self, payload: dict) -> MpesaStkQueryResponse: ...

	@abstractmethod
	def reverse_transaction(self, payload: dict) -> MpesaReversalResponse:
		"""Queue a reversal. Its outcome arrives later, at the payload's ResultURL."""

	def throw_credentials_error(self):
		environment = _("the Daraja sandbox") if self.test_mode else _("Production")
		frappe.throw(
			_(
				"Safaricom did not accept the Consumer Key and Consumer Secret for {0}. Copy both values"
				" from your app on the Daraja portal (My Apps)."
			).format(environment),
			exc=MpesaCredentialsError,
		)


def throw_known_push_error(message: str | None):
	"""Throw the shopper-facing error for a known STK Push rejection. Return when it is not known."""
	text = cstr(message).casefold()
	if any(known in text for known in MERCHANT_SETUP_PUSH_ERRORS):
		# Deferred: the throw below rolls back the request's transaction.
		frappe.log_error(title=_("M-Pesa refused the store setup"), message=message, defer_insert=True)
		frappe.throw(
			_("M-Pesa is not available for this store right now. Choose another payment method."),
			exc=MpesaMerchantSetupError,
		)
	if any(known in text for known in SUBSCRIBER_BUSY_PUSH_ERRORS):
		frappe.throw(
			_("There is already an M-Pesa prompt on this phone. Wait 1 minute, then try again."),
			exc=MpesaSubscriberBusyError,
		)
