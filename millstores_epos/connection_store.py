import json
import sys

from .api import LookupError, store_url, validate_token


class ConnectionStoreError(Exception):
    """A safe, user-facing credential storage failure."""


class ConnectionStore:
    def __init__(self, target="Millstores EPOS test connection"):
        self.target = target

    def backend(self):
        if sys.platform != "win32":
            raise ConnectionStoreError("Saving connections requires Windows Credential Manager.")
        try:
            from win32ctypes.pywin32 import pywintypes, win32cred
        except ImportError as exc:
            raise ConnectionStoreError(
                "Windows credential support is missing. Reinstall the app dependencies."
            ) from exc
        return pywintypes, win32cred

    def load(self):
        pywintypes, win32cred = self.backend()
        try:
            entry = win32cred.CredRead(self.target, win32cred.CRED_TYPE_GENERIC)
        except pywintypes.error as exc:
            if exc.winerror == 1168:
                return None
            raise ConnectionStoreError("Could not read the saved Windows credential.") from exc
        try:
            data = json.loads(entry["CredentialBlob"].decode("utf-16-le"))
            if not isinstance(data, dict) or set(data) != {"url", "token"}:
                raise ValueError
            if not isinstance(data["url"], str) or not isinstance(data["token"], str):
                raise ValueError
            return store_url(data["url"]), validate_token(data["token"])
        except (ValueError, KeyError, UnicodeDecodeError, LookupError) as exc:
            raise ConnectionStoreError("Saved connection is invalid. Save it again.") from exc

    def save(self, url, token):
        url = store_url(url)
        token = validate_token(token)
        blob = json.dumps({"url": url, "token": token}, ensure_ascii=True)
        if len(blob.encode("utf-16-le")) > 2560:
            raise ConnectionStoreError("Connection details are too long to save.")
        pywintypes, win32cred = self.backend()
        try:
            win32cred.CredWrite({
                "Type": win32cred.CRED_TYPE_GENERIC,
                "TargetName": self.target,
                "UserName": "store connection",
                "CredentialBlob": blob,
                "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            }, 0)
        except pywintypes.error as exc:
            raise ConnectionStoreError("Could not save the Windows credential.") from exc

    def forget(self):
        pywintypes, win32cred = self.backend()
        try:
            win32cred.CredDelete(self.target, win32cred.CRED_TYPE_GENERIC)
        except pywintypes.error as exc:
            if exc.winerror == 1168:
                return
            raise ConnectionStoreError("Could not remove the saved Windows credential.") from exc
