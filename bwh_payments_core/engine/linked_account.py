import json

import frappe
import pydantic
from frappe import _

from bwh_payments_core.engine import DEFAULT_DOCTYPES, Doctypes
from bwh_payments_core.models import LinkedAccountDetails, LinkedAccountState
from bwh_payments_core.utils import fresh_named_lock


class GatewayLinkedAccountMixin:
	doctypes: Doctypes = DEFAULT_DOCTYPES

	def validate(self):
		if self.is_new() and not get_gateway_settings(self.gateway, self.doctypes).split_currencies():
			frappe.throw(_("{0} cannot split payments").format(frappe.bold(self.gateway)))
		if self.status == "Active" and not self.account_id:
			frappe.throw(_("An Active linked account needs the payee's Account ID on the gateway"))
		self.validate_one_active_account()

	def validate_one_active_account(self):
		if self.status != "Active":
			return
		if frappe.db.exists(
			self.doctypes.linked_account,
			{
				"gateway": self.gateway,
				"ref_doctype": self.ref_doctype,
				"ref_docname": self.ref_docname,
				"status": "Active",
				"name": ("!=", self.name),
			},
		):
			frappe.throw(
				_("{0} already has an Active account on {1}").format(
					frappe.bold(self.ref_docname), frappe.bold(self.gateway)
				)
			)

	def update_from_gateway(self):
		state = get_gateway_settings(self.gateway, self.doctypes).get_linked_account_state(self)
		if state is None:
			return
		state = LinkedAccountState.model_validate(state)
		self.update(
			{
				"status": state.status,
				"gateway_status": state.gateway_status,
				# Dumped, as version-16 refuses a list.
				"requirements": json.dumps(state.requirements),
				"account_id": state.account_id or self.account_id,
			}
		)
		self.save(ignore_permissions=True)


def get_gateway_settings(gateway: str, doctypes: Doctypes = DEFAULT_DOCTYPES):
	return frappe.get_cached_doc(frappe.get_cached_value(doctypes.profile, gateway, "gateway_settings"))


def get_linked_account(
	gateway: str, ref_doctype: str, ref_docname: str, doctypes: Doctypes = DEFAULT_DOCTYPES
) -> str | None:
	"""The payee's Active account on `gateway`, else its newest one that is not Suspended. Only an Active one
	receives money."""
	accounts = frappe.get_all(
		doctypes.linked_account,
		filters={
			"gateway": gateway,
			"ref_doctype": ref_doctype,
			"ref_docname": ref_docname,
			"status": ["!=", "Suspended"],
		},
		fields=["name", "status"],
		order_by="creation desc",
	)
	for account in accounts:
		if account.status == "Active":
			return account.name
	return accounts[0].name if accounts else None


def submit_linked_account(
	gateway: str, ref_doctype: str, ref_docname: str, details: dict, doctypes: Doctypes = DEFAULT_DOCTYPES
):
	"""Onboard the payee on `gateway`, or resume an onboarding that stopped, and return its account.

	`details` (`LinkedAccountDetails`) go to the gateway only: they are never stored or logged.
	"""
	invalid = []
	try:
		details = LinkedAccountDetails.model_validate(details)
	except pydantic.ValidationError as error:
		invalid = sorted({".".join(str(part) for part in item["loc"]) for item in error.errors()})
	# Thrown outside the except block: pydantic's message repeats the values, PAN and bank details included.
	if invalid:
		frappe.throw(_("Invalid payee details: {0}").format(", ".join(invalid)))

	# Two submits at once would each create a child merchant.
	with fresh_named_lock(f"bwh_linked_account:{gateway}:{ref_doctype}:{ref_docname}"):
		if name := get_linked_account(gateway, ref_doctype, ref_docname, doctypes):
			account = frappe.get_doc(doctypes.linked_account, name)
		else:
			account = frappe.get_doc(
				{
					"doctype": doctypes.linked_account,
					"gateway": gateway,
					"ref_doctype": ref_doctype,
					"ref_docname": ref_docname,
				}
			).insert(ignore_permissions=True)
			# Committed before the gateway call, so the ids each onboarding step returns have a row to land on.
			frappe.db.commit()  # nosemgrep: frappe-manual-commit

		get_gateway_settings(gateway, doctypes).submit_linked_account(account, details)
	account.reload()
	account.update_from_gateway()
	return account


def sync_linked_accounts(doctypes: Doctypes = DEFAULT_DOCTYPES):
	"""Hourly: follow payees through onboarding until the gateway activates them."""
	for name in frappe.get_all(
		doctypes.linked_account, filters={"status": ["in", ("Pending", "Needs Clarification")]}, pluck="name"
	):
		try:
			frappe.get_doc(doctypes.linked_account, name).update_from_gateway()
		except Exception:
			frappe.log_error(
				title=_("Could not sync linked account {0}").format(name),
				reference_doctype=doctypes.linked_account,
				reference_name=name,
			)
