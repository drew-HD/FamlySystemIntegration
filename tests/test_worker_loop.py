"""Worker services: the generic loop, the deposit loop's quick/full passes and its lock. Fakes only."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from actions.deposit import store as dstore
from actions.deposit import worker as dworker
from core.worker_loop import file_lock, run_loop


class LoopTests(unittest.TestCase):
    def test_runs_passes_sleeps_between_and_survives_an_error(self):
        calls, sleeps = [], []

        def one_pass():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("boom")
        run_loop(one_pass, poll=20, name="t", sleep=sleeps.append, passes=4)
        self.assertEqual((len(calls), sleeps), (4, [20, 20, 20]))

    def test_lock_stops_a_second_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.lock")
            with file_lock(path) as first:
                with file_lock(path) as second:
                    self.assertEqual((first, second), (True, False))
            with file_lock(path) as again:
                self.assertTrue(again)


def job(jid, status):
    return SimpleNamespace(id=jid, status=status)


class FakeWorker:
    made = 0

    def __init__(self, jobs, looked):
        FakeWorker.made += 1
        self.jobs, self.looked = jobs, looked

    def run_once(self, only=None):
        ids = [j.id for j in self.jobs if only is None or only(j)]
        self.looked.append(ids)
        return {"jobs": len(ids), "ids": ids}


class DepositLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"DEPOSIT_STORE_PATH": os.path.join(self.tmp.name, "d.sqlite3")})
        env.start()
        self.addCleanup(env.stop)
        self.now = [0.0]

    def test_first_pass_full_then_quick_passes_skip_old_waiting_and_scheduled(self):
        jobs = [job("w-old", dstore.WAITING), job("s-1", dstore.SCHEDULED)]
        looked, state = [], dworker.LoopState()
        make = lambda: FakeWorker(jobs, looked)  # noqa: E731
        before = FakeWorker.made
        dworker.loop_pass(make, state, 600, clock=lambda: self.now[0])
        jobs += [job("w-new", dstore.WAITING), job("a-1", dstore.APPROVED)]
        self.now[0] = 20
        out = dworker.loop_pass(make, state, 600, clock=lambda: self.now[0])
        self.assertFalse(out["full"])
        self.now[0] = 40
        dworker.loop_pass(make, state, 600, clock=lambda: self.now[0])
        self.now[0] = 601
        self.assertTrue(dworker.loop_pass(make, state, 600, clock=lambda: self.now[0])["full"])
        self.assertEqual(looked, [["w-old", "s-1"], ["w-new", "a-1"], ["a-1"], ["w-old", "s-1", "w-new", "a-1"]])
        self.assertEqual(FakeWorker.made - before, 4)                 # a fresh Worker every pass

    def test_locked_pass_does_nothing(self):
        looked = []
        with file_lock(dworker.lock_path()):
            out = dworker.loop_pass(lambda: FakeWorker([job("a", dstore.APPROVED)], looked), dworker.LoopState(), 600)
        self.assertIsNone(out)
        self.assertEqual(looked, [])


if __name__ == "__main__":
    unittest.main()
