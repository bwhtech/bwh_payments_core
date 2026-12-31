import hashlib
from typing import NoReturn

import frappe
from frappe import _
from frappe.integrations.utils import make_get_request, make_post_request
from frappe.utils import get_request_session
from frappe.utils.data import cint

from bwh_payments_core.connectors import GatewayUnavailableError
from bwh_payments_core.connectors.mpesa.base import (
	BaseMpesaClient,
	MpesaReversalResponse,
	MpesaStkPushResponse,
	MpesaStkQueryResponse,
	throw_known_push_error,
)
from bwh_payments_core.connectors.mpesa.results import MPESA_PENDING_RESULT_CODES

MPESA_SANDBOX_URL = "https://sandbox.safaricom.co.ke"
MPESA_LIVE_URL = "https://api.safaricom.co.ke"
SETTINGS_DOCTYPE = "Mpesa Gateway Settings"

OAUTH_ENDPOINT = "/oauth/v1/generate?grant_type=client_credentials"
STK_PUSH_ENDPOINT = "/mpesa/stkpush/v1/processrequest"
STK_QUERY_ENDPOINT = "/mpesa/stkpushquery/v1/query"
REVERSAL_ENDPOINT = "/mpesa/reversal/v1/request"

# Daraja answers HTTP 500 with this code while the shopper has not yet responded to the STK prompt.
STK_PROCESSING_ERROR_CODE = "500.001.1001"
INVALID_TOKEN_ERROR_CODE = "404.001.03"
CREDENTIAL_ERROR_STATUSES = (400, 401, 403)
MPESA_REQUEST_TIMEOUT = 15
TOKEN_EXPIRY_MARGIN = 60


class LiveMpesaClient(BaseMpesaClient):
	def __init__(self, consumer_key: str | None, consumer_secret: str | None, test_mode: bool = True):
		super().__init__(consumer_key, consumer_secret, test_mode)
		self.base_url = MPESA_SANDBOX_URL if self.test_mode else MPESA_LIVE_URL
		self._access_token: str | None = None

	@property
	def token_cache_key(self) -> str:
		fingerprint = hashlib.sha256(f"{self.consumer_key}\n{self.consumer_secret}".encode()).hexdigest()
		return f"bwh_payments:mpesa_token:{self.environment.lower()}:{fingerprint[:16]}"

	def stk_push(self, payload: dict) -> MpesaStkPushResponse:
		response = self.post("stk_push", STK_PUSH_ENDPOINT, payload)
		if str(response.get("ResponseCode", "")) != "0" or not response.get("CheckoutRequestID"):
			message = (
				response.get("ResponseDescription") or response.get("errorMessage") or _("unknown error")
			)
			self.log_request("stk_push", STK_PUSH_ENDPOINT, error=message)
			frappe.throw(_("M-Pesa rejected the request: {0}").format(message))

		return MpesaStkPushResponse(
			merchant_request_id=response.get("MerchantRequestID"),
			checkout_request_id=response["CheckoutRequestID"],
			response_code=response.get("ResponseCode"),
			response_description=response.get("ResponseDescription"),
			customer_message=response.get("CustomerMessage"),
		)

	def query_stk_push(self, payload: dict) -> MpesaStkQueryResponse:
		try:
			response = self.post("stk_query", STK_QUERY_ENDPOINT, payload)
		except PendingTransactionError as pending:
			return MpesaStkQueryResponse(
				checkout_request_id=payload.get("CheckoutRequestID"),
				result_code=None,
				result_desc=pending.description,
			)

		return MpesaStkQueryResponse(
			merchant_request_id=response.get("MerchantRequestID"),
			checkout_request_id=response.get("CheckoutRequestID"),
			response_code=response.get("ResponseCode"),
			response_description=response.get("ResponseDescription"),
			result_code=response.get("ResultCode"),
			result_desc=response.get("ResultDesc"),
		)

	def reverse_transaction(self, payload: dict) -> MpesaReversalResponse:
		response = self.post("reversal", REVERSAL_ENDPOINT, payload)
		if str(response.get("ResponseCode", "0")) != "0" or not response.get("ConversationID"):
			message = response.get("ResponseDescription") or _("unknown error")
			self.log_request("reversal", REVERSAL_ENDPOINT, error=message)
			frappe.throw(_("M-Pesa rejected the request: {0}").format(message))
		return MpesaReversalResponse(conversation_id=response["ConversationID"])

	def get_access_token(self, refresh: bool = False) -> str:
		if not refresh:
			self._access_token = self._access_token or frappe.cache.get_value(self.token_cache_key)
			if self._access_token:
				return self._access_token

		response = self.request_access_token()
		self._access_token = response["access_token"]
		# A new token replaces the old one at Safaricom, so the cache always holds the newest.
		expires_in = cint(response.get("expires_in")) - TOKEN_EXPIRY_MARGIN
		if expires_in > 0:
			frappe.cache.set_value(self.token_cache_key, self._access_token, expires_in_sec=expires_in)
		return self._access_token

	def request_access_token(self) -> dict:
		auth = (self.consumer_key, self.consumer_secret)
		try:
			response = make_get_request(
				f"{self.base_url}{OAUTH_ENDPOINT}", auth=auth, timeout=MPESA_REQUEST_TIMEOUT
			)
		except Exception as exception:
			status_code = get_status_code(exception)
			if status_code not in CREDENTIAL_ERROR_STATUSES:
				self.throw_request_error("oauth", OAUTH_ENDPOINT, exception)
			error_code = (read_error_body(exception) or {}).get("errorCode")
			self.log_request(
				"oauth",
				OAUTH_ENDPOINT,
				error=error_code or status_code,
				http_status=status_code,
				error_code=error_code,
			)
			self.throw_credentials_error()

		if not isinstance(response, dict) or not response.get("access_token"):
			self.log_request("oauth", OAUTH_ENDPOINT, error="M-Pesa OAuth response carried no access_token")
			frappe.throw(
				_("M-Pesa did not send an access token. Try again later."), exc=GatewayUnavailableError
			)
		return response

	def forget_access_token(self):
		self._access_token = None
		frappe.cache.delete_value(self.token_cache_key)

	def post(self, operation: str, endpoint: str, payload: dict) -> dict:
		try:
			return self.send(operation, endpoint, payload, retry_token=True)
		except ExpiredTokenError:
			self.forget_access_token()
			return self.send(operation, endpoint, payload, retry_token=False)

	def send(self, operation: str, endpoint: str, payload: dict, *, retry_token: bool) -> dict:
		url = f"{self.base_url}{endpoint}"
		headers = {
			"Authorization": f"Bearer {self.get_access_token()}",
			"Content-Type": "application/json",
		}
		if operation == "stk_query":
			return self.send_query(url, payload, headers, retry_token=retry_token)

		try:
			response = make_post_request(url, json=payload, headers=headers, timeout=MPESA_REQUEST_TIMEOUT)
		except Exception as exception:
			if (
				retry_token
				and (read_error_body(exception) or {}).get("errorCode") == INVALID_TOKEN_ERROR_CODE
			):
				raise ExpiredTokenError from exception
			self.throw_request_error(operation, endpoint, exception)

		return self.read_response(operation, endpoint, response)

	def send_query(self, url: str, payload: dict, headers: dict, *, retry_token: bool) -> dict:
		try:
			http_response = get_request_session().post(
				url, json=payload, headers=headers, timeout=MPESA_REQUEST_TIMEOUT
			)
		except Exception as exception:
			self.throw_request_error("stk_query", STK_QUERY_ENDPOINT, exception)

		# Read before raise_for_status, so a pending poll (HTTP 500) writes no Error Log.
		body = parse_http_json(http_response)
		error_code = body.get("errorCode") if body else None
		if retry_token and error_code == INVALID_TOKEN_ERROR_CODE:
			raise ExpiredTokenError
		if error_code == STK_PROCESSING_ERROR_CODE:
			raise PendingTransactionError(body.get("errorMessage"))

		try:
			http_response.raise_for_status()
		except Exception as exception:
			self.throw_request_error("stk_query", STK_QUERY_ENDPOINT, exception)

		return self.read_response("stk_query", STK_QUERY_ENDPOINT, body)

	def read_response(self, operation: str, endpoint: str, response) -> dict:
		if not isinstance(response, dict):
			self.log_request(operation, endpoint, error="M-Pesa returned a non-JSON body")
			frappe.throw(_("M-Pesa returned an unreadable response"))

		if error_code := response.get("errorCode"):
			error_message = response.get("errorMessage") or error_code
			if operation == "stk_query" and error_code == STK_PROCESSING_ERROR_CODE:
				raise PendingTransactionError(error_message)
			self.log_request(operation, endpoint, error=error_message, error_code=error_code)
			if operation == "stk_push":
				throw_known_push_error(error_message)
			frappe.throw(_("M-Pesa rejected the request: {0}").format(error_message))

		if not (operation == "stk_query" and is_pending_result(response.get("ResultCode"))):
			self.log_request(operation, endpoint, output=summarise_mpesa_response(response))
		return response

	def throw_request_error(self, operation: str, endpoint: str, exception: Exception) -> NoReturn:
		body = read_error_body(exception) or {}
		error_code = body.get("errorCode")
		description = body.get("errorMessage") or error_code
		status_code = get_status_code(exception)
		self.log_request(
			operation,
			endpoint,
			error=description or exception,
			http_status=status_code,
			error_code=error_code,
		)
		if operation == "stk_push":
			throw_known_push_error(description)

		if status_code is None or status_code == 429 or status_code >= 500:
			frappe.throw(
				_("M-Pesa is temporarily unavailable: {0}").format(description or _("please try again")),
				exc=GatewayUnavailableError,
			)
		frappe.throw(_("M-Pesa rejected the request: {0}").format(description or _("unknown error")))

	def log_request(
		self,
		operation: str,
		endpoint: str,
		*,
		output: dict | None = None,
		error=None,
		http_status: int | None = None,
		error_code: str | None = None,
	):
		# Payloads carry passkey-derived passwords and shopper phone numbers, so they are never logged.
		log = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "M-Pesa",
				"is_remote_request": 1,
				"request_description": operation,
				"reference_doctype": SETTINGS_DOCTYPE,
				"reference_docname": SETTINGS_DOCTYPE,
				"data": frappe.as_json(
					{
						"endpoint": f"{self.base_url}{endpoint}",
						"operation": operation,
						"environment": self.environment,
						"http_status": http_status,
						"error_code": error_code,
					}
				),
				"output": frappe.as_json(output) if output else None,
				"error": str(error) if error else None,
				"status": "Failed" if error else "Completed",
			}
		)
		# A failure is usually followed by a throw, which rolls back the request; the deferred log stays.
		if error:
			log.deferred_insert()
		else:
			log.insert(ignore_permissions=True)


class PendingTransactionError(Exception):
	def __init__(self, description: str | None = None):
		super().__init__(description or "")
		self.description = description


class ExpiredTokenError(Exception):
	"""Daraja refused a cached access token, so the call is repeated once with a new one."""


def is_pending_result(result_code) -> bool:
	return result_code is None or str(result_code).strip() in MPESA_PENDING_RESULT_CODES


def summarise_mpesa_response(response: dict) -> dict:
	return {
		"checkout_request_id": response.get("CheckoutRequestID"),
		"response_code": response.get("ResponseCode"),
		"result_code": response.get("ResultCode"),
		"result_desc": response.get("ResultDesc"),
	}


def get_status_code(exception: Exception) -> int | None:
	return getattr(getattr(exception, "response", None), "status_code", None)


def read_error_body(exception: Exception) -> dict | None:
	response = getattr(exception, "response", None)
	return parse_http_json(response) if response is not None else None


def parse_http_json(response) -> dict | None:
	try:
		body = response.json()
	except ValueError:
		return None
	return body if isinstance(body, dict) else None
