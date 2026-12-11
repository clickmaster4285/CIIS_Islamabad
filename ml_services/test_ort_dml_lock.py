"""Every DirectML ONNX session in the ML process shares one run lock; CUDA/CPU sessions do not."""

import os
import threading
import time
import unittest
from unittest import mock

import ort_tuning


def _fake_base(providers_used):
    class FakeSession:
        active = 0
        peak = 0
        guard = threading.Lock()

        def __init__(self, path, sess_options=None, providers=None, provider_options=None, **kwargs):
            self._providers = list(providers_used)

        def get_providers(self):
            return self._providers

        def run(self, *args, **kwargs):
            with FakeSession.guard:
                FakeSession.active += 1
                FakeSession.peak = max(FakeSession.peak, FakeSession.active)
            time.sleep(0.02)
            with FakeSession.guard:
                FakeSession.active -= 1
            return "ok"

    return FakeSession


def _hammer(sessions, rounds=5):
    threads = [threading.Thread(target=lambda s=s: [s.run(None, {}) for _ in range(rounds)]) for s in sessions]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


class DmlLockTests(unittest.TestCase):
    def _sessions(self, providers, n=4):
        base = _fake_base(providers)
        cls = ort_tuning.make_tuned_session_class(base)
        with mock.patch.object(ort_tuning, "session_options", return_value=None):
            return base, [cls(f"model{i}.onnx", providers=providers) for i in range(n)]

    def test_dml_sessions_never_run_at_the_same_time(self):
        base, sessions = self._sessions(["DmlExecutionProvider", "CPUExecutionProvider"])
        _hammer(sessions)
        self.assertEqual(base.peak, 1)
        self.assertEqual(sessions[0].run(None, {}), "ok")

    def test_cuda_sessions_still_run_in_parallel(self):
        base, sessions = self._sessions(["CUDAExecutionProvider", "CPUExecutionProvider"])
        _hammer(sessions)
        self.assertGreater(base.peak, 1)

    def test_switch_off(self):
        with mock.patch.dict(os.environ, {"ML_DML_SERIALIZE": "false"}):
            base, sessions = self._sessions(["DmlExecutionProvider"])
        _hammer(sessions)
        self.assertGreater(base.peak, 1)


if __name__ == "__main__":
    unittest.main()
