import frappe
from frappe import _
from frappe.utils.data import cstr, flt, now_datetime, time_diff_in_seconds

from bwh_payments_core.connectors import GatewayRefundFailedError, GatewayRefusedError, PaidNotConfirmedError
from bwh_payments_core.currency import get_minor_unit_exponent
from bwh_payments_core.engine import DEFAULT_DOCTYPES, Doctypes
from bwh_payments_core.engine.checkout import get_return_url
from bwh_payments_core.models import CheckoutSession, EmbeddedCheckout, PaymentResult, RefundResult
from bwh_payments_core.utils import (
	is_local_path,
	reload_for_update,
	run_as_administrator,
	without_commits,
)

REFUNDABLE_STATUSES = ("Paid", "Partially Refunded")
WEBHOOK_WRITABLE_STATUSES = ("Paid", "Not Paid", "Cancelled", "Expired")
CLOSED_STATUSES = ("Not Paid", "Cancelled", "Expired")


class GatewayPaymentRequestMixin:
	doctypes: Doctypes = DEFAULT_DOCTYPES
	# The host's whitelisted path that runs `checkout.return_from_gateway`; needed only with `redirect_to`.
	return_endpoint: str | None = None

	def validate(self):
		self.validate_new_checkout_is_pending()
		self.validate_redirect_to()
		self.validate_amount_precision()

	def validate_redirect_to(self):
		if self.redirect_to and not is_local_path(self.redirect_to):
			frappe.throw(_("Redirect To must be a path on this site, such as /orders/1"))

	def validate_new_checkout_is_pending(self):
		# A request without order_ref opens a real checkout, so it cannot already be settled.
		if self.is_new() and not self.order_ref and self.status != "Pending":
			frappe.throw(_("A new checkout must start as Pending"))

	def validate_amount_precision(self):
		exponent = get_minor_unit_exponent(self.currency_code)
		if flt(self.amount, self.precision("amount")) == flt(self.amount, exponent):
			return

		frappe.throw(
			_(
				"{0} amounts carry {1} decimals but this site stores currency to {2}. Enable"
				" <b>Use Number Format From Currency</b> in System Settings before taking {0} payments."
			).format(frappe.bold(self.currency_code), exponent, self.precision("amount")),
			title=_("Currency Precision Too Low"),
		)

	def before_save(self):
		if not self.order_ref:
			self.create_session()
		elif not self.is_new() and self.has_value_changed("status") and self.status == "Paid":
			self.gateway_transaction_ref = self.gateway_transaction_ref or self.fetch_transaction_ref()
			if self.meta.has_field("payment_method"):
				self.payment_method = self.payment_method or self.fetch_payment_method()

	def on_update(self):
		# frappe/payments convention, so apps written for it settle orders unchanged.
		# An insert that is already Paid is an import of a payment settled elsewhere.
		if not self.flags.in_insert and self.has_value_changed("status") and self.status == "Paid":
			frappe.get_doc(self.ref_doctype, self.ref_docname).run_method(
				"on_payment_authorized", "Completed"
			)

	def get_gateway_settings(self):
		gateway_settings = frappe.get_cached_value(self.doctypes.profile, self.gateway, "gateway_settings")
		if not gateway_settings:
			frappe.throw(
				_("{0} is kept for history only and cannot be used").format(frappe.bold(self.gateway))
			)
		return frappe.get_single(gateway_settings)

	def create_session(self):
		settings = self.get_gateway_settings()
		if self.is_embedded_checkout() and settings.supports_embedded_checkout:
			self.create_embedded_session(settings)
			return

		if self.meta.has_field("checkout"):
			self.checkout = "Redirect"
		session = CheckoutSession.model_validate(
			settings.create_session(
				flt(self.amount),
				self.currency_code,
				reference=self.name,
				customer=self.get_customer_details(),
				**self.get_optional_session_arguments(),
			)
		)
		self.order_ref = session.session_id
		self.order_url = session.redirect_url
		self.success_url = session.success_url
		self.cancel_url = session.cancel_url
		self.failure_url = session.failure_url

	def create_embedded_session(self, settings):
		session = EmbeddedCheckout.model_validate(
			settings.create_embedded_session(
				flt(self.amount),
				self.currency_code,
				reference=self.name,
				customer=self.get_customer_details(),
				description=getattr(self, "description", None),
			)
		)
		self.order_ref = session.session_id
		self.checkout_options = frappe.as_json(session.model_dump(exclude={"session_id"}))

	def is_embedded_checkout(self) -> bool:
		return getattr(self, "checkout", None) == "Embedded"

	def get_embedded_checkout(self) -> EmbeddedCheckout:
		self.validate_embedded_checkout()
		return EmbeddedCheckout(session_id=self.order_ref, **frappe.parse_json(self.checkout_options))

	def confirm_embedded_payment(self, payload: dict) -> str:
		"""Apply what the embedded checkout handed the page, once the gateway vouches for it."""
		self.validate_embedded_checkout()
		if self.status == "Pending":
			status = self.get_gateway_settings().verify_embedded_payment(self.order_ref, payload)
			# The pay page is often a guest's, and settling the order downstream needs a real user.
			with run_as_administrator():
				self.apply_webhook_status(status)
		return self.status

	def validate_embedded_checkout(self):
		if not self.is_embedded_checkout():
			frappe.throw(_("Payment {0} is not an embedded checkout").format(self.name))

	def get_optional_session_arguments(self) -> dict:
		# Passed only when set, so gateways written before these arguments keep working.
		arguments = {}
		if self.redirect_to:
			arguments["return_url"] = get_return_url(self.return_endpoint, self.name)
		if description := getattr(self, "description", None):
			arguments["description"] = description
		return arguments

	def fetch_transaction_ref(self) -> str | None:
		return self.fetch_from_gateway(
			lambda settings: settings.get_transaction_ref(self.order_ref),
			_("Could not read the settled transaction for {0}").format(self.name),
		)

	def fetch_payment_method(self) -> str | None:
		return self.fetch_from_gateway(
			lambda settings: settings.get_payment_method(
				self.order_ref, transaction_ref=self.gateway_transaction_ref
			),
			_("Could not read the payment method for {0}").format(self.name),
		)

	def fetch_from_gateway(self, read, error_title: str):
		"""The payment stands without what is read here, so a failed lookup must not block it."""
		try:
			# Live clients log each call, and that commit would drop the settlement lock mid-save.
			with without_commits():
				return read(self.get_gateway_settings())
		except Exception:
			frappe.clear_last_message()
			frappe.log_error(title=error_title)
			return None

	def get_customer_details(self) -> dict:
		address = None
		if self.customer_address:
			address_doc = frappe.get_cached_doc("Address", self.customer_address)
			address = {
				"line1": address_doc.address_line1,
				"city": address_doc.city,
				"country": address_doc.country,
			}
		return {
			"ref": self.customer_ref or "",
			"email": self.customer_email or "",
			"phone": self.customer_phone or "",
			"name": {
				"forenames": self.customer_forenames or "",
				"surname": self.customer_surname or "",
			},
			"address": address,
		}

	def sync_status(self):
		webhook_ref = self.flags.pop("webhook_transaction_ref", None)
		paid_callback = self.flags.pop("paid_callback", False)
		# Asking the gateway may capture, so a request that is no longer Pending never asks.
		result = self.get_payment_result() if self.status == "Pending" else None

		# Locked after the slow gateway call, or a webhook committed meanwhile raises TimestampMismatchError.
		self.lock_row()

		status_changed = self.apply_synced_status(self.expire_if_overdue(result, paid_callback))
		# A poll can settle the payment before the callback brings the receipt.
		receipt_added = self.set_transaction_ref(webhook_ref)
		if status_changed or receipt_added:
			self.save(ignore_permissions=True)

	def expire_if_overdue(self, result: PaymentResult | None, paid_callback: bool) -> PaymentResult | None:
		"""A result still Pending past the gateway's time limit expires, so the cart is not held for good.
		A paid callback keeps it Pending while its job runs; its failed log keeps the receipt after that."""
		if not result or result.status != "Pending" or paid_callback:
			return result
		timeout = getattr(self.get_gateway_settings(), "pending_timeout_seconds", None)
		creation = getattr(self, "creation", None)
		if not timeout or not creation or time_diff_in_seconds(now_datetime(), creation) < timeout:
			return result
		return result.model_copy(update={"status": "Expired", "reason_code": "unconfirmed"})

	def get_payment_result(self) -> PaymentResult:
		return PaymentResult.model_validate(self.get_gateway_settings().get_payment_result(self.order_ref))

	def apply_synced_status(self, result: PaymentResult | None) -> bool:
		if flt(self.refund_amount) > 0:
			self.status = self.resolve_refund_status()
			return True
		if self.status != "Pending" or not result or result.status not in WEBHOOK_WRITABLE_STATUSES:
			return False

		self.status = result.status
		self.set_status_details(result)
		return True

	def set_transaction_ref(self, transaction_ref: str | None) -> bool:
		"""Keep the first receipt of a paid request; a later one never replaces it."""
		if not transaction_ref or self.gateway_transaction_ref or self.status != "Paid":
			return False
		self.gateway_transaction_ref = transaction_ref
		return True

	def set_status_details(self, result: PaymentResult | None):
		"""Store why the payment did not complete, on hosts whose doctype has the fields."""
		if not result:
			return
		is_paid = self.status == "Paid"
		if self.meta.has_field("status_reason_code"):
			self.status_reason_code = None if is_paid else result.reason_code
		if self.meta.has_field("status_reason"):
			self.status_reason = None if is_paid else result.gateway_message

	def record_late_payment(self, transaction_ref: str | None = None, retry_while_pending: bool = False):
		"""Record a payment that arrived after the request closed. The status never changes."""
		settings = self.get_gateway_settings()
		if not settings.verify_late_payment or self.gateway_transaction_ref:
			return
		if self.is_late_payment_recorded:
			self.add_late_receipt(transaction_ref)
			return
		result = self.get_payment_result()
		if result.status == "Pending" and retry_while_pending:
			raise PaidNotConfirmedError(_("{0} is still processing this payment").format(self.gateway))
		if result.status != "Paid":
			return

		self.lock_row()
		if self.gateway_transaction_ref or self.is_late_payment_recorded:
			return
		receipt = transaction_ref or result.transaction_ref
		if receipt:
			self.gateway_transaction_ref = receipt
		if self.meta.has_field("status_reason_code"):
			# Marks a payment with no receipt as recorded, so a later sweep does not report it again.
			self.status_reason_code = "paid_late"
		self.save(ignore_permissions=True)

		frappe.log_error(
			title=_("{0} payment received for a closed request {1}").format(self.gateway, self.name),
			message=f"Receipt: {receipt or 'not sent'}",
		)
		frappe.get_doc(self.ref_doctype, self.ref_docname).run_method("on_late_payment", self)
		self.flags.late_payment = True

	def add_late_receipt(self, transaction_ref: str | None):
		"""A retried callback brings the receipt of a late payment that a poll already recorded."""
		if not transaction_ref:
			return
		self.lock_row()
		if not self.gateway_transaction_ref:
			self.gateway_transaction_ref = transaction_ref
			self.save(ignore_permissions=True)

	@property
	def is_late_payment_recorded(self) -> bool:
		return self.meta.has_field("status_reason_code") and self.status_reason_code == "paid_late"

	def release_if_unpaid(self) -> bool:
		self.sync_status()
		if self.status != "Pending":
			return self.status in ("Cancelled", "Expired", "Not Paid")

		if not self.get_gateway_settings().cancel_session(self.order_ref):
			self.sync_status()
			return False

		self.lock_row()
		# A recorded transaction means the shopper was charged, even if the request is not Paid yet.
		if self.status != "Pending" or self.gateway_transaction_ref:
			return False

		self.status = "Cancelled"
		self.save(ignore_permissions=True)
		return True

	def get_unrefunded_amount(self) -> float:
		precision = get_minor_unit_exponent(self.currency_code)
		return flt(flt(self.amount, precision) - flt(self.refund_amount, precision), precision)

	def get_pending_refund_amount(self) -> float:
		# A locking read, so a refund another worker reserved after this transaction's snapshot counts.
		pending = frappe.db.get_values(
			self.doctypes.refund,
			{"payment_request": self.name, "status": "Pending"},
			"amount",
			for_update=True,
			pluck=True,
		)
		return sum(flt(amount) for amount in pending)

	def get_remaining_refundable_amount(self) -> float:
		precision = get_minor_unit_exponent(self.currency_code)
		return flt(self.get_unrefunded_amount() - self.get_pending_refund_amount(), precision)

	def resolve_refund_status(self) -> str:
		if self.get_unrefunded_amount() < 10 ** -get_minor_unit_exponent(self.currency_code):
			return "Refunded"
		return "Partially Refunded"

	def lock_row(self):
		reload_for_update(self)

	def refund(self, amount: float | None = None, payment_entry: str | None = None) -> dict:
		self.create_refund(amount, payment_entry=payment_entry)
		self.reload()
		return self.get_refund_summary()

	def create_refund(
		self, amount: float | None = None, reference: str | None = None, payment_entry: str | None = None
	):
		self.lock_row()

		if self.status not in REFUNDABLE_STATUSES:
			frappe.throw(
				_("Cannot refund a payment in status {0}").format(frappe.bold(_(self.status))),
				title=_("Refund Not Allowed"),
			)

		if payment_entry:
			payment_entry = get_original_payment_entry(payment_entry)
			if payment_entry in self.get_refunded_payment_entries():
				return None
			if existing := self.get_refund_for_payment_entry(payment_entry):
				return existing

		precision = get_minor_unit_exponent(self.currency_code)
		remaining = self.get_remaining_refundable_amount()
		# `is None`, not falsy: flt(0.004, 2) is 0 and must not mean "refund everything".
		amount = remaining if amount is None else flt(amount, precision)

		if amount <= 0:
			frappe.throw(_("Refund amount must be greater than zero"))
		if amount > remaining:
			frappe.throw(
				_("Refund amount ({0}) exceeds the remaining refundable amount ({1})").format(
					amount, remaining
				)
			)

		# Read first: an error past the commit below leaves the refund Pending.
		settings = self.get_gateway_settings()
		refund_values = self.get_refund_values(amount)
		refund = frappe.get_doc(
			{
				"doctype": self.doctypes.refund,
				"payment_request": self.name,
				"amount": amount,
				"reference": reference,
				"payment_entry": payment_entry,
				**refund_values,
			}
		).insert(ignore_permissions=True)
		# Commit before the slow gateway call (drops the lock); the Pending refund now holds its amount.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit

		if refusal := self.dispatch_refund(settings, refund):
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			raise refusal
		return refund

	def dispatch_refund(self, settings, refund, resend: bool = False) -> Exception | None:
		"""Send the refund and apply the answer. A refusal fails the refund and is returned. With no answer,
		or a refused resend, it stays Pending and keeps its amount reserved, so the money cannot go back twice."""
		try:
			result = self.send_refund(settings, refund)
		except Exception as error:
			start_answer_transaction()
			if is_refusal(settings, error):
				if resend and not isinstance(error, GatewayRefundFailedError):
					frappe.clear_last_message()
					self.hold_refused_resend(refund, error)
					return None
				return error if refund.mark_failed(str(error), getattr(error, "refund_id", None)) else None
			frappe.clear_last_message()
			frappe.log_error(title=_("No answer from {0} for refund {1}").format(self.gateway, refund.name))
			return None
		start_answer_transaction()
		refund.apply_gateway_result(result)
		return None

	def get_refund_values(self, amount: float) -> dict:
		"""Extra fields a new refund is stored with."""
		return {}

	def hold_refused_resend(self, refund, error: Exception):
		refund.hold_refused_resend(str(error))

	def send_refund(self, settings, refund) -> RefundResult:
		result = settings.refund_payment(
			self.order_ref,
			flt(refund.amount),
			self.currency_code,
			**self.get_refund_arguments(settings, refund),
		)
		return RefundResult.model_validate(result or {})

	def get_refund_arguments(self, settings, refund) -> dict:
		# Passed only to gateways that opt in, so the others keep their signature.
		arguments = {}
		if settings.idempotent_refunds:
			arguments = {"idempotency_key": refund.name, "transaction_ref": self.gateway_transaction_ref}
		if settings.refund_needs_request:
			arguments["request"] = self
		return arguments

	def sync_refunds(self):
		# Not check_permission: it is skipped when an earlier save set flags.ignore_permissions.
		frappe.has_permission(self.doctype, "write", self, throw=True)
		self.update_pending_refunds()

	def update_pending_refunds(self):
		settings = self.get_gateway_settings()
		self.resend_unanswered_refunds(settings)
		for name in frappe.get_all(
			self.doctypes.refund,
			filters={"payment_request": self.name, "status": "Pending", "refund_id": ["is", "set"]},
			pluck="name",
		):
			refund = frappe.get_doc(self.doctypes.refund, name)
			result = settings.get_refund_status(self.order_ref, refund.refund_id)
			if result:
				refund.apply_gateway_status(RefundResult.model_validate(result).status)

		self.record_unknown_refunds(settings)

	def resend_unanswered_refunds(self, settings=None):
		"""The same key makes the gateway return the refund it already made, or make it now."""
		settings = settings or self.get_gateway_settings()
		if not settings.idempotent_refunds:
			return
		for name in frappe.get_all(
			self.doctypes.refund,
			filters={
				"payment_request": self.name,
				"refund_id": ["is", "not set"],
				"status": "Pending",
				# Held after a refused resend: it waits for a person.
				"error": ["is", "not set"],
			},
			pluck="name",
		):
			if self.dispatch_refund(settings, frappe.get_doc(self.doctypes.refund, name), resend=True):
				# The refund is now Failed with its reason; the others still have to be sent.
				frappe.clear_last_message()

	def record_unknown_refunds(self, settings):
		results = [
			RefundResult.model_validate(result) for result in settings.list_refunds(self.order_ref) or []
		]
		if not results:
			return
		# Under the lock, so a refund webhook recording the same refund meanwhile is seen here.
		self.lock_row()
		# One of our refunds still waiting for its id may be among them; recording it now would count it twice.
		if self.has_unanswered_refunds():
			return
		for result in results:
			if result.refund_id and not self.find_refund(result.refund_id):
				self.record_external_refund(result.refund_id, result.amount).apply_gateway_status(
					result.status
				)

	def find_refund(self, refund_id: str):
		"""Locking reads, so a refund another worker recorded after this transaction's snapshot is found."""
		name = frappe.db.get_value(self.doctypes.refund, {"refund_id": refund_id}, "name", for_update=True)
		return frappe.get_doc(self.doctypes.refund, name, for_update=True) if name else None

	def has_unanswered_refunds(self) -> bool:
		return bool(
			frappe.db.get_value(
				self.doctypes.refund,
				{"payment_request": self.name, "refund_id": ["is", "not set"], "status": "Pending"},
				"name",
				for_update=True,
			)
		)

	def record_external_refund(self, refund_id: str, amount: float):
		return frappe.get_doc(
			{
				"doctype": self.doctypes.refund,
				"payment_request": self.name,
				"refund_id": refund_id,
				"amount": amount,
			}
		).insert(ignore_permissions=True)

	def get_refund_for_payment_entry(self, payment_entry: str):
		name = frappe.db.get_value(
			self.doctypes.refund,
			{"payment_entry": payment_entry, "status": ["!=", "Failed"]},
			"name",
			for_update=True,
		)
		return frappe.get_doc(self.doctypes.refund, name, for_update=True) if name else None

	def add_processed_refund(self, refund):
		self.lock_row()
		precision = get_minor_unit_exponent(self.currency_code)
		self.refund_amount = flt(flt(self.refund_amount, precision) + flt(refund.amount), precision)
		self.append_refund_id(refund.refund_id)
		self.status = self.resolve_refund_status()
		self.save(ignore_permissions=True)

	def get_refund_summary(self) -> dict:
		return {"refund_amount": self.refund_amount, "status": self.status, "refund_id": self.refund_id}

	def append_refund_id(self, refund_id: str | None):
		if not refund_id:
			return
		existing_ids = [entry for entry in (self.refund_id or "").split(",") if entry]
		existing_ids.append(refund_id)
		self.refund_id = ",".join(existing_ids)

	def get_refunded_payment_entries(self) -> list[str]:
		# Legacy ledger: entries refunded before Gateway Refund existed.
		return [entry for entry in (self.refund_payment_entries or "").split(",") if entry]

	def apply_webhook_status(
		self,
		status: str,
		event_id: str | None = None,
		transaction_ref: str | None = None,
		*,
		details: PaymentResult | None = None,
	) -> bool:
		self.lock_row()

		if event_id and self.last_webhook_event_id == event_id:
			return False
		if self.status != "Pending":
			if status == "Paid" and self.set_transaction_ref(transaction_ref):
				self.save(ignore_permissions=True)
			return False
		if status not in WEBHOOK_WRITABLE_STATUSES:
			return False

		self.status = status
		self.last_webhook_event_id = event_id
		if transaction_ref and not self.gateway_transaction_ref:
			self.gateway_transaction_ref = transaction_ref
		self.set_status_details(details)
		self.save(ignore_permissions=True)
		return True


def start_answer_transaction():
	"""Apply the gateway's answer in a transaction whose first read is its lock.

	Under MariaDB's snapshot isolation, locking a row another worker changed after an earlier read fails,
	and the answer would be lost. A no-op inside `without_commits()`, where the webhook job retries instead.
	"""
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def is_refusal(settings, error: Exception) -> bool:
	"""A gateway without refund keys cannot be asked again, so any error fails its refund."""
	return not settings.idempotent_refunds or isinstance(error, GatewayRefusedError)


def get_original_payment_entry(payment_entry: str | int) -> str:
	while amended_from := frappe.db.get_value("Payment Entry", payment_entry, "amended_from"):
		payment_entry = amended_from
	# cstr: an autoincrement int name would never match the comma-joined ledger.
	return cstr(payment_entry)


def refund_on_payment_entry(doc, method=None, doctypes: Doctypes = DEFAULT_DOCTYPES):
	if doc.payment_type != "Pay" or not doc.reference_no:
		return

	request_name = frappe.db.get_value(
		doctypes.payment_request,
		{"order_ref": doc.reference_no, "status": ["in", REFUNDABLE_STATUSES]},
		"name",
	)
	if not request_name:
		return

	payment_request = frappe.get_doc(doctypes.payment_request, request_name)
	# A supplier payment can share the reference_no by chance; the Mode of Payment must match too.
	if doc.mode_of_payment != payment_request.gateway:
		return

	payment_request.refund(flt(doc.paid_amount), payment_entry=doc.name)
