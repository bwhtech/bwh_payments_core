import frappe
import frappe.integrations.utils
import pytest


@pytest.fixture(autouse=True)
def reset_fake_frappe():
	"""Each test starts with an empty cache, no logs and no stored documents."""
	frappe.cache.values.clear()
	frappe.cache.expiry.clear()
	for records in (
		frappe.error_logs,
		frappe.message_log,
		frappe.inserted_docs,
		frappe.deferred_docs,
		frappe.queued_jobs,
		frappe.integrations.utils.request_logs,
	):
		records.clear()
	frappe.documents.clear()
	frappe.db.commits = 0
	frappe.local.session = frappe._dict(user="Guest")
