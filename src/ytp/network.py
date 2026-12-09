"""Explicit certificate trust selection and bounded TLS failure guidance."""

from __future__ import annotations

import re

_CERTIFICATE_ERROR = re.compile(
    r"certificate_verify_failed|certificate verify failed|certificate verification failed|"
    r"certificateverifyerror|ssl certificate problem|invalid peer certificate",
    re.IGNORECASE,
)


def system_certificate_args(enabled: bool) -> tuple[str, ...]:
    """Use yt-dlp's verified default certificate paths instead of certifi."""
    return ("--compat-options", "no-certifi") if enabled else ()


def is_certificate_error(message: str) -> bool:
    return _CERTIFICATE_ERROR.search(message) is not None


def certificate_diagnostic(
    message: str, *, system_certs: bool, display_limit: int | None = None
) -> str:
    """Retain the observed cause; never imply that changing trust always fixes it."""
    match = _CERTIFICATE_ERROR.search(message)
    if display_limit is not None:
        display_limit = max(0, display_limit)
    if match is None:
        if display_limit is None:
            return message
        return message[-display_limit:] if display_limit else ""
    if system_certs:
        hint = (
            "System certificate trust is selected. Check the certificate's validity and "
            "hostname, and the system trust or SSL_CERT_FILE/SSL_CERT_DIR configuration."
        )
    else:
        hint = (
            "If the issuing CA is trusted by your system, retry with --system-certs or set "
            "[network] system_certs = true in the YTP configuration. Otherwise check the "
            "certificate's validity, hostname, and trust configuration."
        )
    suffix = f"\n{hint} Certificate and hostname verification remain enabled."
    if display_limit is None or len(message) + len(suffix) <= display_limit:
        return message + suffix

    budget = max(0, display_limit - len(suffix))
    tail = message[-budget:] if budget else ""
    # Select context around the match, not the start of its potentially huge
    # line. The retained buffer can contain long prefixes and later noise.
    line_start = message.rfind("\n", 0, match.start()) + 1
    line_end = message.find("\n", match.end())
    if line_end == -1:
        line_end = len(message)
    start = max(line_start, match.start() - 80)
    end = min(line_end, match.end() + 512)
    if start < len(message) - budget:
        excerpt = message[start:end][:budget]
        remaining = budget - len(excerpt) - len("\n...\n")
        tail = excerpt + (f"\n...\n{message[-remaining:]}" if remaining > 0 else "")
    return (tail + suffix)[:display_limit]
