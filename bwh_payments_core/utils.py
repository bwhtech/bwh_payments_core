import re
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import frappe
from frappe import _

LANGUAGE_SEGMENT = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")


def get_localised_url(url: str) -> str:
	language = frappe.local.lang
	if not (url and language):
		return url

	parts = urlsplit(url)
	segments = parts.path.split("/")
	if len(segments) < 2 or not LANGUAGE_SEGMENT.match(segments[1]) or segments[1] == language:
		return url

	segments[1] = language
	return urlunsplit((parts.scheme, parts.netloc, "/".join(segments), parts.query, parts.fragment))


def add_reference_id(url: str, reference: str | None) -> str:
	"""Localise a return URL and append `reference_id`, which storefronts read to find the request."""
	parts = urlsplit(get_localised_url(url))
	query = [*parse_qsl(parts.query), ("reference_id", reference or "")]
	return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


@contextmanager
def run_as_administrator():
	session = frappe._dict(frappe.local.session)
	try:
		frappe.set_user("Administrator")
		yield
	finally:
		frappe.set_user(session.user)
		# Restore the whole session in place: set_user overwrites the sid, which the request saves back.
		frappe.local.session.update(session)


@contextmanager
def without_commits():
	"""Turn commits into no-ops, such as the one `create_request_log` makes after a gateway call.

	Rollback is a no-op inside it too, except to a savepoint.
	"""
	frappe.db._disable_transaction_control += 1
	try:
		yield
	finally:
		frappe.db._disable_transaction_control -= 1


def reload_for_update(doc):
	"""Lock the row and load what is committed now.

	A plain reload keeps this transaction's REPEATABLE READ snapshot, which can predate the lock.
	"""
	for_update = doc.flags.for_update
	doc.flags.for_update = True
	try:
		doc.reload()
	finally:
		doc.flags.for_update = for_update


def is_local_path(url: str | None) -> bool:
	# Browsers read //host and /\host as another site.
	if not url or not url.startswith("/") or url.startswith(("//", "/\\")):
		return False
	parts = urlsplit(url)
	return not (parts.scheme or parts.netloc)


def supports_currency(settings, currency: str) -> bool:
	supported = settings.supported_currencies()
	return supported is None or currency.strip().upper() in supported


def acquire_named_lock(name: str, timeout: int):
	"""A MariaDB named lock: unlike a row lock it survives the commits `create_request_log` makes."""
	if not frappe.db.sql("SELECT GET_LOCK(%s, %s)", (name, timeout))[0][0]:
		frappe.throw(_("Another payment attempt for this order is in progress. Please wait and retry."))


def release_named_lock(name: str):
	frappe.db.sql("SELECT RELEASE_LOCK(%s)", (name,))


@contextmanager
def named_lock(name: str, timeout: int = 30):
	acquire_named_lock(name, timeout)
	try:
		yield
	finally:
		release_named_lock(name)


@contextmanager
def fresh_named_lock(name: str, timeout: int = 30):
	"""A named lock whose reads see everything committed before it was taken.

	At REPEATABLE READ a transaction keeps the snapshot of its first read, which can predate another
	session's work under the same lock. The commit on entry starts a fresh one; the commit on success keeps
	the work done under the lock before it is released.
	"""
	with named_lock(name, timeout):
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		yield
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
