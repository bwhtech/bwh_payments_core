from types import SimpleNamespace

import frappe

from bwh_payments_core.engine.payment_request import GatewayPaymentRequestMixin
from bwh_payments_core.models import PaymentResult, WebhookEvent

REASON_FIELDS = ("status_reason_code", "status_reason")


class FakePaymentRequest(GatewayPaymentRequestMixin):
	"""A Gateway Payment Request with no database: `saves` lists the status at each save."""

	doctype = "Gateway Payment Request"

	def __init__(self, settings, fields: tuple[str, ...] = (), **values):
		self.settings = settings
		self.name = "GPR-1"
		self.gateway = "M-Pesa"
		self.status = "Pending"
		self.order_ref = "ws_CO_1"
		self.refund_amount = 0
		self.gateway_transaction_ref = None
		self.last_webhook_event_id = None
		self.ref_doctype = "Quotation"
		self.ref_docname = "QTN-1"
		self.flags = frappe._dict()
		self.meta = SimpleNamespace(has_field=lambda fieldname: fieldname in fields)
		self.saves = []
		for fieldname in fields:
			setattr(self, fieldname, None)
		for fieldname, value in values.items():
			setattr(self, fieldname, value)
		frappe.documents[(self.doctype, self.name)] = self

	def get_gateway_settings(self):
		return self.settings

	def lock_row(self):
		pass

	def save(self, ignore_permissions=False):
		self.saves.append(self.status)


class FakeReferenceDocument:
	"""The order a payment request settles. It records each method the engine runs on it."""

	def __init__(self, doctype: str = "Quotation", name: str = "QTN-1"):
		self.calls = []
		frappe.documents[(doctype, name)] = self

	def run_method(self, method, *args):
		self.calls.append(method)


class FakeIntegrationRequest:
	def __init__(self, event: WebhookEvent, reference_docname: str = "GPR-1", name: str = "IR-1"):
		self.name = name
		self.data = event.model_dump_json()
		self.integration_request_service = "M-Pesa Webhook"
		self.reference_doctype = FakePaymentRequest.doctype
		self.reference_docname = reference_docname
		self.status = "Queued"
		self.error = None
		frappe.documents[("Integration Request", name)] = self

	def handle_failure(self, response: dict):
		self.status = "Failed"
		self.error = response

	def db_set(self, fieldname, value):
		setattr(self, fieldname, value)


class FakeSettings:
	"""Gateway settings whose status query returns `result`; `queries` counts the calls."""

	def __init__(
		self,
		result: PaymentResult | None = None,
		verify_late_payment: bool = False,
		pending_timeout_seconds: int | None = None,
	):
		self.supports_embedded_checkout = False
		self.idempotent_refunds = False
		self.result = result or PaymentResult(status="Pending")
		self.verify_late_payment = verify_late_payment
		self.pending_timeout_seconds = pending_timeout_seconds
		self.queries = 0

	def list_refunds(self, session_id):
		return None

	def get_payment_result(self, session_id):
		self.queries += 1
		return self.result
