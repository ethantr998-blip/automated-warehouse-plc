"""Try the whole system without a PLC: the real SCL program, a simulated warehouse, the live dashboard.

Run:  python run_demo.py            then open http://127.0.0.1:8080
      python run_demo.py --port 9000 --speed 2

In the terminal, e + Enter hits the emergency stop, r + Enter releases it and resets.

Every 20 ms the .scl file is executed for one scan. Its data block is served over the S7
protocol, so the dashboard talks to it exactly as it would to an S7-1500.
"""

from __future__ import annotations

import argparse
import struct
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "web")]

import server as wms  # noqa: E402
from s7_client import S7Client  # noqa: E402
from sim.plant import Plant  # noqa: E402
from sim.s7_server import FakePlc  # noqa: E402
from sim.scl_runner import SCAN_MS  # noqa: E402

FLAGS = (  # bit order in bytes 128 and 129 of DB_Warehouse, see parse_warehouse_bytes()
    "AutoStoreEnable", "SystemRunning", "ModeAuto", "FaultActive", "EStopActive", "CraneBusy", "BoxAtEntry", "BoxAtLoad",
    "BoxAtUnload", "BoxAtExit", "CraneMovingX", "CraneMovingZ", "ForkAtLeft", "ForkAtMiddle", "ForkAtRight", "LiftActive",
)


def db_to_bytes(db) -> bytes:
    """Pack DB_Warehouse the way the S7-1500 stores a non-optimized data block."""
    flags = sum(1 << bit for bit, name in enumerate(FLAGS) if getattr(db, name))
    return (
        struct.pack(">54h", *db.Slots.data)
        + struct.pack(">6h", db.TotalStored, db.CurrentStep, db.ActiveSlot, db.FaultCode, db.Web_Cmd, db.Web_TargetSlot)
        + struct.pack(">2i", db.TargetPosition, db.OrderSeq)
        + struct.pack("<H", flags)
        + struct.pack(">54i", *db.SlotOrder.data)
        + struct.pack(">2i", db.Stats_StoredCount, db.Stats_RetrievedCount)
    )


class SimulatedPlc(FakePlc):
    """Runs the PLC program in real time and keeps the served data block in step with it."""

    def __init__(self, plant: Plant, speed: float = 1.0, feed_every_s: float = 6.0) -> None:
        super().__init__()
        self.plant, self.speed, self.feed_every_s = plant, speed, feed_every_s
        self.db[:] = db_to_bytes(plant.db)
        self.estop = False
        self._reset_scans = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def release_and_reset(self) -> None:
        self.estop = False
        self._reset_scans = 10

    def scan_once(self) -> None:
        with self.lock:  # commands written by the dashboard enter the DB before the scan
            db = self.plant.db
            db.Web_Cmd, db.Web_TargetSlot = struct.unpack_from(">2h", self.db, 116)
            db.AutoStoreEnable = bool(self.db[128] & 1)
            io = self.plant.plc.fb
            io.i_EStop = not self.estop  # normally closed contact: 0 = pressed
            io.i_Reset = self._reset_scans > 0
            self._reset_scans = max(0, self._reset_scans - 1)
            self.plant.scan()
            self.db[:] = db_to_bytes(db)

    def _run(self) -> None:
        period = SCAN_MS / 1000 / self.speed
        next_scan = time.perf_counter()
        next_pallet = 0.0
        sim_time = 0.0
        while not self._stop.is_set():
            if sim_time >= next_pallet and self.plant.feed == 0:
                self.plant.feed = 1  # the next pallet arrives on the infeed conveyor
                next_pallet = sim_time + self.feed_every_s
            self.scan_once()
            sim_time += SCAN_MS / 1000
            next_scan += period
            time.sleep(max(0.0, next_scan - time.perf_counter()))


def read_operator_keys(plc: SimulatedPlc) -> None:
    for line in sys.stdin:
        key = line.strip().lower()
        if key == "e":
            plc.estop = True
            print("Emergency stop pressed. r + Enter releases it and resets.")
        elif key == "r":
            plc.release_and_reset()
            print("Reset. The crane recovers its pallet, then press START on the dashboard.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Warehouse demo without PLC hardware")
    parser.add_argument("--port", type=int, default=8080, help="dashboard port (default 8080)")
    parser.add_argument("--speed", type=float, default=1.0, help="time factor (default 1)")
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = parser.parse_args()

    plant = Plant()
    plant.seed(1, 2, 3, 10, 11, 12, 19, 20)
    plant.press("i_Start")
    plc = SimulatedPlc(plant, speed=args.speed)
    plc.start()

    with tempfile.TemporaryDirectory() as tmp:
        service = wms.WarehouseService("127.0.0.1", 1, Path(tmp) / "events.db")
        service.client = S7Client("127.0.0.1", plc.port)
        service.start()
        http = wms.ThreadingHTTPServer(("127.0.0.1", args.port), wms.make_handler(service))
        url = f"http://127.0.0.1:{args.port}"
        print(f"Dashboard: {url}   (Ctrl+C to stop)")
        print("e + Enter: emergency stop    r + Enter: release and reset", flush=True)
        threading.Thread(target=read_operator_keys, args=(plc,), daemon=True).start()
        if not args.no_browser:
            webbrowser.open(url)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping...")
        finally:
            http.server_close()
            service.stop()
            plc.stop()


if __name__ == "__main__":
    main()
