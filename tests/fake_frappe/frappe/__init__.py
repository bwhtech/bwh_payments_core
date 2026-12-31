import json
import secrets
from types import SimpleNamespace
from typing import ClassVar

in_test = True


class ValidationError(Exception):
	pass


class AppNotInstalledError(ValidationError):
	pass


class RetryBackgroundJobError(Exception):
	pass


class QueryDeadlockError(Exception):
	pass


class QueryTimeoutError(Exception):
	pass


class _dict(dict):
	def __getattr__(self, key):
		return self.get(key)

	def __setattr__(self, key, value):
		self[key] = value


installed_apps = ("frappe",)
queued_jobs = []
error_logs = []
message_log = []
inserted_docs = []
deferred_docs = []
# Documents that frappe.get_doc(doctype, name) returns, keyed by (doctype, name).
documents = {}

local = SimpleNamespace(lang="en", request_ip="127.0.0.1", session=_dict(user="Guest"))


def set_user(user):
	local.session.user = user


class FakeCache:
	def __init__(self):
		self.values = {}
		self.expiry = {}

	def get_value(self, key):
		return self.values.get(key)

	def set_value(self, key, value, expires_in_sec=None):
		self.values[key] = value
		self.expiry[key] = expires_in_sec

	def delete_value(self, key):
		self.values.pop(key, None)
		self.expiry.pop(key, None)


cache = FakeCache()


def get_all(doctype, filters=None, pluck=None, **kwargs):
	"""No rows; a test that needs a table patches this."""
	return []


class FakeDocument(_dict):
	def insert(self, ignore_permissions=False):
		inserted_docs.append(self)
		return self

	def deferred_insert(self):
		deferred_docs.append(self)


def get_doc(doctype, name=None):
	if isinstance(doctype, dict):
		return FakeDocument(doctype)
	return documents[(doctype, name)]


class FakeDatabase:
	currencies: ClassVar[set[str]] = {"AED", "BHD", "EUR", "INR", "JPY", "KES", "KWD", "QAR", "SAR", "USD"}
	commits = 0
	_disable_transaction_control = 0
	rollbacks: ClassVar[list] = []

	def commit(self):
		if not self._disable_transaction_control:
			self.commits += 1

	def savepoint(self, save_point):
		pass

	def rollback(self, save_point=None):
		self.rollbacks.append(save_point)

	def exists(self, doctype, name=None):
		if doctype == "Currency":
			return name in self.currencies
		raise NotImplementedError(f"The fake frappe has no {doctype} table")


db = FakeDatabase()


def _(message, *args, **kwargs):
	return message


def bold(text):
	return f"<strong>{text}</strong>"


def msgprint(message, title=None, raise_exception=False, indicator=None, **kwargs):
	message_log.append(message)
	if raise_exception:
		raise raise_exception(message)


def throw(message, exc=ValidationError, title=None, **kwargs):
	msgprint(message, title=title, raise_exception=exc)


def clear_last_message():
	if message_log:
		message_log.pop()


def log_error(title=None, message=None, reference_doctype=None, reference_name=None, *, defer_insert=False):
	error_logs.append({"title": title, "message": message, "defer_insert": defer_insert})


def as_json(obj, indent=1):
	return json.dumps(obj, indent=indent, default=str)


def generate_hash(txt=None, length=56):
	return secrets.token_hex((length + 1) // 2)[:length]


def parse_json(value):
	if isinstance(value, str):
		value = json.loads(value)
	if isinstance(value, dict):
		value = _dict(value)
	return value


def enqueue(method, **kwargs):
	# The real job runner resolves a string through get_attr, which refuses a library's dotted path.
	if isinstance(method, str) and method.split(".", 1)[0] not in installed_apps:
		raise AppNotInstalledError(f"App {method.split('.', 1)[0]} is not installed")
	queued_jobs.append({"method": method, **kwargs})
