"""Dedicated photo data signing key. Never display the private key or ship it with the app."""
import base64
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import secrets

from autoortho.updater import ed25519
from autoortho.updater.signing import decode_key


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _protect(data, *, restore=False):
    """Use Windows DPAPI in the current user's scope, with no prompts."""
    if os.name != "nt":
        raise ValueError("Use an external AO_PHOTO_DATA_SIGNING_KEY on this platform")
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    fn = api.CryptUnprotectData if restore else api.CryptProtectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    result = Blob()
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(result.data, 0, result.size)
        kernel.LocalFree(result.data)


def location():
    return Path(os.environ["LOCALAPPDATA"])/"AutoOrtho-Release"/"photogrammetry-v1.dpapi"


def generate():
    """Create once. Never replace a release identity if a file already exists."""
    path = location()
    secret = secrets.token_bytes(32)
    sealed = _protect(secret)
    if _protect(sealed, restore=True) != secret:
        raise ValueError("Could not verify the protected signing key")
    path.parent.mkdir(exist_ok=True)
    with path.open("xb") as file:
        file.write(sealed)
        file.flush()
        os.fsync(file.fileno())


def signing_key():
    value = os.environ.get("AO_PHOTO_DATA_SIGNING_KEY")
    secret = decode_key(value) if value else _protect(location().read_bytes(), restore=True)
    if len(secret) != 32:
        raise ValueError("Invalid release key")
    return secret


def public(secret):
    return base64.b64encode(ed25519.public_key(secret)).decode("ascii")


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("generate", "public"))
    args = p.parse_args()
    if args.action == "generate":
        if os.environ.get("AO_PHOTO_DATA_SIGNING_KEY"):
            p.error("A signing identity is already configured")
        generate()
    print("Photo data public key", public(signing_key()))
