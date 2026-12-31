# Changelog

## 0.3.0

### Refunds

- A Razorpay refund that gets no answer (timeout, dropped connection, 408, 409, 429, 5xx or an unreadable 2xx) stays Pending and keeps its amount reserved. Before, it became Failed, and a second try could send the money again. `create_refund` returns this Pending refund and writes an Error Log. It does not raise.
- `sync_refunds` and the refund webhook send an unanswered refund again with the same `X-Refund-Idempotency` key (the Gateway Refund name). Hosts should run `update_pending_refunds` on a schedule, because a request that never reached Razorpay sends no webhook.
- Add the gateway flag `idempotent_refunds`. `refund_payment` of such a gateway also takes `idempotency_key` and `transaction_ref`. Only Razorpay sets it. Other gateways do not change.
- Add `GatewayRefusedError`. Only it fails a refund on a gateway with `idempotent_refunds`.
- A refund refused when it is sent again (for example a 401 after the API keys changed) stays Pending with its `error` set and is not sent again, because the first send may have worked. `GatewayRefundFailedError` still fails it.
- Razorpay calls time out after 30 seconds and raise `GatewayUnavailableError` when Razorpay does not answer.
- Webhook jobs do not commit while they apply an event, so the row locks hold until the end.
- The payment request row is always locked before the refund row, and pending refunds are read with a locking read. Two workers cannot settle the same refund twice.

- M-Pesa can refund a whole payment through a reversal, when the host adds `initiator_name` and `security_credential`. Without them it does not change.
- Add the gateway flag `refund_needs_request`: `refund_payment` then also takes `request`.
- A refund event with a signed `reference` finds its request by it, even before the refund's id is saved.

### Checkout

- Add embedded checkout for Razorpay: `EmbeddedCheckout`, `create_embedded_session`, `verify_embedded_payment`, and `confirm_embedded_payment`. It needs two new fields on the host's doctype (see the README).
- Add PayU. The host whitelists its two checkout endpoints.
- Add PayPal.
- Add Braintree, as the optional extra `braintree`. The host whitelists its two checkout endpoints.
- `create_session` of every gateway takes `description`. The engine passes it only when it is set.
- Add `get_payment_method`. The engine stores it when the host's doctype has `payment_method`.
- A webhook job that hits a database deadlock runs again. Before, the job failed, because the deadlock had already removed the savepoint it rolled back to.

### Split payments

- Add `SplitPaymentRequestMixin` and `GatewayLinkedAccountMixin`, for hosts that pay part of a payment to other merchants. PayU supports it. A host that does not use them does not change.

## 0.2.1

### M-Pesa

- Add `get_mpesa_result` and the result-code table in the README. ResultCode 4999 ("still processing") stays Pending. It no longer fails the payment.
- An unknown ResultCode from a status query stays Pending and writes one Error Log per code per day. From a callback, it gives Not Paid.
- A failure callback applies its status and reason directly. A paid callback that Daraja does not confirm yet makes the webhook job run again.
- Keep the M-Pesa receipt when a status poll settles the payment before the callback arrives.
- A request that is still Pending 15 minutes after it started expires with reason `unconfirmed` (gateway flag `pending_timeout_seconds`). A paid callback that Daraja does not confirm yet keeps it Pending while its job retries.
- A paid event on a closed request retries (`PaidNotConfirmedError`) while Daraja still says processing. `record_late_payment()` with no event records a payment a poll finds, once (reason `paid_late`), and a retried callback later adds its receipt.
- Phone numbers accept ASCII digits only.
- Add `normalize_mpesa_phone`, `format_mpesa_phone_for_display` and `mask_mpesa_phone`. Phone errors use new text.
- Add `MpesaCredentialsError`. HTTP 400, 401 and 403 from Daraja OAuth raise it, with the Safaricom environment in the message. Consumer keys are stripped.
- Add `MpesaGateway.test_connection()`, `get_credential_problem()` and `validate_mpesa_settings()`.
- Buy Goods without a Till Number now throws. It no longer sends the shortcode as the till. An unknown transaction type throws. An empty one still means Pay Bill.
- Classify STK Push rejections: "Merchant does not exist" and "Wrong credentials" raise `MpesaMerchantSetupError`, and "Unable to lock subscriber" raises `MpesaSubscriberBusyError`.
- Cache the OAuth token per environment and key pair. When Daraja refuses a cached token (404.001.03), request a new one and send the call again once.
- Integration Request logs no longer commit in the middle of a request. Failed logs use `deferred_insert`, so they stay after a rollback. Logs record the operation, the environment, the HTTP status and the Daraja error code. A pending status query writes no log.
- `StubMpesaClient` adds `processing()`, `accepted_credentials` and `token_requests`, and raises the same push errors as Daraja.

### Engine and contract

- Add `PaymentResult` and `PaymentGatewayBase.get_payment_result()`. `sync_status` writes `status_reason_code` and `status_reason` when the host doctype has them.
- Add the gateway flags `collects_phone`, `receipt_label` and `verify_late_payment`.
- Add `record_late_payment`: a paid event on a closed request stores the receipt, writes an Error Log and calls `on_late_payment` on the reference document. The status does not change.
- `WebhookEvent` carries `reason_code`, `gateway_code` and `gateway_message`.
- Webhook jobs are queued after the transaction commits.
