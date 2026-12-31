from dataclasses import dataclass


@dataclass(frozen=True)
class Doctypes:
	payment_request: str = "Gateway Payment Request"
	refund: str = "Gateway Refund"
	profile: str = "Payment Gateway Profile"
	linked_account: str = "Gateway Linked Account"
	payment_split: str = "Gateway Payment Split"


DEFAULT_DOCTYPES = Doctypes()
