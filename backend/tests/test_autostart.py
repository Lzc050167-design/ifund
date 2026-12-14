"""Windows boot-task contract and opt-in, isolated Task Scheduler acceptance."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
import unittest
import urllib.request
import uuid
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[2]
POWERSHELL = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
NS = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}


def command(script, action, *arguments, check=True):
    result = subprocess.run(
        [str(POWERSHELL), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
         '-File', str(script), action, *map(str, arguments)],
        capture_output=True, encoding='utf-8', errors='replace', timeout=60,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if check and result.returncode:
        raise AssertionError(f'{action} failed ({result.returncode}): {result.stdout}\n{result.stderr}')
    return result


@unittest.skipUnless(os.name == 'nt', 'Windows Task Scheduler only')
class AutostartDefinitionTests(unittest.TestCase):
    def test_export_is_noninteractive_boot_task_using_project_interpreter(self):
        xml = ET.fromstring(command(ROOT / 'autostart.ps1', 'export', '-Port', 18081).stdout.strip())
        self.assertEqual(xml.findtext('t:Principals/t:Principal/t:LogonType', namespaces=NS), 'S4U')
        self.assertEqual(xml.findtext('t:Principals/t:Principal/t:RunLevel', namespaces=NS), 'LeastPrivilege')
        self.assertIsNotNone(xml.find('t:Triggers/t:BootTrigger', NS))
        self.assertEqual(xml.find('t:Actions', NS).get('Context'),
                         xml.find('t:Principals/t:Principal', NS).get('id'))
        self.assertEqual(xml.findtext('t:Triggers/t:BootTrigger/t:Delay', namespaces=NS), 'PT30S')
        action = xml.find('t:Actions/t:Exec', NS)
        self.assertEqual(Path(action.findtext('t:Command', namespaces=NS)),
                         ROOT / 'backend/.venv/Scripts/python.exe')
        self.assertEqual(Path(action.findtext('t:WorkingDirectory', namespaces=NS)), ROOT / 'backend')
        self.assertEqual(action.findtext('t:Arguments', namespaces=NS),
                         '-X utf8 -m app.service_supervisor --port 18081')

    def test_long_running_server_is_not_stopped_by_timeout_or_battery(self):
        xml = ET.fromstring(command(ROOT / 'autostart.ps1', 'export').stdout.strip())
        settings = xml.find('t:Settings', NS)
        for name in ('DisallowStartIfOnBatteries', 'StopIfGoingOnBatteries', 'RunOnlyIfNetworkAvailable'):
            self.assertEqual(settings.findtext(f't:{name}', namespaces=NS), 'false')
        self.assertEqual(settings.findtext('t:ExecutionTimeLimit', namespaces=NS), 'PT0S')
        self.assertEqual(settings.findtext('t:MultipleInstancesPolicy', namespaces=NS), 'IgnoreNew')
        self.assertIsNone(settings.find('t:RestartOnFailure', NS), 'Do not multiply the supervisor retry budget')


@unittest.skipUnless(os.name == 'nt' and os.getenv('IFUND_TEST_SCHEDULER') == '1',
                     'Opt in with IFUND_TEST_SCHEDULER=1 from an elevated Windows shell')
class AutostartSchedulerTests(unittest.TestCase):
    def test_install_run_crash_recovery_graceful_stop_and_uninstall(self):
        scratch = ROOT / 'backend/tests/.scratch'
        directory = scratch / f'自动启动 验收 {uuid.uuid4().hex}'
        backend = directory / 'backend'
        task_name = f'iFund-Test-{uuid.uuid4().hex}'
        script = directory / 'autostart.ps1'
        backend.mkdir(parents=True)
        shutil.copy2(ROOT / 'autostart.ps1', script)
        shutil.copy2(ROOT / 'VERSION', directory / 'VERSION')
        shutil.copytree(ROOT / 'backend/app', backend / 'app', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(ROOT / 'backend/schema_sqlite.sql', backend / 'schema_sqlite.sql')
        (backend / 'static').mkdir()
        (backend / 'static/index.html').write_text('<html>isolated test</html>', encoding='utf-8')
        (backend / '.venv/Scripts').mkdir(parents=True)
        shutil.copy2(ROOT / 'backend/.venv/Scripts/python.exe', backend / '.venv/Scripts/python.exe')
        shutil.copy2(ROOT / 'backend/.venv/pyvenv.cfg', backend / '.venv/pyvenv.cfg')
        packages = backend / '.venv/Lib/site-packages'
        packages.mkdir(parents=True)
        (packages / 'shared-test-dependencies.pth').write_text(
            str(ROOT / 'backend/.venv/Lib/site-packages') + '\n', encoding='utf-8')
        # Runs before any app import, overriding even machine/user environment variables.
        (packages / 'sitecustomize.py').write_text(
            'import os\n'
            f'os.environ["DB_PATH"] = {str(backend / "data.db")!r}\n'
            f'os.environ["IFUND_RUNTIME_DIR"] = {str(backend / "runtime")!r}\n'
            'os.environ["SECRET_KEY"] = "isolated-autostart-test-secret-at-least-32-bytes"\n', encoding='utf-8')
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        args = ('-TaskName', task_name, '-Port', port)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def health():
            with opener.open(f'http://127.0.0.1:{port}/api/ready', timeout=2) as response:
                return json.load(response)

        def wait_for(predicate, timeout=45):
            deadline = time.monotonic() + timeout
            next_diagnostic = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    result = predicate()
                    if result:
                        return result
                except (OSError, ValueError):
                    pass
                if timeout > 45 and time.monotonic() >= next_diagnostic:
                    print(f'Waiting for crash recovery: {status()}', flush=True)
                    next_diagnostic = time.monotonic() + 15
                time.sleep(.5)
            log = backend / 'runtime/server.log'
            tail = log.read_text('utf-8')[-2500:] if log.exists() else '(no server log)'
            self.fail(f'Timed out waiting for isolated scheduled service: {status()}\n{tail}')

        def status():
            return json.loads(command(script, 'status', *args).stdout)

        def stop_service():
            result = subprocess.run(
                [str(backend / '.venv/Scripts/python.exe'), '-X', 'utf8', '-m', 'app.local_service', 'stop'],
                cwd=backend, capture_output=True, encoding='utf-8', timeout=60,
                creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        try:
            command(script, 'install', *args)
            command(script, 'install', *args)  # Updating this exact owned task is safe.
            before = status()
            self.assertTrue(before['enabled'])
            self.assertEqual(before['logon_type'], 'S4U')
            command(script, 'start', *args)
            first = wait_for(health)
            self.assertEqual(first['status'], 'ready')
            record = json.loads((backend / 'runtime/server.json').read_text('utf-8'))
            self.assertEqual(Path(record['database']), backend / 'data.db')
            self.assertEqual(first['pid'], record['pid'])
            command(script, 'start', *args)
            self.assertEqual(health()['pid'], first['pid'])
            refusal = command(script, 'uninstall', *args, check=False)
            self.assertNotEqual(refusal.returncode, 0, 'Must not unregister a live managed service')

            # Terminate only the verified isolated server through a held OS handle.
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.TerminateProcess.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x0001 | 0x00100000, False, first['pid'])
            self.assertTrue(handle)
            try:
                self.assertTrue(kernel.TerminateProcess(handle, 17))
            finally:
                kernel.CloseHandle(handle)
            recovered = wait_for(lambda: (data if (data := health())['pid'] != first['pid'] else None), 85)
            self.assertEqual(recovered['status'], 'ready')
            command(script, 'disable', *args)
            self.assertFalse(status()['enabled'])
            self.assertEqual(health()['pid'], recovered['pid'], 'Disabling boot startup must not kill the live server')
            command(script, 'enable', *args)
            stop_service()
            wait_for(lambda: status()['state'] == 'Ready')
            self.assertEqual(status()['last_result'], 0)
            # A normal stop must not trigger the one-minute crash restart.
            time.sleep(65)
            self.assertEqual(status()['state'], 'Ready')
            with self.assertRaises(OSError):
                health()
            command(script, 'uninstall', *args)
            self.assertFalse(status()['installed'])
        finally:
            command(script, 'disable', *args)
            stop_service()
            command(script, 'uninstall', *args)
            self.assertFalse(status()['installed'], 'Keep fixture if task cleanup did not complete')
            self.assertTrue(directory.resolve().is_relative_to(scratch.resolve()))
            shutil.rmtree(directory)
