"""Store printer LAN codes in the signed-in Mac user's Keychain."""
import sys as _sys
if _sys.platform == 'darwin':
    from keyring.backends.macOS import Keyring
else:  # Linux/WSL: use the configured keyring backend instead of the macOS Keychain
    from keyring import get_keyring as Keyring
from keyring.errors import KeyringError

SERVICE = "A1 mini 造形監視"


def resolve(serial, entered):
    if not isinstance(entered, str) or (entered and not (
        entered.isascii() and entered.isprintable() and len(entered) <= 32
    )):
        raise ValueError("LANアクセスコードを半角32文字以内で入力してください。")
    account = serial.upper()
    store = Keyring()
    try:
        if entered:
            store.set_password(SERVICE, account, entered)
            return entered
        saved = store.get_password(SERVICE, account)
    except KeyringError:
        raise RuntimeError("キーチェーンにアクセスできません。Macのキーチェーンのロックとアクセス許可を確認してください。") from None
    if not saved:
        raise ValueError("このプリンターのLANアクセスコードは未保存です。本体のコードを入力してください。")
    return saved
