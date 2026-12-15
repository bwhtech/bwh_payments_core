# Changelog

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
