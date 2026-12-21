from __future__ import annotations

from email.headerregistry import Address
import re


_LOCAL_ATOM = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+")


def normalize_mailbox_address(value: str) -> str:
    """Validate and canonicalize one plain ASCII mailbox addr-spec."""
    if not isinstance(value, str) or len(value) > 254 or any(ord(character) < 33 for character in value):
        raise ValueError("Invalid email address.")
    try:
        address = Address(addr_spec=value)
        local = address.username
        domain = address.domain.encode("idna").decode("ascii").casefold()
    except (TypeError, UnicodeError, ValueError) as exc:
        raise ValueError("Invalid email address.") from exc
    labels = domain.split(".")
    if (
        not local
        or len(local) > 64
        or _LOCAL_ATOM.fullmatch(local) is None
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or len(domain) > 253
        or len(labels) < 2
        or any(
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            or re.fullmatch(r"[a-z0-9-]+", label) is None
            for label in labels
        )
    ):
        raise ValueError("Invalid email address.")
    return f"{local.casefold()}@{domain}"
