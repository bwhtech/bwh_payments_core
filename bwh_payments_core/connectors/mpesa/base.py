from abc import ABC, abstractmethod

from bwh_payments_core.connectors import GatewayModel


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


class BaseMpesaClient(ABC):
	"""Safaricom Daraja M-Pesa Express (STK Push) API. A rejected call raises `frappe.ValidationError`."""

	@abstractmethod
	def stk_push(self, payload: dict) -> MpesaStkPushResponse: ...

	@abstractmethod
	def query_stk_push(self, payload: dict) -> MpesaStkQueryResponse: ...
