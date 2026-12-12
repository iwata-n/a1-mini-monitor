"""Keep credential handling on the monitor host, outside the web configuration."""
import sys

if sys.platform == "darwin":
    from keyring.backends.macOS import Keyring
else:
    from keyring import get_keyring as Keyring
from keyring.errors import KeyringError

__all__ = ["Keyring", "KeyringError"]
