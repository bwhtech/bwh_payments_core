from typing import NoReturn

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log, make_get_request, make_post_request
from frappe.utils import get_request_session

from bwh_payments_core.connectors import GatewayUnavailableError
from bwh_payments_core.connectors.mpesa.base import (
	BaseMpesaClient,
	MpesaStkPushResponse,
	MpesaStkQueryResponse,
)

MPESA_SANDBOX_URL = "https://sandbox.safaricom.co.ke"
MPESA_LIVE_URL = "https://api.safaricom.co.ke"
SETTINGS_DOCTYPE = "Mpesa Gateway Settings"

OAUTH_ENDPOINT = "/oauth/v1/generate?grant_type=client_credentials"
STK_PUSH_ENDPOINT = "/mpesa/stkpush/v1/processrequest"
STK_QUERY_ENDPOINT = "/mpesa/stkpushquery/v1/query"

# Daraja answers HTTP 500 with this code while the shopper has not yet responded to the STK prompt.
STK_PROCESSING_ERROR_CODE = "500.001.1001"
MPESA_REQUEST_TIMEOUT = 15


class LiveMpesaClient(BaseMpesaClient):
	def __init__(self, consumer_key: str, consumer_secret: str, test_mode: bool = True):
		self.auth = (consumer_key, consumer_secret)
		self.base_url = MPESA_SANDBOX_URL if test_mode else MPESA_LIVE_URL
		self._access_token: str | None = None

	def stk_push(self, payload: dict) -> MpesaStkPushResponse:
		response = self.post(STK_PUSH_ENDPOINT, payload)
		if str(response.get("ResponseCode", "")) != "0" or not response.get("CheckoutRequestID"):
			message = (
				response.get("ResponseDescription") or response.get("errorMessage") or _("unknown error")
			)
			log_request(f"{self.base_url}{STK_PUSH_ENDPOINT}", error=message)
			frappe.throw(_("M-Pesa rejected the request: {0}").format(message))

		return MpesaStkPushResponse(
			merchant_request_id=response.get("MerchantRequestID"),
			checkout_request_id=response["CheckoutRequestID"],
			response_code=response.get("ResponseCode"),
			response_description=response.get("ResponseDescription"),
			customer_message=response.get("CustomerMessage"),
		)

	def query_stk_push(self, payload: dict) -> MpesaStkQueryResponse:
		url = f"{self.base_url}{STK_QUERY_ENDPOINT}"
		try:
			response = self.post(STK_QUERY_ENDPOINT, payload, suppress_processing=True)
		except PendingTransactionError as pending:
			return MpesaStkQueryResponse(
				checkout_request_id=payload.get("CheckoutRequestID"),
				result_code=None,
				result_desc=pending.description,
			)

		if response is None:
			log_request(url, error="M-Pesa returned an empty query response")
			frappe.throw(_("M-Pesa returned an unreadable response"))

		return MpesaStkQueryResponse(
			merchant_request_id=response.get("MerchantRequestID"),
			checkout_request_id=response.get("CheckoutRequestID"),
			response_code=response.get("ResponseCode"),
			response_description=response.get("ResponseDescription"),
			result_code=response.get("ResultCode"),
			result_desc=response.get("ResultDesc"),
		)

	def get_access_token(self) -> str:
		if self._access_token:
			return self._access_token

		url = f"{self.base_url}{OAUTH_ENDPOINT}"
		try:
			response = make_get_request(url, auth=self.auth, timeout=MPESA_REQUEST_TIMEOUT)
		except Exception as exception:
			throw_request_error(url, exception)

		if not isinstance(response, dict) or not response.get("access_token"):
			log_request(url, error="M-Pesa OAuth response carried no access_token")
			frappe.throw(_("M-Pesa authentication failed"))

		self._access_token = response["access_token"]
		return self._access_token

	def post(self, endpoint: str, payload: dict, *, suppress_processing: bool = False) -> dict:
		url = f"{self.base_url}{endpoint}"
		headers = {
			"Authorization": f"Bearer {self.get_access_token()}",
			"Content-Type": "application/json",
		}
		if suppress_processing:
			# Inspect HTTP 500 500.001.1001 before raise_for_status so normal pending polls do not spam Error Log.
			return self.post_query(url, payload, headers)

		try:
			response = make_post_request(url, json=payload, headers=headers, timeout=MPESA_REQUEST_TIMEOUT)
		except Exception as exception:
			throw_request_error(url, exception)

		return read_response(url, response)

	def post_query(self, url: str, payload: dict, headers: dict) -> dict:
		try:
			http_response = get_request_session().post(
				url, json=payload, headers=headers, timeout=MPESA_REQUEST_TIMEOUT
			)
		except Exception as exception:
			throw_request_error(url, exception)

		body = parse_http_json(http_response)
		if isinstance(body, dict) and body.get("errorCode") == STK_PROCESSING_ERROR_CODE:
			raise PendingTransactionError(body.get("errorMessage"))

		try:
			http_response.raise_for_status()
		except Exception as exception:
			throw_request_error(url, exception)

		return read_response(url, body, suppress_processing=True)


class PendingTransactionError(Exception):
	def __init__(self, description: str | None = None):
		super().__init__(description or "")
		self.description = description


def throw_request_error(url: str, exception: Exception) -> NoReturn:
	body = read_error_body(exception) or {}
	description = body.get("errorMessage") or body.get("errorCode")
	log_request(url, error=description or exception)

	response = getattr(exception, "response", None)
	status_code = getattr(response, "status_code", None)
	if response is None or status_code == 429 or (status_code is not None and status_code >= 500):
		frappe.throw(
			_("M-Pesa is temporarily unavailable: {0}").format(description or _("please try again")),
			exc=GatewayUnavailableError,
		)

	frappe.throw(_("M-Pesa rejected the request: {0}").format(description or _("unknown error")))


def read_response(url: str, response, *, suppress_processing: bool = False) -> dict:
	if not isinstance(response, dict):
		log_request(url, error="M-Pesa returned a non-JSON body")
		frappe.throw(_("M-Pesa returned an unreadable response"))

	if error_code := response.get("errorCode"):
		error_message = response.get("errorMessage") or error_code
		if suppress_processing and error_code == STK_PROCESSING_ERROR_CODE:
			raise PendingTransactionError(error_message)
		log_request(url, error=error_message)
		frappe.throw(_("M-Pesa rejected the request: {0}").format(error_message))

	log_request(url, output=summarise_mpesa_response(response))
	return response


def log_request(url: str, output=None, error=None):
	# Payloads carry passkey-derived passwords and shopper phone numbers, so only the endpoint is logged.
	create_request_log(
		{"endpoint": url},
		service_name="M-Pesa",
		is_remote_request=True,
		reference_doctype=SETTINGS_DOCTYPE,
		reference_docname=SETTINGS_DOCTYPE,
		output=output,
		error=error,
		status="Failed" if error else "Completed",
	)


def summarise_mpesa_response(response: dict) -> dict:
	return {
		"checkout_request_id": response.get("CheckoutRequestID"),
		"response_code": response.get("ResponseCode"),
		"result_code": response.get("ResultCode"),
	}


def read_error_body(exception: Exception) -> dict | None:
	response = getattr(exception, "response", None)
	return parse_http_json(response) if response is not None else None


def parse_http_json(response) -> dict | None:
	try:
		body = response.json()
	except ValueError:
		return None
	return body if isinstance(body, dict) else None
