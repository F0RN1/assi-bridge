"""DPAPI: шифрование секретов в bridge.json (привязка к текущему пользователю Windows).

Формат: "dpapi:<base64>". Обычные строки без префикса возвращаются как есть —
старые bridge.json продолжают читаться, а save_state() при первом же сохранении их зашифрует.
"""
import base64
import ctypes
import sys
from ctypes import wintypes

PREFIX = "dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _win():
    if not sys.platform.startswith("win"):
        raise RuntimeError("DPAPI доступен только на Windows")
    crypt32 = ctypes.windll.crypt32
    proto = [ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.c_void_p,
             ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_BLOB)]
    crypt32.CryptProtectData.argtypes = proto
    crypt32.CryptUnprotectData.argtypes = proto
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    return crypt32


def _call(fn, data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _BLOB()
    ok = fn(ctypes.byref(blob_in), None, None, None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError("DPAPI: не удалось зашифровать/расшифровать (код %d)" % ctypes.GetLastError())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def protect(text: str) -> str:
    """Зашифровать строку. Пустая строка и уже зашифрованная — возвращаются как есть."""
    if not text or not isinstance(text, str) or text.startswith(PREFIX):
        return text
    if not sys.platform.startswith("win"):
        return text
    try:
        return PREFIX + base64.b64encode(_call(_win().CryptProtectData, text.encode("utf-8"))).decode("ascii")
    except Exception:
        return text


def unprotect(text: str) -> str:
    """Расшифровать строку с префиксом dpapi:. Без префикса — вернуть как есть."""
    if not isinstance(text, str) or not text.startswith(PREFIX):
        return text
    if not sys.platform.startswith("win"):
        return text
    try:
        return _call(_win().CryptUnprotectData, base64.b64decode(text[len(PREFIX):])).decode("utf-8", "replace")
    except Exception:
        return ""
