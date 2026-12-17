"""單一執行個體：具名 mutex (例如 Local\\PocketDeskHost)。"""
import sys

ERROR_ALREADY_EXISTS = 183
_handles: dict[str, int] = {}  # 程式結束前不釋放


def acquire(name: str) -> bool:
    """取得成功回 True；已有其他執行個體回 False。非 Windows 一律 True。"""
    if sys.platform != "win32":
        return True
    if name in _handles:
        return True
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    if not h:
        # 拿不到 (例如權限不足、名稱被其他類型物件佔用)：保守視為已在執行
        return False
    if err == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(h)
        return False
    _handles[name] = h
    return True
