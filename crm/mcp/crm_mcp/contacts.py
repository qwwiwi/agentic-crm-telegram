"""Fingerprint of a message text for the CRM anti-spam.

Texts never reach the CRM API: only this hash does. It must match the backend byte for byte
(crm/api/app/crm_contacts.py `text_sha256`, also used by the DM archive
reconciliation), so the function below is a verbatim copy of it.
"""

import hashlib
import unicodedata


def text_sha256(text: str) -> str:
    """Return the sha256 hex of the normalised text: NUL as a space, NFC, trimmed, whitespace collapsed.

    Args:
        text: the message exactly as it will be sent.

    Returns:
        64 lowercase hex characters.
    """
    norm = " ".join(unicodedata.normalize("NFC", text.replace("\x00", " ")).split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def owner_ref_canonical(raw: str) -> str:
    """Return the canonical form of a client_care owner_ref, as the backend computes it before hashing.

    NFKC, invisible format characters (category Cf: zero-width space and joiners, BOM) dropped, whitespace
    collapsed, case folded. Used here only to refuse a value with no visible character before the call, as the
    backend does (400 VALIDATION_ERROR owner_ref); the value itself is sent as given, the server normalises it.

    Args:
        raw: the reference as the agent passes it.

    Returns:
        The canonical reference; an empty string when nothing visible is left.
    """
    norm = unicodedata.normalize("NFKC", raw)
    norm = "".join(ch for ch in norm if unicodedata.category(ch) != "Cf")
    return " ".join(norm.split()).casefold()
