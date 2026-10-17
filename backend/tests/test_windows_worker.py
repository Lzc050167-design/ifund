"""Cancellation must stop the real worker behind the Windows virtualenv launcher."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
import uuid


@unittest.skipUnless(os.name == 'nt', 'Windows virtualenv launcher regression')
class WindowsWorkerTests(unittest.TestCase):
    def test_terminating_owned_launcher_also_stops_actual_worker(self):
        directory = Path(__file__).parent / '.scratch' / uuid.uuid4().hex
        directory.mkdir(parents=True)
        probe = directory / 'worker.pid'
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = None
        with subprocess.Popen(
            [sys.executable, str(Path(__file__).parent / 'fixtures/watched_worker.py'), str(probe)],
            env={**os.environ, 'IFUND_PARENT_PID': str(os.getpid())},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while not probe.exists() and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue(probe.exists(), 'Synthetic worker failed to initialize')
                worker_pid = int(probe.read_text('utf-8'))
                handle = kernel.OpenProcess(0x00100000, False, worker_pid)
                self.assertTrue(handle)
                process.terminate()
                process.wait(timeout=5)
                self.assertEqual(kernel.WaitForSingleObject(handle, 2000), 0,
                                 'The actual worker survived cancellation of its launcher')
            finally:
                probe.with_suffix('.stop').touch()
                if handle:
                    kernel.WaitForSingleObject(handle, 5000)
                    kernel.CloseHandle(handle)
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                for path in directory.iterdir():
                    path.unlink()
                directory.rmdir()
