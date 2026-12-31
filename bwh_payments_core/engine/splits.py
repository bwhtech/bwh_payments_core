"""Payments split between the platform and its payees.

A host that offers them uses `SplitPaymentRequestMixin` for its payment request, with a `splits` table, and
`GatewayLinkedAccountMixin` for its payees.
"""

import json
from collections import defaultdict
from dataclasses import asdict

import frappe
from frappe import _
from frappe.utils.data import add_to_date, get_datetime, now_datetime

from bwh_payments_core.currency import to_minor_units
from bwh_payments_core.engine import DEFAULT_DOCTYPES, Doctypes
from bwh_payments_core.engine.payment_request import GatewayPaymentRequestMixin
from bwh_payments_core.models import SplitTransfer
from bwh_payments_core.splits import SplitRefund, allocate_refund
from bwh_payments_core.utils import fresh_named_lock, named_lock

# A split the gateway still does not list this long after the payment needs a person to look at it.
SPLIT_CONFIRMATION_HOURS = 24
UNCONFIRMED_SPLIT_STATUS = "not_confirmed"
# A refund took more from the payment than the platform's share, so the payee holds money that is not theirs.
REFUND_EXCEEDS_PLATFORM_STATUS = "refund_exceeds_platform"
# The payee's linked account is not Active, so the split waits until it is.
ACCOUNT_NOT_ACTIVE_STATUS = "account_not_active"


class SplitAlreadySettledError(frappe.ValidationError):
	"""A split was paid out to its payee, so the gateway can no longer take a refund back from it."""


class SplitPaymentRequestMixin(GatewayPaymentRequestMixin):
	def __init_subclass__(cls, **kwargs):
		super().__init_subclass__(**kwargs)
		for base in cls.__mro__[: cls.__mro__.index(SplitPaymentRequestMixin)]:
			if "update_child_table" in vars(base) and not issubclass(base, SplitPaymentRequestMixin):
				raise TypeError(
					f"{cls.__name__} must list SplitPaymentRequestMixin before {base.__name__}, or a stale save"
					" can undo a split that was already paid out"
				)

	def validate(self):
		super().validate()
		self.validate_splits()

	def before_save(self):
		opens_checkout = not self.order_ref
		super().before_save()
		if opens_checkout:
			for split in self.splits:
				split.transfer_id = f"{self.order_ref}-{split.idx}"
		elif not self.is_new() and self.has_value_changed("status") and self.status == "Paid":
			for split in self.splits:
				split.db_set("hold_until", add_to_date(now_datetime(), days=split.hold_days))

	def on_update(self):
		super().on_update()
		# After the commit: the gateway calls log through `create_request_log`, which commits, and that
		# must not commit half of this save. It never blocks the payment either.
		if (
			self.splits
			and not self.flags.in_insert
			and self.has_value_changed("status")
			and self.status == "Paid"
		):
			frappe.enqueue_doc(self.doctype, self.name, "update_splits", enqueue_after_commit=True)

	def create_refund(
		self, amount: float | None = None, reference: str | None = None, payment_entry: str | None = None
	):
		if not self.splits:
			return super().create_refund(amount, reference, payment_entry)
		# A named lock, so no split is released between the checks and the gateway's answer. It is taken
		# inside the caller's transaction, e.g. a Payment Entry submit, so nothing is committed before the
		# refund is validated; the reads under the lock are locking reads instead.
		with named_lock(get_split_lock_name(self.name)):
			refund = super().create_refund(amount, reference, payment_entry)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			return refund

	def get_refund_values(self, amount: float) -> dict:
		split_refunds = self.allocate_split_refund(amount) if self.splits else None
		# None marks a plain refund, even on a split payment. Dumped, as version-16 refuses a list.
		return {
			"split_refunds": json.dumps([asdict(split_refund) for split_refund in split_refunds])
			if split_refunds
			else None
		}

	def get_refund_arguments(self, settings, refund) -> dict:
		arguments = super().get_refund_arguments(settings, refund)
		# Passed only with splits, so gateways without split support keep their signature.
		if split_refunds := frappe.parse_json(refund.split_refunds or "[]"):
			arguments["split_refunds"] = [SplitRefund(**row) for row in split_refunds]
		return arguments

	def dispatch_refund(self, settings, refund, resend: bool = False) -> Exception | None:
		refusal = super().dispatch_refund(settings, refund, resend)
		# PayU may refuse a resend of a refund it took, so a later error must not roll back this answer.
		if resend and self.splits:
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return refusal

	def resend_unanswered_refunds(self, settings=None):
		if not self.splits:
			super().resend_unanswered_refunds(settings)
			return
		# Under the lock a new refund takes, so a split cannot be released meanwhile.
		with fresh_named_lock(get_split_lock_name(self.name)):
			super().resend_unanswered_refunds(settings)

	def hold_refused_resend(self, refund, error: Exception):
		super().hold_refused_resend(refund, error)
		if not refund.split_refunds:
			return
		# Committed first, so an alert that fails cannot roll back the hold and send the refund again.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		self.alert_system_managers(
			_("Split refund {0} was refused when sent again").format(refund.name),
			_(
				"{0} refused split refund {1} of payment request {2} when it was sent again: {3}. It stays"
				" Pending and is not sent again. Check the refund on the gateway's dashboard."
			).format(self.gateway, refund.name, self.name, error),
		)

	def validate_splits(self):
		if not self.splits or not self.is_new():
			return

		if self.currency_code.upper() not in self.get_gateway_settings().split_currencies():
			frappe.throw(
				_("{0} cannot split payments in {1}").format(frappe.bold(self.gateway), self.currency_code)
			)
		accounts = [split.linked_account for split in self.splits]
		if len(set(accounts)) != len(accounts):
			frappe.throw(_("Each linked account can take only one split of a payment"))
		for split in self.splits:
			if to_minor_units(split.amount, self.currency_code) <= 0:
				frappe.throw(_("Split amount must be greater than zero"))
			account = frappe.db.get_value(
				self.doctypes.linked_account, split.linked_account, ["gateway", "status"]
			)
			if account != (self.gateway, "Active"):
				frappe.throw(
					_("{0} is not an Active linked account on {1}").format(
						frappe.bold(split.linked_account), frappe.bold(self.gateway)
					)
				)
		total = sum(to_minor_units(split.amount, self.currency_code) for split in self.splits)
		if total > to_minor_units(self.amount, self.currency_code):
			frappe.throw(_("Splits add up to more than the payment"))

	def update_child_table(self, fieldname: str, df=None):
		# Split rows change only through db_set, so a save from a copy loaded before a release cannot undo it.
		if fieldname != "splits":
			super().update_child_table(fieldname, df)

	def update_splits(self):
		"""Mark the splits the gateway now holds, fail the ones it never confirmed, and release the due ones."""
		with fresh_named_lock(get_split_lock_name(self.name)):
			self.reload()
			settings = self.get_gateway_settings()
			# A split failed as never confirmed is asked about again, so one the gateway lists late recovers.
			if unconfirmed := [
				split
				for split in self.splits
				if split.status == "Pending" or split.gateway_status == UNCONFIRMED_SPLIT_STATUS
			]:
				# A gateway that will not list the splits yet must not keep them from failing after a day.
				self.apply_split_transfers(
					_("Could not read the splits of {0}").format(self.name),
					lambda: settings.get_split_transfers(self),
					unconfirmed,
				)
				self.fail_unconfirmed_splits()

			self.release_due_splits(settings)

	def release_due_splits(self, settings):
		# A Pending refund may still take from any split, and a split refunded in full has nothing to pay out.
		if frappe.db.exists(self.doctypes.refund, {"payment_request": self.name, "status": "Pending"}):
			return
		taken = self.get_split_taken()
		# PayU releases a split whole, so no split is released while a refund reaches into one.
		if self.get_unallocated_refund(taken) > self.get_platform_share():
			self.hold_splits_for_refund()
			return
		now = now_datetime()
		for split in self.splits:
			if (
				split.status != "Held"
				or get_datetime(split.hold_until) > now
				or taken[split.name] >= to_minor_units(split.amount, self.currency_code)
			):
				continue
			if not self.is_payee_active(split):
				continue
			# The next sync retries a failed release; the other splits must not wait for it.
			self.apply_split_transfers(
				_("Could not release split {0}").format(split.name),
				lambda split=split: [settings.release_split(self, split)],
				[split],
			)
			# PayU has no un-release, so a later failure must not roll back the Settled status.
			frappe.db.commit()  # nosemgrep: frappe-manual-commit

	def is_payee_active(self, split) -> bool:
		"""A split goes only to an Active payee. The first time one is not, the System Managers hear of it."""
		if frappe.db.get_value(self.doctypes.linked_account, split.linked_account, "status") == "Active":
			return True
		if split.gateway_status != ACCOUNT_NOT_ACTIVE_STATUS:
			split.db_set("gateway_status", ACCOUNT_NOT_ACTIVE_STATUS)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit
			self.alert_system_managers(
				_("Split {0} waits for an Active payee").format(split.name),
				_(
					"Linked account {0} is not Active, so split {1} of payment request {2} is not released."
					" It is released once the account is Active again."
				).format(split.linked_account, split.name, self.name),
			)
		return False

	def get_platform_share(self) -> int:
		"""What the platform keeps of the payment, in minor units. A Failed split stays with the platform."""
		currency = self.currency_code
		return to_minor_units(self.amount, currency) - sum(
			to_minor_units(split.amount, currency) for split in self.splits if split.status != "Failed"
		)

	def get_unallocated_refund(self, taken: dict[str, int]) -> int:
		"""Refunded in minor units that no split gave back, e.g. a plain or external refund."""
		return to_minor_units(self.refund_amount, self.currency_code) - sum(taken.values())

	def hold_splits_for_refund(self):
		held = [
			split
			for split in self.splits
			if split.status == "Held" and split.gateway_status != REFUND_EXCEEDS_PLATFORM_STATUS
		]
		if not held:
			return
		for split in held:
			split.db_set("gateway_status", REFUND_EXCEEDS_PLATFORM_STATUS)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		self.alert_system_managers(
			_("Splits of {0} are held after a refund").format(self.name),
			_(
				"Refunds on payment request {0} took more than the platform's share, so splits {1} are not"
				" released. Recover the difference from the payee before releasing them on the gateway."
			).format(self.name, ", ".join(split.name for split in held)),
		)

	def alert_system_managers(self, subject: str, message: str):
		"""Email the System Managers. A mail that cannot be sent is logged and never raises."""
		try:
			frappe.sendmail(recipients=get_system_manager_emails(), subject=subject, message=message)
		except Exception:
			frappe.log_error(
				title=_("Could not send the alert: {0}").format(subject),
				reference_doctype=self.doctype,
				reference_name=self.name,
			)

	def apply_split_transfers(self, error_title: str, get_transfers, splits: list):
		"""Apply what the gateway reports to `splits` only, so a settled sibling is never moved back."""
		try:
			transfers: list[SplitTransfer] = get_transfers()
		except Exception:
			frappe.clear_last_message()
			frappe.log_error(title=error_title, reference_doctype=self.doctype, reference_name=self.name)
			return
		rows = {split.name: split for split in splits}
		failed = []
		for transfer in transfers:
			if split := rows.get(transfer.split):
				if transfer.status == "Failed" and split.status != "Failed":
					failed.append(split.name)
				split.db_set({"status": transfer.status, "gateway_status": transfer.gateway_status})
		if failed:
			self.report_failed_splits(failed)

	def report_failed_splits(self, failed: list[str]):
		# Committed first, so a log or mail that fails never rolls the failure back to be alerted again.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		title = _("{0} failed splits {1} of {2}").format(self.gateway, ", ".join(failed), self.name)
		frappe.log_error(title=title, reference_doctype=self.doctype, reference_name=self.name)
		self.alert_system_managers(
			title,
			_(
				"{0} reports splits {1} of payment request {2} as failed, so the payees will not be paid"
				" through it. Check the payment on the gateway's dashboard."
			).format(self.gateway, ", ".join(failed), self.name),
		)

	def fail_unconfirmed_splits(self):
		now = now_datetime()
		failed = []
		for split in self.splits:
			if split.status != "Pending" or not split.hold_until:
				continue
			paid_at = add_to_date(get_datetime(split.hold_until), days=-split.hold_days)
			if add_to_date(paid_at, hours=SPLIT_CONFIRMATION_HOURS) < now:
				split.db_set({"status": "Failed", "gateway_status": UNCONFIRMED_SPLIT_STATUS})
				failed.append(split.name)
		if not failed:
			return

		# Committed first, so a mail that cannot be sent never rolls the failure back to be alerted again.
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		self.alert_system_managers(
			_("{0} never confirmed the splits of {1}").format(self.gateway, self.name),
			_(
				"{0} has not confirmed splits {1} of payment request {2} {3} hours after the payment. Check"
				" the payment on the gateway's dashboard."
			).format(self.gateway, ", ".join(failed), self.name, SPLIT_CONFIRMATION_HOURS),
		)

	def lock_split_rows(self):
		"""Lock the split rows and read their current status, past the transaction's snapshot."""
		statuses = dict(
			frappe.qb.get_query(
				self.doctypes.payment_split,
				fields=["name", "status"],
				filters={"parent": self.name, "parenttype": self.doctype},
				for_update=True,
			).run()
		)
		for split in self.splits:
			split.status = statuses[split.name]

	def allocate_split_refund(self, amount: float) -> list[SplitRefund] | None:
		self.lock_split_rows()
		if any(split.status == "Settled" for split in self.splits):
			raise SplitAlreadySettledError(
				_("This payment was already paid out, so it cannot be refunded through {0}").format(
					self.gateway
				)
			)

		# No split can give anything back, so the refund comes from the platform alone.
		if all(split.status == "Failed" for split in self.splits):
			return None

		currency = self.currency_code
		taken = self.get_split_taken()
		refunded_before = to_minor_units(self.refund_amount, currency) + to_minor_units(
			self.get_pending_refund_amount(), currency
		)
		takes = allocate_refund(
			to_minor_units(self.amount, currency),
			refunded_before,
			to_minor_units(amount, currency),
			# A Failed split may never have reached the payee, so it gives nothing back.
			[
				(0 if split.status == "Failed" else to_minor_units(split.amount, currency), taken[split.name])
				for split in self.splits
			],
		)
		# One row per split, zero takes included: the gateway may need the first payee's row for the
		# platform's part even when the payee gives nothing back.
		return [
			SplitRefund(split.name, split.account_id, take)
			for split, take in zip(self.splits, takes, strict=True)
		]

	def get_split_taken(self) -> dict[str, int]:
		"""Each split's share of every Processed and Pending refund, in minor units. Failed ones dropped out."""
		taken = defaultdict(int)
		for split_refunds in frappe.qb.get_query(
			self.doctypes.refund,
			fields=["split_refunds"],
			filters={
				"payment_request": self.name,
				"status": ["!=", "Failed"],
				"split_refunds": ["is", "set"],
			},
			for_update=True,
		).run(pluck=True):
			for row in frappe.parse_json(split_refunds):
				taken[row["split"]] += row["amount_minor"]
		return taken


def get_split_lock_name(payment_request: str) -> str:
	return f"bwh_split_{payment_request}"


def sync_splits(doctypes: Doctypes = DEFAULT_DOCTYPES):
	"""Hourly: confirm Pending splits and release the Held ones that are due."""
	split = frappe.qb.DocType(doctypes.payment_split)
	request = frappe.qb.DocType(doctypes.payment_request)
	requests = (
		frappe.qb.from_(split)
		.join(request)
		.on(split.parent == request.name)
		.select(split.parent)
		.distinct()
		# A checkout that was never paid keeps Pending splits with no hold_until for good.
		.where(split.hold_until.isnotnull())
		.where(
			(split.status == "Pending")
			# A split the gateway failed for good, or one on a payment refunded in full, has nothing left.
			| ((split.status == "Failed") & (split.gateway_status == UNCONFIRMED_SPLIT_STATUS))
			| (
				(split.status == "Held")
				& (split.hold_until <= now_datetime())
				& (request.status != "Refunded")
			)
		)
		.run(pluck=True)
	)
	# First, so a refund that settles now no longer holds back a release: a split refund, or any refund on a
	# request with splits to release, such as one raised from the gateway's dashboard. Split refunds the
	# gateway did not answer for are sent again under their own name.
	run_on_requests(
		frappe.get_all(
			doctypes.refund,
			filters={"status": "Pending"},
			or_filters={"split_refunds": ["is", "set"], "payment_request": ["in", requests]},
			pluck="payment_request",
			distinct=True,
		),
		"update_pending_refunds",
		doctypes,
	)
	run_on_requests(requests, "update_splits", doctypes)


def get_system_manager_emails() -> list[str]:
	users = frappe.get_all(
		"Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent"
	)
	return frappe.get_all(
		"User",
		filters={"name": ["in", [*users, "Administrator"]], "enabled": 1, "email": ["is", "set"]},
		pluck="email",
	)


def run_on_requests(requests: list[str], method: str, doctypes: Doctypes):
	"""One request's failure is logged and must not stop the others."""
	for name in requests:
		try:
			getattr(frappe.get_doc(doctypes.payment_request, name), method)()
		except Exception:
			frappe.log_error(
				title=_("Could not run {0} on {1}").format(method, name),
				reference_doctype=doctypes.payment_request,
				reference_name=name,
			)
