"""Explicit certificate trust selection and bounded TLS failure guidance."""

from __future__ import annotations


def system_certificate_args(enabled: bool) -> tuple[str, ...]:
    """Use yt-dlp's verified default certificate paths instead of certifi."""
    return ("--compat-options", "no-certifi") if enabled else ()


def is_certificate_error(message: str) -> bool:
    lower = message.lower()
    return any(
        phrase in lower
        for phrase in (
            "certificate_verify_failed",
            "certificate verify failed",
            "certificate verification failed",
            "certificateverifyerror",
            "ssl certificate problem",
            "invalid peer certificate",
        )
    )


def certificate_diagnostic(message: str, *, system_certs: bool) -> str:
    """Retain the observed cause; never imply that changing trust always fixes it."""
    if not is_certificate_error(message):
        return message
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
    return f"{message}\n{hint} Certificate and hostname verification remain enabled."
