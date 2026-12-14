"""Real child exit codes exercise bounded recovery and cancellation during backoff."""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path
import uuid

from app.service_supervisor import _run_children


REAL_POPEN = subprocess.Popen


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(__file__).parent / '.scratch'
        self.root = self.scratch / uuid.uuid4().hex
        self.root.mkdir(parents=True)
        self.counter = self.root / 'attempts.txt'
        self.child_script = self.root / 'synthetic_child.py'
        self.child_script.write_text(
            'import sys\nfrom pathlib import Path\n'
            'counter = Path(sys.argv[1])\n'
            'count = int(counter.read_text()) + 1 if counter.exists() else 1\n'
            'counter.write_text(str(count))\n'
            'codes = [int(value) for value in sys.argv[2].split(",")]\n'
            'sys.exit(codes[min(count - 1, len(codes) - 1)])\n', encoding='utf-8')
        self.last_child = None

    def tearDown(self):
        self.assertTrue(self.root.resolve().is_relative_to(self.scratch.resolve()))
        shutil.rmtree(self.root)

    def launch(self, pattern):
        def real_child(_command, **kwargs):
            self.last_child = REAL_POPEN(
                [sys.executable, '-X', 'utf8', str(self.child_script), str(self.counter), pattern], **kwargs)
            return self.last_child
        return patch('app.service_supervisor.subprocess.Popen', side_effect=real_child)

    def test_three_retries_stop_after_four_failed_real_children(self):
        with self.launch('17'):
            with self.assertRaisesRegex(RuntimeError, 'restart limit'):
                _run_children(self.root, 'owned-token', 8000, 3, .01)
        self.assertEqual(self.counter.read_text(), '4')

    def test_successful_exit_after_crash_does_not_restart_again(self):
        with self.launch('17,0'):
            _run_children(self.root, 'owned-token', 8000, 3, .01)
        self.assertEqual(self.counter.read_text(), '2')

    def test_stop_during_backoff_prevents_the_next_child(self):
        errors = []

        def run():
            try:
                _run_children(self.root, 'owned-token', 8000, 3, 5)
            except Exception as error:  # Record worker-thread failures in the main test.
                errors.append(error)

        with self.launch('17'):
            thread = threading.Thread(target=run)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while self.last_child is None and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertIsNotNone(self.last_child)
                self.last_child.wait(timeout=10)
                (self.root / 'supervisor.stop').write_text('owned-token', encoding='utf-8')
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
            finally:
                (self.root / 'supervisor.stop').write_text('owned-token', encoding='utf-8')
                thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertEqual(self.counter.read_text(), '1')
