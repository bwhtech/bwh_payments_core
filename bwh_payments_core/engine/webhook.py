import frappe
from frappe import _
from frappe.integrations.utils import create_request_log

from bwh_payments_core.connectors import GatewayUnavailableError, PaidNotConfirmedError
from bwh_payments_core.engine import DEFAULT_DOCTYPES, Doctypes
from bwh_payments_core.engine.payment_request import CLOSED_STATUSES
from bwh_payments_core.models import PaymentResult, WebhookEvent
from bwh_payments_core.utils import run_as_administrator, without_commits

WEBHOOK_ACCEPTED = {"status": "ok"}
WEBHOOK_SAVEPOINT = "bwh_payments_webhook"


def handle(doctypes: Doctypes = DEFAULT_DOCTYPES):
	gateway = frappe.request.args.get("gateway")
	if not gateway:
		return reject()

	profile = frappe.db.get_value(
		doctypes.profile, gateway, ["name", "enabled", "gateway_settings"], as_dict=True
	)
	if not profile or not profile.enabled:
		return reject()

	try:
		event = frappe.get_single(profile.gateway_settings).handle_webhook(
			frappe.request.get_data(), dict(frappe.request.headers)
		)
		# Inside the try: an unparseable verified event is still a 400, so the gateway retries.
		event = WebhookEvent.model_validate(event) if event else None
	except Exception:
		# Never log the payload: it can carry cardholder data.
		frappe.log_error(title=f"{gateway} webhook verification failed")
		log_webhook(gateway, status="Failed", doctypes=doctypes)
		return reject()

	if not event:
		log_webhook(gateway, status="Completed", doctypes=doctypes)
		return WEBHOOK_ACCEPTED

	request_name = find_payment_request(event, doctypes)
	if event.reference and request_name != event.reference:
		frappe.log_error(
			title=f"{gateway} webhook reference mismatch",
			message=f"Webhook reference: {event.reference}, matched request: {request_name}",
		)
		log_webhook(gateway, event=event, status="Failed", doctypes=doctypes)
		return reject()
	if not request_name:
		log_webhook(gateway, event=event, status="Failed", doctypes=doctypes)
		return WEBHOOK_ACCEPTED

	payment_request = frappe.get_doc(doctypes.payment_request, request_name)
	if payment_request.gateway != gateway:
		frappe.log_error(
			title=f"{gateway} webhook gateway mismatch",
			message=f"URL gateway: {gateway}, request gateway: {payment_request.gateway}",
		)
		log_webhook(gateway, event=event, status="Failed", doctypes=doctypes)
		return reject()

	# The gateway resends until it gets a 2xx, so a redelivery must not queue the event twice.
	if event.event_id and frappe.db.exists(
		"Integration Request",
		{
			"integration_request_service": f"{gateway} Webhook",
			"request_id": event.event_id,
			"status": ["in", ["Queued", "Completed"]],
		},
	):
		return WEBHOOK_ACCEPTED

	log = log_webhook(
		gateway,
		event=event,
		status="Queued",
		reference_docname=request_name,
		doctypes=doctypes,
	)
	enqueue_webhook(log.name)
	return WEBHOOK_ACCEPTED


def find_payment_request(event: WebhookEvent, doctypes: Doctypes = DEFAULT_DOCTYPES) -> str | None:
	if not event.refund_id:
		return frappe.db.get_value(doctypes.payment_request, {"order_ref": event.session_id}, "name")

	if request_name := frappe.db.get_value(
		doctypes.refund, {"refund_id": event.refund_id}, "payment_request"
	):
		return request_name
	# A refund raised in the gateway's dashboard is only known by the payment it refunds.
	if event.transaction_ref:
		return frappe.db.get_value(
			doctypes.payment_request, {"gateway_transaction_ref": event.transaction_ref}, "name"
		)
	# Signed by us, so it finds the request even before the refund's id is saved.
	if event.reference:
		return frappe.db.get_value(doctypes.payment_request, event.reference, "name")
	return None


def enqueue_webhook(integration_request: str):
	frappe.enqueue(
		# The function, not its dotted path: frappe.get_attr refuses a path outside an installed app.
		process_webhook,
		queue="short",
		integration_request=integration_request,
		now=frappe.in_test,
		# Queued only after commit, so the job never reads a log the request has not saved yet.
		enqueue_after_commit=True,
	)


def process_webhook(integration_request: str):
	log = frappe.get_doc("Integration Request", integration_request)
	event = WebhookEvent.model_validate(frappe.parse_json(log.data))

	frappe.db.savepoint(WEBHOOK_SAVEPOINT)
	try:
		# Live clients commit as they log each call, which would drop the savepoint and the row locks.
		with without_commits():
			payment_request = frappe.get_doc(log.reference_doctype, log.reference_docname)
			apply_event_as_administrator(payment_request, event)
	except frappe.QueryDeadlockError as error:
		# The database rolled the whole transaction back, savepoint included.
		raise frappe.RetryBackgroundJobError from error
	except frappe.QueryTimeoutError as error:
		frappe.db.rollback(save_point=WEBHOOK_SAVEPOINT)
		# Frappe's job runner retries only RetryBackgroundJobError, not the DB errors it wraps.
		raise frappe.RetryBackgroundJobError from error
	except (GatewayUnavailableError, frappe.RetryBackgroundJobError) as error:
		frappe.db.rollback(save_point=WEBHOOK_SAVEPOINT)
		# Failed and committed first, so it stays retryable by hand once Frappe's own retries run out.
		log.handle_failure({"error": repr(error)})
		frappe.db.commit()  # nosemgrep
		raise frappe.RetryBackgroundJobError from error
	except Exception as error:
		frappe.db.rollback(save_point=WEBHOOK_SAVEPOINT)
		frappe.log_error(title=f"{log.integration_request_service} could not be applied")
		log.handle_failure({"error": repr(error)})
		return

	if payment_request.flags.late_payment:
		# Failed, so the log list shows it; the receipt and the Error Log stay.
		log.handle_failure({"error": "Paid after the request closed"})
		return
	log.db_set("status", "Completed")


def retry_webhook(integration_request: str, doctypes: Doctypes = DEFAULT_DOCTYPES) -> None:
	frappe.only_for("System Manager")

	log = frappe.get_doc("Integration Request", integration_request)
	if log.reference_doctype != doctypes.payment_request or log.status not in ("Queued", "Failed"):
		frappe.throw(_("Only a queued or failed payment webhook can be retried"))

	log.db_set("status", "Queued")
	enqueue_webhook(log.name)


def apply_event_as_administrator(payment_request, event: WebhookEvent):
	with run_as_administrator():
		if event.refund_id:
			apply_refund_event(payment_request, event)
		else:
			apply_payment_event(payment_request, event)


def apply_payment_event(payment_request, event: WebhookEvent):
	if event.sync_status:
		if event.transaction_ref:
			payment_request.flags.webhook_transaction_ref = event.transaction_ref
		payment_request.flags.paid_callback = event.status == "Paid"
		payment_request.sync_status()
		if event.status == "Paid" and payment_request.status == "Pending":
			# The gateway's own query does not say paid yet, so the job runs again later.
			# Each retry applies the receipt again; once retries run out, the Failed log keeps it.
			raise PaidNotConfirmedError(
				_("{0} is still processing this payment").format(payment_request.gateway)
			)
	else:
		payment_request.apply_webhook_status(
			event.status,
			event.event_id,
			event.transaction_ref,
			details=PaymentResult(
				status=event.status,
				reason_code=event.reason_code,
				gateway_code=event.gateway_code,
				gateway_message=event.gateway_message,
				transaction_ref=event.transaction_ref,
			),
		)

	if event.status == "Paid" and payment_request.status in CLOSED_STATUSES:
		payment_request.record_late_payment(event.transaction_ref, retry_while_pending=True)
	if event.sync_status:
		# The event may be about a refund, including one made at the gateway itself.
		payment_request.update_pending_refunds()


def apply_refund_event(payment_request, event: WebhookEvent):
	# The event may be the answer one of our refunds never got; sending it again with its key recovers it.
	payment_request.resend_unanswered_refunds()
	payment_request.lock_row()
	refund = payment_request.find_refund(event.refund_id)
	if not refund and payment_request.has_unanswered_refunds():
		# May be one of our refunds still awaiting its id; recording it as external would count it twice.
		raise frappe.RetryBackgroundJobError
	refund = refund or payment_request.record_external_refund(event.refund_id, event.refund_amount)
	refund.apply_gateway_status(event.status, event.event_id)


def reject() -> dict:
	# Cleared so a verifier's frappe.throw does not leak through _server_messages.
	frappe.local.message_log = []
	frappe.local.response["http_status_code"] = 400
	return {"status": "error", "message": _("Webhook could not be verified")}


def log_webhook(
	gateway: str,
	status: str,
	event: WebhookEvent | None = None,
	reference_docname: str | None = None,
	doctypes: Doctypes = DEFAULT_DOCTYPES,
):
	# The parsed event only: ids, statuses and amounts, never the delivered payload.
	data = {"gateway": gateway, **(event.model_dump(exclude_none=True) if event else {})}
	return create_request_log(
		data,
		service_name=f"{gateway} Webhook",
		status=status,
		reference_doctype=doctypes.payment_request,
		reference_docname=reference_docname,
		# Only queued deliveries claim request_id, so a failed or rejected attempt cannot poison dedup.
		request_id=event.event_id if event and status == "Queued" else None,
	)
