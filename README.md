# bwh_payments_core

Payment gateway connectors (Stripe, Razorpay, Telr, Tabby, M-Pesa) and the payment engine for Frappe apps, as a plain Python package. A host app keeps the doctypes and whitelisted endpoints; this package holds the gateway code they call. It is not a Frappe app and is never installed on a site. Install it from PyPI: `pip install bwh-payments-core`.

## Public contract

Host apps can depend on the names in this section. A change to them is a breaking change.

### Gateway flags

Every gateway extends `bwh_payments_core.contract.PaymentGatewayBase`. These class attributes tell the host how to show the gateway:

| Attribute | Default | M-Pesa | Meaning |
|---|---|---|---|
| `collects_phone` | `False` | `True` | The checkout asks the shopper for the phone number that the gateway charges. |
| `receipt_label` | `None` | `"M-Pesa receipt"` | The name of `gateway_transaction_ref` for shoppers. With `None`, do not show the reference. |
| `verify_late_payment` | `False` | `True` | A status query never captures money. The engine can check a paid event that arrives after the request closed. |

`idempotent_refunds` (default `False`, `True` for Razorpay) means that the gateway accepts a key for each refund. The engine then keeps a refund without an answer Pending and sends it again with the same key, from `sync_refunds` or the refund webhook. `GatewayRefusedError` on the first send fails the refund. If the gateway refuses a resend, the first send may still have worked: the refund stays Pending with its `error` set, and the engine does not send it again. Check it on the gateway's dashboard. `GatewayRefundFailedError` (the gateway has the refund and it failed) always fails it. Run `update_pending_refunds()` on a schedule for requests with a Pending refund: a refund request that never reached the gateway sends no webhook.

`get_payment_result(session_id)` returns a `PaymentResult` (`status`, `reason_code`, `gateway_code`, `gateway_message`, `transaction_ref`). The default calls `get_payment_status` and sets only `status`. `sync_status` uses it. When the host's Gateway Payment Request has the fields `status_reason_code` and `status_reason`, the engine writes the reason to them and clears them when the request becomes Paid. `status_reason` holds the gateway's own text: do not show it to shoppers.

A paid webhook event for a request that is Not Paid, Cancelled or Expired calls `record_late_payment` when `verify_late_payment` is set. When the gateway confirms the payment, the engine stores the receipt, writes an Error Log, and runs `on_late_payment(payment_request)` on the reference document. The status does not change, and the webhook's Integration Request becomes Failed.

### Embedded checkout

A gateway with `supports_embedded_checkout` (Razorpay) can take the payment on the host's own page. The host's Gateway Payment Request needs the fields `checkout` ("Redirect" or "Embedded") and `checkout_options` (JSON). With `checkout` "Embedded", the request opens no redirect:

- `get_embedded_checkout()` gives the page an `EmbeddedCheckout` (`session_id`, `script_url`, `options`).
- `confirm_embedded_payment(payload)` checks what the script handed the page, applies the status, and returns it.

With any other gateway, the request falls back to a redirect and `checkout` becomes "Redirect".

### Optional request fields

The engine uses these fields of the host's Gateway Payment Request only when the doctype has them:

| Field | Use |
|---|---|
| `checkout`, `checkout_options` | Embedded checkout. |
| `description` | Shown at the checkout by gateways that can. |
| `payment_method` | How the payment was made, such as `upi` or `card_credit`. Only Razorpay reports it. |
| `status_reason_code`, `status_reason` | Why a payment did not complete. |

A payment event with `sync_status` also calls `update_pending_refunds()`, so a refund made on the gateway's dashboard is recorded.

### M-Pesa result codes

`bwh_payments_core.connectors.mpesa.results.get_mpesa_result(result_code, result_desc, *, is_callback)` returns `MpesaResult(status, reason_code, is_terminal, gateway_code, gateway_message)`. Codes are compared as text. `gateway_message` is Daraja's `ResultDesc`, cut to 255 characters. `MPESA_NO_DEBIT_REASONS` holds the reasons where Daraja confirms that no money left the shopper's account.

| ResultCode | Status | `reason_code` | No debit confirmed |
|---|---|---|---|
| 0 | Paid | none | n/a |
| 1 | Not Paid | `insufficient_funds` | yes |
| 2 | Not Paid | `amount_below_minimum` | yes |
| 3 | Not Paid | `amount_above_maximum` | yes |
| 4 | Not Paid | `daily_limit_exceeded` | yes |
| 8, 2028, SFC_IC0003 | Not Paid | `merchant_setup` (writes an Error Log) | no |
| 17 | Not Paid | `duplicate_request` | yes |
| 1001 | Not Paid | `subscriber_busy` | yes |
| 1019 | Expired | `expired` | yes |
| 1025 | Expired | `prompt_not_sent` | yes |
| 1032 | Cancelled | `cancelled_by_user` | yes |
| 1037 | Expired | `phone_unreachable` | yes |
| 1038 | Not Paid | `declined` | no |
| 2001 | Not Paid | `wrong_pin` | yes |
| 8006 | Not Paid | `account_locked` | yes |
| 4999, empty, query error 500.001.1001 | Pending | `processing` | n/a |
| any other code, from a query | Pending | `unknown_result` (one Error Log per code per day) | n/a |
| any other code, from a callback | Not Paid | `unknown_result` | no |
| still Pending 15 minutes after the request started | Expired | `unconfirmed` | no |

A failure callback applies its status directly. A paid callback still asks Daraja first. While Daraja does not confirm it, the webhook job fails and runs again.

### M-Pesa helpers and errors

In `bwh_payments_core.connectors.mpesa.gateway`:

- `normalize_mpesa_phone(phone)` returns `2547XXXXXXXX`, or None for a number that is not a Kenyan mobile number. `format_mpesa_phone(phone)` returns the same value or throws.
- `format_mpesa_phone_for_display(phone)` returns `0708 374 149`. `mask_mpesa_phone(phone)` returns `0708 ••• 149`.
- `get_credential_problem(consumer_key, consumer_secret)` finds keys copied from the wrong Daraja field, with no network call.
- `MpesaGateway.validate_mpesa_settings()` refuses settings that Daraja rejects. Call it from the host's `validate`. A passkey that is not 64 hex characters gives only a warning.
- `MpesaGateway.test_connection()` requests one OAuth token and returns `{"environment", "note"}`. When Safaricom refuses the keys, it tries once in the other Safaricom environment, to tell the merchant that the keys belong to the sandbox or to Production. It never sends an STK Push.

In `bwh_payments_core.connectors.mpesa.base`, each error has an `error_code`:

| Exception | `error_code` | When |
|---|---|---|
| `MpesaCredentialsError` | `credentials` | Safaricom refuses the Consumer Key and Consumer Secret. |
| `MpesaMerchantSetupError` | `merchant_setup` | Daraja refuses the STK Push with "Merchant does not exist" or "Wrong credentials". |
| `MpesaSubscriberBusyError` | `subscriber_busy` | Another M-Pesa prompt is open on the shopper's phone. |

`GatewayUnavailableError` (from `bwh_payments_core.connectors`) still means that a retry can work.

### Translations

This package has no translation files. Its user-facing strings go through `frappe._`, so the host app adds their translations.
