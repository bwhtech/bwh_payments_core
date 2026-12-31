import json
from typing import ClassVar

import frappe
from frappe import _

from bwh_payments_core.connectors.mpesa.base import (
	BaseMpesaClient,
	MpesaReversalResponse,
	MpesaStkPushResponse,
	MpesaStkQueryResponse,
	throw_known_push_error,
)


class StubMpesaClient(BaseMpesaClient):
	"""In-memory Daraja STK Push for tests. Call reset() in setUp.

	`accepted_credentials` holds (consumer_key, consumer_secret, test_mode) tuples; None accepts any keys.
	"""

	requests: ClassVar[dict[str, MpesaStkQueryResponse]] = {}
	created_requests: ClassVar[list[dict]] = []
	queried_requests: ClassVar[list[dict]] = []
	created_reversals: ClassVar[list[dict]] = []
	token_requests: ClassVar[list[str]] = []
	next_push_error: ClassVar[str | None] = None
	accepted_credentials: ClassVar[set[tuple[str, str, bool]] | None] = None

	@classmethod
	def reset(cls):
		cls.requests = {}
		cls.created_requests = []
		cls.queried_requests = []
		cls.created_reversals = []
		cls.token_requests = []
		cls.next_push_error = None
		cls.accepted_credentials = None

	@classmethod
	def reject_next_push(cls, reason: str):
		cls.next_push_error = reason

	@classmethod
	def processing(cls, checkout_id: str):
		cls.set_result(checkout_id, "4999", "The transaction is still under processing")

	@classmethod
	def add_request(cls, result_code: str | None = None, result_desc: str | None = None) -> str:
		checkout_id = f"ws_CO_{frappe.generate_hash(length=12)}"
		cls.requests[checkout_id] = MpesaStkQueryResponse(
			merchant_request_id=f"mr_{frappe.generate_hash(length=8)}",
			checkout_request_id=checkout_id,
			response_code="0",
			response_description="The service request has been accepted successfully",
			result_code=result_code,
			result_desc=result_desc,
		)
		return checkout_id

	@classmethod
	def set_result(cls, checkout_id: str, result_code: str | None, result_desc: str = ""):
		cls.requests[checkout_id].result_code = result_code
		cls.requests[checkout_id].result_desc = result_desc

	@classmethod
	def pay(cls, checkout_id: str):
		cls.set_result(checkout_id, "0", "The service request is processed successfully.")

	@classmethod
	def cancel(cls, checkout_id: str):
		cls.set_result(checkout_id, "1032", "Request cancelled by user")

	@classmethod
	def expire(cls, checkout_id: str):
		cls.set_result(checkout_id, "1037", "DS timeout user cannot be reached")

	@classmethod
	def fail(cls, checkout_id: str, result_code: str = "1", result_desc: str = "The balance is insufficient"):
		cls.set_result(checkout_id, result_code, result_desc)

	def get_access_token(self, refresh: bool = False) -> str:
		self.token_requests.append(self.environment)
		credentials = (self.consumer_key, self.consumer_secret, self.test_mode)
		if self.accepted_credentials is not None and credentials not in self.accepted_credentials:
			self.throw_credentials_error()
		return f"stub_token_{frappe.generate_hash(length=8)}"

	def stk_push(self, payload: dict) -> MpesaStkPushResponse:
		self.get_access_token()
		self.created_requests.append(payload)
		if self.next_push_error:
			reason = self.next_push_error
			StubMpesaClient.next_push_error = None
			throw_known_push_error(reason)
			frappe.throw(_("M-Pesa rejected the request: {0}").format(reason))

		checkout_id = self.add_request()
		record = self.requests[checkout_id]
		return MpesaStkPushResponse(
			merchant_request_id=record.merchant_request_id,
			checkout_request_id=checkout_id,
			response_code="0",
			response_description="Success. Request accepted for processing",
			customer_message="Success. Request accepted for processing",
		)

	def query_stk_push(self, payload: dict) -> MpesaStkQueryResponse:
		self.queried_requests.append(payload)
		checkout_id = payload.get("CheckoutRequestID")
		if checkout_id not in self.requests:
			frappe.throw(_("M-Pesa rejected the request: {0}").format("checkout request not found"))
		return self.requests[checkout_id].model_copy(deep=True)

	def reverse_transaction(self, payload: dict) -> MpesaReversalResponse:
		self.get_access_token()
		self.created_reversals.append(payload)
		return MpesaReversalResponse(conversation_id=f"AG_{frappe.generate_hash(length=16)}")


def build_stk_callback(
	checkout_request_id: str,
	result_code: int = 0,
	amount: int | float = 500,
	receipt_number: str = "LGR7OWQX0R",
	phone_number: int = 254712345678,
	result_desc: str = "The service request is processed successfully.",
) -> bytes:
	callback: dict = {
		"MerchantRequestID": "19465-780693-1",
		"CheckoutRequestID": checkout_request_id,
		"ResultCode": result_code,
		"ResultDesc": result_desc,
	}
	if str(result_code) == "0":
		callback["CallbackMetadata"] = {
			"Item": [
				{"Name": "Amount", "Value": amount},
				{"Name": "MpesaReceiptNumber", "Value": receipt_number},
				{"Name": "Balance"},
				{"Name": "TransactionDate", "Value": 20261214154800},
				{"Name": "PhoneNumber", "Value": phone_number},
			]
		}
	return json.dumps({"Body": {"stkCallback": callback}}).encode()


def build_reversal_result(conversation_id: str, result_code: int = 0) -> bytes:
	return json.dumps(
		{
			"Result": {
				"ResultType": 0,
				"ResultCode": result_code,
				"ResultDesc": "The service request is processed successfully.",
				"OriginatorConversationID": "10571-7910404-1",
				"ConversationID": conversation_id,
				"TransactionID": "SREV000001",
			}
		}
	).encode()
