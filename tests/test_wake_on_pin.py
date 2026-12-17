"""
tests/test_wake_on_pin.py — Wake-on-pin idempotency / auth / gating tests.

    python -m unittest tests.test_wake_on_pin

Koi network, koi Sheets, koi API key nahi — ledger aur runner fake hain.
wake_on_pin.py jaan-bujh kar heavy imports se free hai, isliye ye tests
bare Python (3.11 production wala bhi) par chalte hain.
"""
import asyncio
import os
import sys
import unittest
from datetime import datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import wake_on_pin


def _today_slot(name="a1_1"):
    day = datetime.now(wake_on_pin.NY).strftime("%Y-%m-%d")
    return day + ":" + name


class FakeLedger:
    def __init__(self):
        self.records = {}

    def claim(self, slot_id):
        if slot_id in self.records:
            return False
        self.records[slot_id] = {"status": "claimed"}
        return True

    def finish(self, slot_id, status, detail=""):
        self.records[slot_id] = {"status": status, "detail": detail}


class TestExecuteSlot(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_same_slot_twice_posts_once(self):
        ledger = FakeLedger()
        calls = []

        async def runner(trigger):
            calls.append(trigger)
            return "posted"

        async def no_sleep(_seconds):
            return None

        slot_id = _today_slot("a1_1")
        first = self._run(
            wake_on_pin.execute_slot(slot_id, ledger, runner, no_sleep)
        )
        second = self._run(
            wake_on_pin.execute_slot(slot_id, ledger, runner, no_sleep)
        )
        self.assertEqual(first["status"], "done")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(calls, ["scheduled-account1-VIRAL_PIN"])
        self.assertEqual(ledger.records[slot_id]["status"], "done")

    def test_a2_slot_routes_to_account2(self):
        ledger = FakeLedger()
        calls = []

        async def runner(trigger):
            calls.append(trigger)
            return "posted"

        async def no_sleep(_seconds):
            return None

        result = self._run(
            wake_on_pin.execute_slot(_today_slot("a2_1"), ledger, runner, no_sleep)
        )
        self.assertEqual(result["account"], 2)
        self.assertEqual(calls, ["scheduled-account2-VIRAL_PIN"])

    def test_invalid_and_stale_slots_rejected(self):
        ledger = FakeLedger()

        async def runner(trigger):  # pragma: no cover - chalana hi nahi hai
            raise AssertionError("runner nahi chalna chahiye tha")

        async def no_sleep(_seconds):
            return None

        for bad in ("", "a1_1", "2026-13-40:a1_1", _today_slot("a9_9"), "2020-01-01:a1_1"):
            result = self._run(
                wake_on_pin.execute_slot(bad, ledger, runner, no_sleep)
            )
            self.assertIn(result["status"], ("invalid_slot", "stale_slot"), bad)
        self.assertEqual(ledger.records, {})

    def test_runner_error_keeps_claim(self):
        """Crash ke baad claim wapas nahi khulta — double pin ka risk nahi."""
        ledger = FakeLedger()

        async def runner(trigger):
            raise RuntimeError("pipeline boom")

        async def no_sleep(_seconds):
            return None

        slot_id = _today_slot("a1_2")
        with self.assertRaises(RuntimeError):
            self._run(wake_on_pin.execute_slot(slot_id, ledger, runner, no_sleep))
        self.assertEqual(ledger.records[slot_id]["status"], "error")
        # Retry bhi duplicate hi milega.
        again = self._run(
            wake_on_pin.execute_slot(slot_id, ledger, runner, no_sleep)
        )
        self.assertEqual(again["status"], "duplicate")

    def test_jitter_sleeps_before_posting(self):
        ledger = FakeLedger()
        order = []

        async def runner(trigger):
            order.append("post")
            return "posted"

        async def fake_sleep(seconds):
            order.append("sleep:" + str(seconds))

        self._run(
            wake_on_pin.execute_slot(
                _today_slot("a1_3"), ledger, runner, fake_sleep, jitter_seconds=123
            )
        )
        self.assertEqual(order, ["sleep:123", "post"])


class TestAuth(unittest.TestCase):
    def test_fail_closed_without_secret(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(wake_on_pin.verify_run_secret("anything"))
            self.assertFalse(wake_on_pin.verify_run_secret(""))
            self.assertFalse(wake_on_pin.verify_run_secret(None))

    def test_wrong_and_right_secret(self):
        with mock.patch.dict(os.environ, {"RUN_SLOT_SECRET": "sahi-secret"}):
            self.assertFalse(wake_on_pin.verify_run_secret("galat"))
            self.assertFalse(wake_on_pin.verify_run_secret(""))
            self.assertFalse(wake_on_pin.verify_run_secret(None))
            self.assertTrue(wake_on_pin.verify_run_secret("sahi-secret"))


class TestModeGate(unittest.TestCase):
    def test_mode_default_off(self):
        """Default OFF = purana scheduler/feeder behaviour, deploy safe."""
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(wake_on_pin.wake_mode_enabled())
        with mock.patch.dict(os.environ, {"WAKE_ON_PIN_MODE": "0"}):
            self.assertFalse(wake_on_pin.wake_mode_enabled())
        with mock.patch.dict(os.environ, {"WAKE_ON_PIN_MODE": "1"}):
            self.assertTrue(wake_on_pin.wake_mode_enabled())

    def test_slot_table_shape(self):
        """11 slots: A1 x10 + A2 x1, sab NY din ke andar, sorted."""
        self.assertEqual(len(wake_on_pin.SLOT_TABLE), 11)
        accounts = [a for _n, a, _t in wake_on_pin.SLOT_TABLE]
        self.assertEqual(accounts.count(1), 10)
        self.assertEqual(accounts.count(2), 1)
        times = [t for _n, _a, t in wake_on_pin.SLOT_TABLE]
        self.assertEqual(times, sorted(times))


if __name__ == "__main__":
    unittest.main()


class TestLifespanGateSource(unittest.TestCase):
    """main.py heavy hai (agent/sheets imports), isliye lifespan gate ko
    source par verify karte hain: wake mode wala branch feeder/scheduler
    start hone se PEHLE return karta hai, aur dono endpoints auth check
    ke bina kuch nahi chalate."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "main.py"), encoding="utf-8") as f:
            cls.src = f.read()

    def test_wake_branch_returns_before_feeder_start(self):
        wake_branch = self.src.index("if wake_on_pin.wake_mode_enabled():")
        feeder_start = self.src.index("asyncio.create_task(vision_feeder_loop())")
        trend_start = self.src.index("asyncio.create_task(trend_feeder_loop())")
        scheduler_start = self.src.index("scheduler.start()")
        branch_return = self.src.index("return", wake_branch)
        self.assertLess(branch_return, feeder_start)
        self.assertLess(branch_return, trend_start)
        self.assertLess(branch_return, scheduler_start)

    def test_endpoints_require_secret(self):
        for route in ('@app.post("/run-slot")', '@app.post("/run-feeder")'):
            start = self.src.index(route)
            snippet = self.src[start:start + 600]
            self.assertIn("_run_secret_ok(request)", snippet, route)
            self.assertIn("401", snippet, route)
