from pydantic import BaseModel, ConfigDict, model_validator


class GatewayResult(BaseModel):
	# Rejecting a numeric refund id after money moved would leave the refund unrecorded.
	model_config = ConfigDict(coerce_numbers_to_str=True)


class CheckoutSession(GatewayResult):
	session_id: str
	redirect_url: str
	success_url: str | None = None
	cancel_url: str | None = None
	failure_url: str | None = None


class EmbeddedCheckout(GatewayResult):
	"""A checkout the shopper completes on the caller's own page, through the gateway's browser script."""

	session_id: str
	script_url: str
	# Handed to the script as they are.
	options: dict


class RefundResult(GatewayResult):
	# All optional: read after money moved, so a thin result must not fail.
	refund_id: str | None = None
	status: str | None = None
	amount: float | None = None


class PaymentResult(GatewayResult):
	"""A payment status with the gateway's reason. Only `status` is always set."""

	status: str
	reason_code: str | None = None
	gateway_code: str | None = None
	gateway_message: str | None = None
	transaction_ref: str | None = None


class WebhookEvent(GatewayResult):
	"""A payment event carries `session_id`; a refund event carries `refund_id` instead.

	With `sync_status`, the request asks the gateway instead of applying `status`. A gateway whose
	payment still needs a capture uses it, so money moves in our own status sync, never in a guest request.
	"""

	session_id: str | None = None
	status: str
	sync_status: bool = False
	event_id: str | None = None
	refund_id: str | None = None
	# Major units. Needed to record a refund raised outside this app.
	refund_amount: float | None = None
	# The settled payment's id, which finds the request for a refund raised outside this app.
	transaction_ref: str | None = None
	# When the gateway echoes a signed request name, webhook handling verifies it matches the matched row.
	reference: str | None = None
	# Why a payment did not complete, as in PaymentResult.
	reason_code: str | None = None
	gateway_code: str | None = None
	gateway_message: str | None = None

	@model_validator(mode="after")
	def require_session_or_refund(self):
		if not (self.session_id or self.refund_id):
			raise ValueError("A webhook event needs a session_id or a refund_id")
		return self
