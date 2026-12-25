"""PLC logic tests: they run the real Warehouse_PLC_V20.scl against a simulated warehouse.

Run:  python tests/test_plc_logic.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sim.plant import Plant  # noqa: E402


class NormalOperation(unittest.TestCase):
    def test_store_then_fifo_retrieve(self) -> None:
        p = Plant()
        p.press("i_Start")
        p.feed = 3
        p.run_until(lambda: p.ledger() == {1, 2, 3} and p.idle())
        p.web(3)
        p.run_until(lambda: p.ledger() == {2, 3} and p.idle() and p.shipped == 1)
        self.assertEqual((p.rack, p.accidents), ({2, 3}, []))
        self.assertEqual((p.db.Stats_StoredCount, p.db.Stats_RetrievedCount), (3, 1))

    def test_scheduled_store_uses_chosen_slot_once(self) -> None:
        p = Plant()
        p.press("i_Start")
        p.web(1, 20)
        p.run(200)
        p.feed = 2
        p.run_until(lambda: len(p.ledger()) == 2 and p.idle())
        self.assertEqual((p.rack, p.ledger()), ({20, 1}, {20, 1}))

    def test_cycle_stop_finishes_the_running_cycle(self) -> None:
        p = Plant()
        p.press("i_Start")
        p.feed = 2
        p.run_until(lambda: p.db.CurrentStep == 140)
        p.press("i_Stop")
        p.run_until(p.idle)
        p.run(5000)
        self.assertEqual((p.rack, p.ledger(), p.db.SystemRunning), ({1}, {1}, False))

    def test_really_full_warehouse_still_reports_full(self) -> None:
        p = Plant()
        p.seed(*range(1, 55))
        p.press("i_Start")
        p.feed = 1
        p.run_until(lambda: p.db.FaultCode == 2)


class EmergencyStop(unittest.TestCase):
    """E-stop at every second scan of a cycle: the inventory must always match the real rack."""

    def check_every_scan(self, start, hold_ms: int, second_stop_after: int | None = None) -> None:
        reference = start()
        scans = 0
        while not reference.idle() or scans == 0:
            reference.scan()
            scans += 1
        bad = []
        for moment in range(1, scans, 2):
            p = start()
            for _ in range(moment):
                p.scan()
            step = p.db.CurrentStep
            p.plc.fb.i_EStop = False
            p.run(hold_ms)
            if second_stop_after is not None:
                p.plc.fb.i_EStop = True
                p.run(40)
                p.press("i_Reset")
                p.run(second_stop_after)
                p.plc.fb.i_EStop = False
                p.run(hold_ms)
            p.recover()
            if p.ledger() != p.rack or p.accidents or p.on_fork or p.outfeed:
                bad.append((step, sorted(p.rack), sorted(p.ledger()), p.accidents[:1]))
        self.assertEqual(bad, [], f"{len(bad)} bad moments out of {scans} scans")

    @staticmethod
    def storing() -> Plant:
        p = Plant()
        p.press("i_Start")
        p.web(1, 2)
        p.feed = 1
        p.run_until(lambda: p.db.CurrentStep == 100)
        return p

    @staticmethod
    def retrieving() -> Plant:
        p = Plant()
        p.seed(3)
        p.press("i_Start")
        p.web(2, 3)
        p.run_until(lambda: p.db.CurrentStep == 200)
        return p

    def test_during_store(self) -> None:
        for hold in (40, 1000):
            with self.subTest(hold_ms=hold):
                self.check_every_scan(self.storing, hold)

    def test_during_retrieve(self) -> None:
        for hold in (40, 1000):
            with self.subTest(hold_ms=hold):
                self.check_every_scan(self.retrieving, hold)

    def test_second_stop_during_recovery(self) -> None:
        for start in (self.storing, self.retrieving):
            for delay in (60, 400, 1500):
                with self.subTest(start=start.__name__, delay_ms=delay):
                    self.check_every_scan(start, 40, second_stop_after=delay)

    def test_rescue_waits_for_the_previous_pallet_to_leave_unload(self) -> None:
        p = Plant()
        p.seed(3)
        p.press("i_Start")
        p.web(2, 3)
        p.feed = 1
        p.run_until(lambda: p.db.CurrentStep == 270)
        p.unload_jam = True  # the previous pallet is still at the exit
        p.run_until(lambda: p.db.CurrentStep == 120)
        p.run(300)
        p.plc.fb.i_EStop = False
        p.run(500)
        p.unload_jam = False
        p.recover()
        self.assertEqual((p.shipped, p.rack, p.ledger(), p.accidents), (2, set(), set(), []))


class WebCommands(unittest.TestCase):
    def test_retrieve_waits_until_unload_is_free(self) -> None:
        for cmd, slot in ((2, 7), (3, 0)):
            with self.subTest(cmd=cmd):
                p = Plant()
                p.seed(7)
                p.press("i_Start")
                p.unload_jam, p.outfeed = True, [0]
                p.run(100)
                p.web(cmd, slot)
                p.run(3000)
                self.assertEqual((p.db.Web_Cmd, p.db.CurrentStep), (cmd, 0))
                p.unload_jam = False
                p.run_until(lambda: p.shipped == 2)
                self.assertEqual((p.rack, p.ledger(), p.db.Web_Cmd), (set(), set(), 0))

    def test_waiting_retrieve_does_not_block_or_spoil_auto_store(self) -> None:
        p = Plant()
        p.seed(7)
        p.press("i_Start")
        p.unload_jam, p.outfeed = True, [0]
        p.run(100)
        p.web(2, 7)
        p.feed = 1
        p.run_until(lambda: p.ledger() == {1, 7} and p.idle())
        self.assertEqual((p.db.FaultCode, p.db.Web_Cmd, p.db.Web_TargetSlot), (0, 2, 7))

    def test_failed_retrieve_leaves_no_false_full(self) -> None:
        p = Plant()
        p.seed(1)
        p.press("i_Start")
        p.web(2, 30)
        p.run(200)
        self.assertEqual(p.db.FaultCode, 3)
        p.press("i_Reset")
        p.feed = 1
        p.run_until(lambda: p.ledger() == {1, 2} and p.idle())
        self.assertEqual(p.rack, {1, 2})

    def test_store_into_occupied_slot_is_not_reported_as_full(self) -> None:
        p = Plant()
        p.seed(5)
        p.press("i_Start")
        p.web(1, 5)
        p.feed = 1
        p.run_until(lambda: p.db.FaultCode != 0)
        self.assertEqual((p.db.FaultCode, p.db.Web_Cmd, p.db.Web_TargetSlot), (5, 0, 0))
        p.press("i_Reset")
        p.run_until(lambda: p.ledger() == {1, 5} and p.idle())

    def test_no_motion_after_stop(self) -> None:
        for cmd, slot in ((1, 3), (2, 7), (3, 0)):
            with self.subTest(cmd=cmd):
                p = Plant()
                p.seed(7)
                p.at_load = True
                p.web(cmd, slot)
                p.run(2000)
                self.assertEqual((p.db.CurrentStep, p.db.Web_Cmd, p.db.Web_TargetSlot), (0, 0, 0))
                p.plc.fb.i_Auto = False
                p.press("i_Start")
                p.run(3000)
                self.assertEqual(p.db.CurrentStep, 0, "an old command must not come back to life after START")

    def test_manual_mode_stores_only_on_command(self) -> None:
        p = Plant()
        p.plc.fb.i_Auto = False
        p.press("i_Start")
        p.feed = 1
        p.run(5000)
        self.assertEqual((p.db.CurrentStep, p.at_load), (0, True))
        p.web(1, 4)
        p.run_until(lambda: p.ledger() == {4} and p.idle())


if __name__ == "__main__":
    unittest.main(verbosity=2)
