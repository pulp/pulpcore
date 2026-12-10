from cryptography.fernet import Fernet

_URLSAFE_ALPHABET = bytes.maketrans(b"+/", b"-_")


def load_fernet(key):
    """
    Create a Fernet instance from a base64-encoded key.

    Keys generated with the standard base64 alphabet (e.g. `openssl rand -base64 32`) are
    translated to the url-safe alphabet. Python's base64 decoder accepted both, but
    cryptography>=51 decodes strictly and rejects `+` and `/`. The decoded key is identical, so
    data encrypted with the original key remains readable.
    """
    return Fernet(key.strip().translate(_URLSAFE_ALPHABET))
