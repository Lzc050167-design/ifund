"""A worker exits itself if its launching service dies; no signalling by stored PID."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading


def watch_parent() -> None:
    """Pin the live Windows parent process handle before starting any collection."""
    parent = os.getenv('IFUND_PARENT_PID')
    if os.name != 'nt' or not parent:
        return
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, int(parent))  # SYNCHRONIZE only
    if not handle:
        raise RuntimeError('无法确认采集任务的父进程，已停止启动')
    if kernel.WaitForSingleObject(handle, 0) == 0:
        kernel.CloseHandle(handle)
        raise RuntimeError('启动采集的服务已退出')

    def monitor():
        try:
            if kernel.WaitForSingleObject(handle, 0xFFFFFFFF) == 0:
                os._exit(3)  # pylint: disable=protected-access
        finally:
            kernel.CloseHandle(handle)
    threading.Thread(target=monitor, daemon=True).start()
