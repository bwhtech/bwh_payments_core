# bwh_payments_core

Payment gateway connectors (Stripe, Razorpay, PayU, PayPal, Braintree, Telr, Tabby, M-Pesa) and the payment engine for Frappe apps, as a plain Python package. A host app keeps the doctypes and whitelisted endpoints; this package holds the gateway code they call. It is not a Frappe app and is never installed on a site. Install it from PyPI: `pip install bwh-payments-core`.

## Public contract

Host apps can depend on the names in this section. A change to them is a breaking change.

### Gateway flags

Every gateway extends `bwh_payments_core.contract.PaymentGatewayBase`. These class attributes tell the host how to show the gateway:

| Attribute | Default | M-Pesa | Meaning |
|---|---|---|---|
| `collects_phone` | `False` | `True` | The checkout asks the shopper for the phone number that the gateway charges. |
| `receipt_label` | `None` | `"M-Pesa receipt"` | The name of `gateway_transaction_ref` for shoppers. With `None`, do not show the reference. |
| `verify_late_payment` | `False` | `True` | A status query never captures money. The engine can check a paid event that arrives after the request closed. |

`idempotent_refunds` (default `False`, `True` for Razorpay and PayU) means that the gateway accepts a key for each refund. The engine then keeps a refund without an answer Pending and sends it again with the same key, from `sync_refunds` or the refund webhook. `GatewayRefusedError` on the first send fails the refund. If the gateway refuses a resend, the first send may still have worked: the refund stays Pending with its `error` set, and the engine does not send it again. Check it on the gateway's dashboard. `GatewayRefundFailedError` (the gateway has the refund and it failed) always fails it. Run `update_pending_refunds()` on a schedule for requests with a Pending refund: a refund request that never reached the gateway sends no webhook.

`get_payment_result(session_id)` returns a `PaymentResult` (`status`, `reason_code`, `gateway_code`, `gateway_message`, `transaction_ref`). The default calls `get_payment_status` and sets only `status`. `sync_status` uses it. When the host's Gateway Payment Request has the fields `status_reason_code` and `status_reason`, the engine writes the reason to them and clears them when the request becomes Paid. `status_reason` holds the gateway's own text: do not show it to shoppers.

A paid webhook event for a request that is Not Paid, Cancelled or Expired calls `record_late_payment` when `verify_late_payment` is set. When the gateway confirms the payment, the engine stores the receipt, writes an Error Log, and runs `on_late_payment(payment_request)` on the reference document. The status does not change, and the webhook's Integration Request becomes Failed.

### Embedded checkout

A gateway with `supports_embedded_checkout` (Razorpay) can take the payment on the host's own page. The host's Gateway Payment Request needs the fields `checkout` ("Redirect" or "Embedded") and `checkout_options` (JSON). With `checkout` "Embedded", the request opens no redirect:

- `get_embedded_checkout()` gives the page an `EmbeddedCheckout` (`session_id`, `script_url`, `options`).
- `confirm_embedded_payment(payload)` checks what the script handed the page, applies the status, and returns it.

With any other gateway, the request falls back to a redirect and `checkout` becomes "Redirect".

### PayU

PayU's checkout is a form that the browser posts, so the host serves two guest endpoints. Set `checkout_endpoint` on the PayU settings controller to the module that holds them, as `/api/method/<path>`, and whitelist these functions of `bwh_payments_core.connectors.payu.gateway` there, each with a rate limit:

- `start_checkout(request)`: GET.
- `return_from_payu(request, outcome)`: GET and POST.

### Braintree

Install the extra: `pip install "bwh-payments-core[braintree]"`. Braintree has no hosted payment page, so this package renders one. Set `checkout_endpoint` on the Braintree settings controller, as for PayU, and whitelist these functions of `bwh_payments_core.connectors.braintree.gateway` there for guests, each with a rate limit:

- `start_checkout(session)`: GET.
- `pay(session, nonce)`: POST. It charges the card, so use a strict limit.

Call `validate_braintree_settings(enabled)` from the host's `validate`. The `merchant_accounts` table has one row per currency, with `currency` and `merchant_account_id`. A session is locked with a MariaDB named lock, so Braintree does not work on PostgreSQL.

### Split payments

A split payment pays part of the money to other merchants (payees) and keeps the rest for the platform. Only PayU supports it, in INR, with `enable_splits` on.

A host that offers splits:

1. Lists `SplitPaymentRequestMixin` **before** `Document`: `class GatewayPaymentRequest(SplitPaymentRequestMixin, Document)`. The other order raises `TypeError`, because a stale save could then undo a split that was already paid out.
2. Adds a `splits` table to Gateway Payment Request. Its rows (`Doctypes.payment_split`) have `linked_account`, `account_id` (fetched from the linked account), `amount`, `hold_days`, `hold_until`, `transfer_id`, `status`, and `gateway_status`.
3. Adds a `split_refunds` field to Gateway Refund.
4. Adds a doctype for payees (`Doctypes.linked_account`) that uses `GatewayLinkedAccountMixin`.
5. Runs `engine.splits.sync_splits()` and `engine.linked_account.sync_linked_accounts()` every hour.

`submit_linked_account(gateway, ref_doctype, ref_docname, details)` onboards a payee. The details, which include the PAN and the bank account, go only to the gateway. They are not stored or logged.

A split is Pending until the gateway confirms it, Held until `hold_until`, and then Settled. A payment with a Settled split cannot be refunded: `create_refund` raises `SplitAlreadySettledError`. The engine emails the System Managers when a split fails, waits for an inactive payee, or needs a person to check it.

These locks use MariaDB named locks, so splits do not work on PostgreSQL.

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

### M-Pesa refunds

M-Pesa refunds are off until the host's Single has the fields `initiator_name` and `security_credential` (Password) and both are filled in. They are listed in `optional_credential_fields`. A refund then reverses the whole payment. Daraja cannot reverse part of one, and it needs the receipt from the paid callback.

The refund stays Pending until Safaricom posts the result to `callback_url`. Daraja has no status call for a reversal. When the result never arrives, check the reversal in the M-PESA Org Portal and settle the refund with `apply_gateway_status("processed")` or `apply_gateway_status("failed")`.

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
