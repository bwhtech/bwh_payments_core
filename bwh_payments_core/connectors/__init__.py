import frappe
from pydantic import BaseModel, ConfigDict


class GatewayUnavailableError(frappe.ValidationError):
	"""The gateway could not answer (a 5xx, a rate limit or a dropped connection), so a retry may work."""


class GatewayRefusedError(frappe.ValidationError):
	"""The gateway answered no, so it did nothing. Only this error fails a refund the gateway may have made."""


class GatewayRefundFailedError(GatewayRefusedError):
	"""The gateway has the refund and says it failed, so it is final even for a refund sent again."""


class GatewayModel(BaseModel):
	"""Gateways sometimes send ids or amounts as bare numbers; read them as strings."""

	model_config = ConfigDict(coerce_numbers_to_str=True)


class PaidNotConfirmedError(GatewayUnavailableError):
	"""A paid event the gateway's own query does not confirm yet; the job runs again later."""
