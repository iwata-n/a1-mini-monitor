"""Store printer LAN codes in the monitor host's keyring."""
from .credentials import Keyring, KeyringError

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
        raise RuntimeError("キーチェーンにアクセスできません。ホストのキーチェーンのロックとアクセス許可を確認してください。") from None
    if not saved:
        raise ValueError("このプリンターのLANアクセスコードは未保存です。本体のコードを入力してください。")
    return saved
