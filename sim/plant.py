"""Simulated high-bay warehouse that exchanges I/O with the PLC program every scan."""

from __future__ import annotations

from pathlib import Path

from sim.scl_runner import SCAN_MS, PlcProgram

SCL_PATH = Path(__file__).resolve().parent.parent / "plc" / "Warehouse_PLC_V20.scl"

HOME = 55
PAST_UNLOAD_MS, AT_EXIT_MS, GONE_MS = 800, 1200, 1600  # milestones on the outfeed conveyor
REACH = 0.9  # beyond this extension the forks are under / carrying the pallet


class Plant:
    """Simple model of the Automated Warehouse scene: spring-return forks, lift, conveyors."""

    def __init__(self) -> None:
        self.plc = PlcProgram(SCL_PATH)
        self.rack: set[int] = set()
        self.crane, self.fork, self.lift = float(HOME), 0.0, 0.0
        self.on_fork = False
        self.at_load = False
        self.outfeed: list[int] = []  # conveyor running time (ms) of each pallet from Unload to Exit
        self.feed = 0
        self.shipped = 0
        self.unload_jam = False
        self.accidents: list[str] = []
        io = self.plc.fb
        io.i_Stop = io.i_EStop = io.i_Auto = io.i_FioRunning = True
        self.run(100)

    @property
    def db(self):
        return self.plc.db

    def _place(self) -> None:
        self.on_fork = False
        if self.fork > REACH and round(self.crane) == HOME:
            if any(ms <= AT_EXIT_MS for ms in self.outfeed):
                self.accidents.append("pallet set down on another one at Unload")
            self.outfeed.append(0)
        elif self.fork > REACH:
            if round(self.crane) in self.rack:
                self.accidents.append(f"pallet set down on another one in cell {round(self.crane)}")
            self.rack.add(round(self.crane))
        else:
            self.accidents.append(f"pallet dropped (forks at {self.fork:+.1f})")

    def _pick(self) -> None:
        here = round(self.crane)
        if self.fork < -REACH and self.at_load:
            self.at_load, self.on_fork = False, True
        elif self.fork > REACH and here == HOME and 0 in self.outfeed:
            self.outfeed.remove(0)
            self.on_fork = True
        elif self.fork > REACH and here in self.rack:
            self.rack.remove(here)
            self.on_fork = True

    def scan(self) -> None:
        io = self.plc.fb
        # Crane: target 0 = hold position
        moving = io.q_TargetPos not in (0, self.crane)
        if moving:
            if abs(self.fork) > 0.05:
                self.accidents.append("crane moved with the forks extended")
            step = max(-0.4, min(0.4, io.q_TargetPos - self.crane))
            self.crane += step
        # Monostable forks: without a command the spring pulls them back to the middle
        goal = -1.0 if io.q_ForksLeft else 1.0 if io.q_ForksRight else 0.0
        old_fork = self.fork
        self.fork += max(-0.05, min(0.05, goal - self.fork))
        if abs(self.fork - goal) < 0.01:
            self.fork = goal
        if self.fork != old_fork and 0.05 < self.lift < 0.95:
            self.accidents.append("forks moved while the lift was halfway")
        # Lift: full stroke in 400 ms
        old_lift = self.lift
        self.lift = max(0.0, min(1.0, self.lift + (0.05 if io.q_Lift else -0.05)))
        if old_lift <= 0.5 < self.lift and not self.on_fork:
            self._pick()
        elif self.lift <= 0.5 < old_lift and self.on_fork:
            self._place()
        # Outfeed and infeed conveyors
        if io.q_UnloadConv and not self.unload_jam:
            moved = [ms + SCAN_MS for ms in self.outfeed]
            self.outfeed = [ms for ms in moved if ms <= GONE_MS]
            self.shipped += len(moved) - len(self.outfeed)
        if self.feed and io.q_LoadConv and not self.at_load:
            self.feed, self.at_load = self.feed - 1, True

        io.i_AtLoad = not self.at_load
        io.i_AtLeft = self.fork < -0.98
        io.i_AtMiddle = abs(self.fork) < 0.02
        io.i_AtRight = self.fork > 0.98
        io.i_AtEntry = not self.feed
        io.i_AtUnload = not any(ms <= PAST_UNLOAD_MS for ms in self.outfeed)
        io.i_AtExit = not any(ms > AT_EXIT_MS for ms in self.outfeed)
        io.i_MovingX = moving
        io.i_MovingZ = False
        self.plc.scan()

    def run(self, ms: int) -> None:
        for _ in range(ms // SCAN_MS):
            self.scan()

    def run_until(self, check, ms: int = 60_000) -> None:
        for _ in range(ms // SCAN_MS):
            if check():
                return
            self.scan()
        raise AssertionError(f"Timeout in step {self.db.CurrentStep}, fault {self.db.FaultCode}")

    def press(self, name: str) -> None:
        idle = name == "i_Stop"
        setattr(self.plc.fb, name, not idle)
        self.run(100)
        setattr(self.plc.fb, name, idle)
        self.run(40)

    def web(self, cmd: int, slot: int = 0) -> None:
        self.db.Web_Cmd, self.db.Web_TargetSlot = cmd, slot

    def idle(self) -> bool:
        return self.db.CurrentStep == 0

    def ledger(self) -> set[int]:
        return {i for i in range(1, 55) if self.db.Slots[i] == 1}

    def seed(self, *slots: int) -> None:
        for slot in slots:
            self.rack.add(slot)
            self.db.OrderSeq += 1
            self.db.Slots[slot], self.db.SlotOrder[slot] = 1, self.db.OrderSeq

    def recover(self) -> None:
        self.plc.fb.i_EStop = True
        self.run(40)
        self.press("i_Reset")
        self.run_until(lambda: self.idle() and not self.db.FaultActive)
        self.run(10_000)
