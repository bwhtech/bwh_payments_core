from abc import ABC, abstractmethod

from bwh_payments_core.models import (
	CheckoutSession,
	EmbeddedCheckout,
	LinkedAccountDetails,
	LinkedAccountState,
	PaymentResult,
	RefundResult,
	SplitTransfer,
	WebhookEvent,
)


class PaymentGatewayBase(ABC):
	"""Contract for every `<Gateway> Gateway Settings` Single. Amounts are in major units (12.34)."""

	label: str | None = None
	# Fieldnames the host's Single must define; secrets among them are Password fields.
	credential_fields: tuple[str, ...] = ()
	# Fieldnames the host may leave out; the feature that needs them is then off.
	optional_credential_fields: tuple[str, ...] = ()
	logo: str | None = None
	logo_dark: str | None = None
	# SVG file names shipped with this package (see `bwh_payments_core.logos`); the host decides the served path.
	logo_file: str | None = None
	logo_dark_file: str | None = None
	# One line for a merchant choosing a gateway, and where they find its credentials.
	description: str | None = None
	docs_url: str | None = None
	# The checkout link stays payable after the shopper leaves it, so a caller can send them back to it.
	reusable_checkout: bool = False
	# The checkout asks the shopper for a phone number, which the gateway charges.
	collects_phone: bool = False
	# What the shopper calls the gateway's transaction id, such as "M-Pesa receipt"; None keeps it hidden.
	receipt_label: str | None = None
	# A status query never captures money, so a paid event on a closed request can be checked safely.
	verify_late_payment: bool = False
	# A request still Pending this long after it started expires; None waits for the gateway.
	pending_timeout_seconds: int | None = None
	# The gateway can check out inside the caller's page: see `create_embedded_session`.
	supports_embedded_checkout: bool = False
	# `refund_payment` also takes `idempotency_key` (the same key always names the same refund) and
	# `transaction_ref` (the settled payment's id, when known). Only `GatewayRefusedError` fails such a
	# refund: after any other error the gateway may have made it, so it stays Pending and is sent again.
	# A refused resend is held as Pending; only `GatewayRefundFailedError` fails it.
	idempotent_refunds: bool = False
	# `refund_payment` also takes `request`, the Gateway Payment Request it refunds.
	refund_needs_request: bool = False

	@abstractmethod
	def create_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		return_url: str | None = None,
		description: str | None = None,
	) -> CheckoutSession:
		"""With `return_url`, every way back from the checkout (paid, failed, cancelled) goes there.

		`description` is shown at the checkout by gateways that can.
		"""

	@abstractmethod
	def get_payment_status(self, session_id: str) -> str:
		"""Return a Gateway Payment Request `status` value."""

	def get_payment_result(self, session_id: str) -> PaymentResult:
		"""The status with the gateway's reason when it gives one."""
		return PaymentResult(status=self.get_payment_status(session_id))

	@abstractmethod
	def refund_payment(self, session_id: str, amount: float, currency: str | None = None) -> RefundResult:
		"""See `idempotent_refunds` for the two extra keywords. A gateway with `split_currencies` also takes
		`split_refunds` (`list[SplitRefund]`), passed only for a payment with splits.
		"""

	@abstractmethod
	def handle_webhook(self, payload: bytes, headers: dict) -> WebhookEvent | None:
		"""Verify the signature, then return the event, or None to ignore the delivery."""

	def create_embedded_session(
		self,
		amount: float,
		currency: str,
		reference: str | None = None,
		customer: dict | None = None,
		description: str | None = None,
	) -> EmbeddedCheckout:
		"""Only called when `supports_embedded_checkout` is set."""
		raise NotImplementedError

	def verify_embedded_payment(self, session_id: str, payload: dict) -> str:
		"""Check what the browser script handed the page, then return a Gateway Payment Request `status`.

		Raise `frappe.ValidationError` when the payload is not the gateway's own.
		"""
		raise NotImplementedError

	def cancel_session(self, session_id: str) -> bool:
		return False

	def supported_currencies(self) -> tuple[str, ...] | None:
		"""ISO codes this gateway can charge in, or None for any currency the site has."""
		return None

	def get_refund_status(self, session_id: str, refund_id: str) -> RefundResult | None:
		"""What the gateway now says about a refund, or None when it cannot be asked."""
		return None

	def list_refunds(self, session_id: str) -> list[RefundResult] | None:
		"""Every refund the gateway holds for the payment, or None when it cannot list them."""
		return None

	def get_transaction_ref(self, session_id: str) -> str | None:
		"""The gateway's id for the settled payment, or None when it cannot say."""
		return None

	def get_payment_method(self, session_id: str, transaction_ref: str | None = None) -> str | None:
		"""How the settled payment was made, such as `upi` or `card_credit`, or None when it cannot say."""
		return None

	def split_currencies(self) -> tuple[str, ...]:
		"""Currencies this gateway can split a payment in. Empty means no split support."""
		return ()

	def get_split_transfers(self, request) -> list[SplitTransfer]:
		"""The gateway's view of the request's splits."""
		return []

	def release_split(self, request, split) -> SplitTransfer:
		"""Pay out a Held split once its hold ends."""
		raise NotImplementedError

	def submit_linked_account(self, account, details: LinkedAccountDetails) -> None:
		"""Create or update the payee at the gateway, committing each id it returns at once."""
		raise NotImplementedError

	def get_linked_account_state(self, account) -> LinkedAccountState | None:
		"""The payee's onboarding state, or None when the gateway cannot say, so the status stays."""
		return None

	def get_gateway_name(self) -> str:
		return self.__class__.__name__
