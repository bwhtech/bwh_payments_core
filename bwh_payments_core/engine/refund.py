import frappe
from frappe import _
from frappe.utils.data import flt

from bwh_payments_core.engine import DEFAULT_DOCTYPES, Doctypes
from bwh_payments_core.models import RefundResult
from bwh_payments_core.utils import reload_for_update

REFUND_STATUS_MAP = {
	"succeeded": "Processed",
	"processed": "Processed",
	"pending": "Pending",
	"failed": "Failed",
	"canceled": "Failed",
	"cancelled": "Failed",
}


def normalise_refund_status(status: str | None) -> str:
	# A gateway that answers without a status answers only once the refund went through.
	if not status:
		return "Processed"
	return REFUND_STATUS_MAP.get(status.strip().casefold(), "Pending")


class GatewayRefundMixin:
	doctypes: Doctypes = DEFAULT_DOCTYPES

	def validate(self):
		# A refund the gateway reports without an amount must not be recorded as zero.
		if flt(self.amount) <= 0:
			frappe.throw(_("Refund amount must be greater than zero"))

	def on_update(self):
		if not self.has_value_changed("status"):
			return

		payment_request = frappe.get_doc(self.doctypes.payment_request, self.payment_request)
		if self.status == "Processed":
			payment_request.add_processed_refund(self)

		# An import records history the referenced document already reflects.
		if self.flags.imported:
			return
		frappe.get_doc(payment_request.ref_doctype, payment_request.ref_docname).run_method(
			"on_refund_update", self
		)

	def lock_row(self):
		# The payment request first, as every refund path locks them, so two workers cannot deadlock.
		frappe.db.get_value(self.doctypes.payment_request, self.payment_request, "name", for_update=True)
		reload_for_update(self)

	def apply_gateway_result(self, result: RefundResult):
		self.lock_row()
		# Another worker sent the same key and settled it first.
		if self.status != "Pending":
			return
		self.refund_id = result.refund_id or self.refund_id
		self.status = normalise_refund_status(result.status)
		self.save(ignore_permissions=True)

	def apply_gateway_status(self, status: str | None, event_id: str | None = None) -> bool:
		self.lock_row()

		status = normalise_refund_status(status)
		if event_id and self.last_webhook_event_id == event_id:
			return False
		if self.status != "Pending" or status == "Pending":
			return False

		self.status = status
		self.last_webhook_event_id = event_id
		self.save(ignore_permissions=True)
		return True

	def hold_refused_resend(self, error: str):
		"""The first send may have gone through, so the refund stays Pending for a person to check."""
		self.lock_row()
		if self.status != "Pending":
			return
		self.error = error
		self.save(ignore_permissions=True)
		frappe.log_error(
			title=_("Refund {0} was refused when sent again").format(self.name),
			message=error,
			reference_doctype=self.doctype,
			reference_name=self.name,
		)

	def mark_failed(self, error: str, refund_id: str | None = None) -> bool:
		"""False when another worker settled the refund first; it keeps that outcome."""
		self.lock_row()
		if self.status != "Pending":
			return False
		self.refund_id = refund_id or self.refund_id
		self.status = "Failed"
		self.error = error
		self.save(ignore_permissions=True)
		return True
