import datetime

import frappe
import pytest
from payment_requests import (
	REASON_FIELDS,
	FakeIntegrationRequest,
	FakePaymentRequest,
	FakeReferenceDocument,
	FakeSettings,
)

from bwh_payments_core.engine import webhook
from bwh_payments_core.engine.checkout import get_return_url
from bwh_payments_core.engine.payment_request import GatewayPaymentRequestMixin
from bwh_payments_core.engine.refund import normalise_refund_status
from bwh_payments_core.models import PaymentResult, WebhookEvent

EXPIRED = PaymentResult(
	status="Expired", reason_code="phone_unreachable", gateway_code="1037", gateway_message="DS timeout"
)


@pytest.mark.parametrize(
	("gateway_status", "status"),
	[
		("succeeded", "Processed"),
		(" Processed ", "Processed"),
		("pending", "Pending"),
		("failed", "Failed"),
		("canceled", "Failed"),
		("cancelled", "Failed"),
		("who_knows", "Pending"),
		(None, "Processed"),
		("", "Processed"),
	],
)
def test_a_gateway_refund_status_is_normalised_to_ours(gateway_status, status):
	assert normalise_refund_status(gateway_status) == status


def test_the_return_url_goes_through_the_hosts_endpoint():
	assert (
		get_return_url("/api/method/shop.return", "GPR-1")
		== "https://shop.test/api/method/shop.return?request=GPR-1"
	)


def test_a_host_that_sets_no_return_endpoint_cannot_build_a_return_url():
	with pytest.raises(NotImplementedError):
		get_return_url(GatewayPaymentRequestMixin.return_endpoint, "GPR-1")


def test_the_webhook_job_is_queued_as_a_function_the_job_runner_can_call():
	frappe.queued_jobs.clear()

	webhook.enqueue_webhook("IR-1")

	assert frappe.queued_jobs[-1]["method"] is webhook.process_webhook
	assert frappe.queued_jobs[-1]["integration_request"] == "IR-1"
	assert frappe.queued_jobs[-1]["enqueue_after_commit"] is True


def test_the_fake_job_runner_refuses_a_dotted_path_outside_an_installed_app():
	with pytest.raises(frappe.AppNotInstalledError):
		frappe.enqueue("bwh_payments_core.engine.webhook.process_webhook")


def test_only_queued_webhooks_claim_request_id_for_deduplication():
	from bwh_payments_core.models import WebhookEvent

	frappe.integrations.utils.request_logs.clear()
	event = WebhookEvent(session_id="ws_1", status="Paid", event_id="evt_1")

	webhook.log_webhook("M-Pesa", status="Failed", event=event)
	webhook.log_webhook("M-Pesa", status="Queued", event=event, reference_docname="GPR-1")

	assert frappe.integrations.utils.request_logs[0]["request_id"] is None
	assert frappe.integrations.utils.request_logs[1]["request_id"] == "evt_1"


def test_status_details_are_written_only_when_the_doctype_has_the_fields():
	with_fields = FakePaymentRequest(FakeSettings(EXPIRED), fields=REASON_FIELDS)
	with_fields.sync_status()

	assert with_fields.status == "Expired"
	assert with_fields.status_reason_code == "phone_unreachable"
	assert with_fields.status_reason == "DS timeout"

	without_fields = FakePaymentRequest(FakeSettings(EXPIRED))
	without_fields.sync_status()

	assert without_fields.status == "Expired"
	assert not hasattr(without_fields, "status_reason_code")


def test_status_details_are_cleared_when_the_request_is_paid():
	payment_request = FakePaymentRequest(
		FakeSettings(PaymentResult(status="Paid", reason_code="processing")),
		fields=REASON_FIELDS,
		status_reason_code="processing",
		status_reason="The transaction is still under processing",
	)

	payment_request.sync_status()

	assert payment_request.status == "Paid"
	assert payment_request.status_reason_code is None
	assert payment_request.status_reason is None


def test_a_direct_failure_event_stores_its_reason():
	payment_request = FakePaymentRequest(FakeSettings(), fields=REASON_FIELDS)
	event = WebhookEvent(
		session_id="ws_CO_1", status="Expired", event_id="evt_1", reason_code="phone_unreachable"
	)

	webhook.apply_event_as_administrator(payment_request, event)

	assert payment_request.status == "Expired"
	assert payment_request.status_reason_code == "phone_unreachable"
	assert payment_request.settings.queries == 0


def test_a_paid_sync_event_retries_while_the_gateway_still_says_pending():
	payment_request = FakePaymentRequest(FakeSettings(PaymentResult(status="Pending")))
	log = FakeIntegrationRequest(
		WebhookEvent(session_id="ws_CO_1", status="Paid", sync_status=True, transaction_ref="SLK4H7ABCD")
	)

	with pytest.raises(frappe.RetryBackgroundJobError):
		webhook.process_webhook(log.name)

	assert log.status == "Failed"
	assert payment_request.status == "Pending"
	assert frappe.db.commits == 1


def test_a_paid_request_keeps_the_first_receipt_from_sync_events():
	settings = FakeSettings()
	payment_request = FakePaymentRequest(settings, status="Paid")

	for receipt in ("SLK4H7ABCD", "SLK4H7ZZZZ"):
		webhook.apply_event_as_administrator(
			payment_request,
			WebhookEvent(session_id="ws_CO_1", status="Paid", sync_status=True, transaction_ref=receipt),
		)

	assert payment_request.gateway_transaction_ref == "SLK4H7ABCD"
	assert payment_request.saves == ["Paid"]
	assert settings.queries == 0


def test_a_paid_request_stores_a_late_receipt_from_a_direct_event():
	payment_request = FakePaymentRequest(FakeSettings(), status="Paid")

	applied = payment_request.apply_webhook_status("Paid", "evt_2", "pi_123")

	assert applied is False
	assert payment_request.gateway_transaction_ref == "pi_123"


def test_a_paid_event_on_a_closed_request_is_recorded_without_changing_the_status():
	settings = FakeSettings(PaymentResult(status="Paid"), verify_late_payment=True)
	payment_request = FakePaymentRequest(settings, status="Expired")
	order = FakeReferenceDocument()
	log = FakeIntegrationRequest(
		WebhookEvent(session_id="ws_CO_1", status="Paid", sync_status=True, transaction_ref="SLK4H7ABCD")
	)

	webhook.process_webhook(log.name)

	assert payment_request.status == "Expired"
	assert payment_request.gateway_transaction_ref == "SLK4H7ABCD"
	assert order.calls == ["on_late_payment"]
	assert len(frappe.error_logs) == 1
	assert "GPR-1" in frappe.error_logs[0]["title"]
	assert log.status == "Failed"


def test_a_late_paid_event_is_ignored_when_the_gateway_says_not_paid():
	settings = FakeSettings(PaymentResult(status="Not Paid"), verify_late_payment=True)
	payment_request = FakePaymentRequest(settings, status="Expired")
	order = FakeReferenceDocument()
	log = FakeIntegrationRequest(WebhookEvent(session_id="ws_CO_1", status="Paid", sync_status=True))

	webhook.process_webhook(log.name)

	assert settings.queries == 1
	assert payment_request.gateway_transaction_ref is None
	assert order.calls == []
	assert frappe.error_logs == []
	assert log.status == "Completed"


def test_a_gateway_that_does_not_verify_late_payments_never_queries():
	settings = FakeSettings(PaymentResult(status="Paid"))
	payment_request = FakePaymentRequest(settings, status="Cancelled")

	webhook.apply_event_as_administrator(
		payment_request, WebhookEvent(session_id="ws_CO_1", status="Paid", transaction_ref="pi_123")
	)

	assert settings.queries == 0
	assert payment_request.gateway_transaction_ref is None
	assert payment_request.status == "Cancelled"


def make_overdue_request(seconds_old: int) -> FakePaymentRequest:
	settings = FakeSettings(PaymentResult(status="Pending"), pending_timeout_seconds=900)
	creation = datetime.datetime.now() - datetime.timedelta(seconds=seconds_old)
	return FakePaymentRequest(settings, fields=REASON_FIELDS, creation=creation)


def test_a_pending_request_expires_after_the_gateway_time_limit():
	payment_request = make_overdue_request(901)

	payment_request.sync_status()

	assert payment_request.status == "Expired"
	assert payment_request.status_reason_code == "unconfirmed"


def test_a_pending_request_within_the_time_limit_stays_pending():
	payment_request = make_overdue_request(60)

	payment_request.sync_status()

	assert payment_request.status == "Pending"
	assert payment_request.saves == []


def test_a_retried_paid_callback_stores_its_receipt_once_the_gateway_confirms():
	payment_request = make_overdue_request(901)
	log = FakeIntegrationRequest(
		WebhookEvent(session_id="ws_CO_1", status="Paid", sync_status=True, transaction_ref="SLK4H7ABCD")
	)
	with pytest.raises(frappe.RetryBackgroundJobError):
		webhook.process_webhook(log.name)
	assert (payment_request.status, payment_request.gateway_transaction_ref) == ("Pending", None)

	payment_request.settings.result = PaymentResult(status="Paid")
	webhook.process_webhook(log.name)
	assert payment_request.status == "Paid"
	assert payment_request.gateway_transaction_ref == "SLK4H7ABCD"


def test_a_retried_callback_adds_the_receipt_to_a_late_payment_a_poll_recorded():
	settings = FakeSettings(PaymentResult(status="Paid"), verify_late_payment=True)
	payment_request = FakePaymentRequest(settings, fields=REASON_FIELDS, status="Expired")
	order = FakeReferenceDocument()
	payment_request.record_late_payment()

	payment_request.record_late_payment("SLK4H7ABCD", retry_while_pending=True)

	assert payment_request.gateway_transaction_ref == "SLK4H7ABCD"
	assert order.calls == ["on_late_payment"]


def test_an_overdue_paid_callback_without_a_receipt_keeps_the_request_pending():
	payment_request = make_overdue_request(901)
	log = FakeIntegrationRequest(WebhookEvent(session_id="ws_CO_1", status="Paid", sync_status=True))

	with pytest.raises(frappe.RetryBackgroundJobError):
		webhook.process_webhook(log.name)

	assert payment_request.status == "Pending"
	assert log.status == "Failed"


def test_a_late_paid_callback_retries_while_the_query_still_says_pending():
	settings = FakeSettings(PaymentResult(status="Pending"), verify_late_payment=True)
	payment_request = FakePaymentRequest(settings, fields=REASON_FIELDS, status="Expired")
	order = FakeReferenceDocument()
	log = FakeIntegrationRequest(
		WebhookEvent(session_id="ws_CO_1", status="Paid", sync_status=True, transaction_ref="SLK4H7ABCD")
	)

	with pytest.raises(frappe.RetryBackgroundJobError):
		webhook.process_webhook(log.name)

	assert log.status == "Failed"
	assert payment_request.gateway_transaction_ref is None
	assert order.calls == []


def test_a_late_payment_found_by_a_poll_is_recorded_once():
	settings = FakeSettings(PaymentResult(status="Paid"), verify_late_payment=True)
	payment_request = FakePaymentRequest(
		settings, fields=REASON_FIELDS, status="Expired", status_reason_code="unconfirmed"
	)
	order = FakeReferenceDocument()

	payment_request.record_late_payment()
	payment_request.record_late_payment()

	assert payment_request.status == "Expired"
	assert payment_request.status_reason_code == "paid_late"
	assert order.calls == ["on_late_payment"]
	assert len(frappe.error_logs) == 1
	assert settings.queries == 1
