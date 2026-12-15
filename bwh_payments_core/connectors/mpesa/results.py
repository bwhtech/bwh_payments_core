from typing import NamedTuple

import frappe
from frappe import _
from frappe.utils.data import cstr

# Daraja's "still processing" ResultCode; an empty ResultCode means the same.
MPESA_PENDING_RESULT_CODES = ("", "4999")
GATEWAY_MESSAGE_LIMIT = 255
UNKNOWN_CODE_LOG_SECONDS = 86400

# Daraja STK Push / Query ResultCode -> (status, reason_code). The README lists it as the public contract.
MPESA_RESULT_TABLE: dict[str, tuple[str, str | None]] = {
	"0": ("Paid", None),
	"1": ("Not Paid", "insufficient_funds"),
	"2": ("Not Paid", "amount_below_minimum"),
	"3": ("Not Paid", "amount_above_maximum"),
	"4": ("Not Paid", "daily_limit_exceeded"),
	"8": ("Not Paid", "merchant_setup"),
	"17": ("Not Paid", "duplicate_request"),
	"1001": ("Not Paid", "subscriber_busy"),
	"1019": ("Expired", "expired"),
	"1025": ("Expired", "prompt_not_sent"),
	"1032": ("Cancelled", "cancelled_by_user"),
	"1037": ("Expired", "phone_unreachable"),
	"1038": ("Not Paid", "declined"),
	"2001": ("Not Paid", "wrong_pin"),
	"2028": ("Not Paid", "merchant_setup"),
	"SFC_IC0003": ("Not Paid", "merchant_setup"),
	"8006": ("Not Paid", "account_locked"),
	"4999": ("Pending", "processing"),
}
MPESA_RESULT_STATUS_MAP = {code: status for code, (status, _reason) in MPESA_RESULT_TABLE.items()}
# Reasons where Daraja confirms that no money left the shopper's account.
MPESA_NO_DEBIT_REASONS = frozenset(
	{
		"insufficient_funds",
		"amount_below_minimum",
		"amount_above_maximum",
		"daily_limit_exceeded",
		"duplicate_request",
		"subscriber_busy",
		"expired",
		"prompt_not_sent",
		"cancelled_by_user",
		"phone_unreachable",
		"wrong_pin",
		"account_locked",
	}
)


class MpesaResult(NamedTuple):
	status: str
	reason_code: str | None
	is_terminal: bool
	gateway_code: str | None
	gateway_message: str | None


def get_mpesa_result(
	result_code: int | str | None, result_desc: str | None, *, is_callback: bool
) -> MpesaResult:
	"""Read a Daraja ResultCode. An unknown code stays Pending from a query and fails from a callback."""
	code = cstr(result_code).strip()
	message = cstr(result_desc).strip()[:GATEWAY_MESSAGE_LIMIT] or None
	if code in MPESA_PENDING_RESULT_CODES:
		return MpesaResult("Pending", "processing", False, code or None, message)

	status, reason_code = MPESA_RESULT_TABLE.get(code, (None, "unknown_result"))
	if status is None:
		status = "Not Paid" if is_callback else "Pending"
	if reason_code == "merchant_setup" or (reason_code == "unknown_result" and not is_callback):
		log_result_code_once(code, message)
	return MpesaResult(status, reason_code, status != "Pending", code, message)


def log_result_code_once(code: str, message: str | None):
	"""One Error Log per code per day, so a busy store does not fill the log."""
	cache_key = f"bwh_payments:mpesa_unknown_code:{code}"
	if frappe.cache.get_value(cache_key):
		return
	frappe.cache.set_value(cache_key, 1, expires_in_sec=UNKNOWN_CODE_LOG_SECONDS)
	frappe.log_error(
		title=_("M-Pesa returned result code {0}").format(code),
		message=f"ResultCode: {code}\nResultDesc: {message or ''}",
		# Deferred: a webhook retry rolls back its savepoint, but the cache key above stays set.
		defer_insert=True,
	)
