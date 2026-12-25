"""Web WMS tests against a stand-in S7 PLC on this PC (no PLCSIM needed).

Run:  python tests/test_wms_server.py
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT), str(ROOT / "web")]

import server as wms  # noqa: E402
from s7_client import S7Client, S7Error  # noqa: E402
from sim.s7_server import FakePlc  # noqa: E402

RUNNING_BIT = 1 << 1
FAULT_BIT = 1 << 3


class WmsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.plc = FakePlc()
        self.plc.db[128] = RUNNING_BIT
        self._tmp = tempfile.TemporaryDirectory()
        self.service = wms.WarehouseService("127.0.0.1", 1, Path(self._tmp.name) / "events.db")
        self.service.client = S7Client("127.0.0.1", self.plc.port, timeout=0.4)
        self.service.start()
        self.http = wms.ThreadingHTTPServer(("127.0.0.1", 0), wms.make_handler(self.service))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.wait_until(lambda: self.service.get_state()["connected"])

    def tearDown(self) -> None:
        self.http.shutdown()
        self.http.server_close()
        self.service.stop()
        self._tmp.cleanup()

    def wait_until(self, check, timeout: float = 6.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.05)
        self.fail("Timed out")

    def post(self, path: str, payload: dict, **headers: str):
        url = f"http://127.0.0.1:{self.http.server_port}{path}"
        all_headers = {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=all_headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.load(res)
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.load(err)

    # --- Losing the PLC connection -------------------------------------------
    def check_recovers_from(self, mode: str) -> None:
        self.plc.mode = mode
        self.wait_until(lambda: not self.service.get_state()["connected"])
        self.plc.mode = "ok"
        self.wait_until(lambda: self.service.get_state()["connected"])
        self.plc.set_int(108, 7)
        self.wait_until(lambda: self.service.get_state()["data"]["total_stored"] == 7)

    def test_recovers_after_timeout(self) -> None:
        self.check_recovers_from("hang")

    def test_recovers_after_connection_reset(self) -> None:
        self.check_recovers_from("reset")

    def test_command_during_network_loss_returns_error(self) -> None:
        client = S7Client("127.0.0.1", self.plc.port, timeout=0.4)
        client.connect()
        self.plc.mode = "reset"
        with self.assertRaises(S7Error):
            client.send_web_command(wms.CMD_START)

    # --- Event log and displayed numbers -------------------------------------
    def fill_slots(self, *slots: int) -> None:
        for order, slot in enumerate(slots, start=1):
            self.plc.set_int((slot - 1) * 2, 1)
            self.plc.db[124:128] = struct.pack(">i", order)
        self.plc.set_int(108, len(slots))
        self.wait_until(lambda: (self.service.get_state()["data"] or {}).get("total_stored") == len(slots))

    def events(self, event_type: str) -> list:
        return [e for e in self.service.events.recent(200) if e["event_type"] == event_type]

    def test_real_retrieve_is_still_logged(self) -> None:
        self.fill_slots(1, 2, 3)
        self.plc.set_int(2, 0)
        self.wait_until(lambda: self.events("RETRIEVE"))
        self.assertEqual([e["slot"] for e in self.events("RETRIEVE")], [2])

    def test_clearing_inventory_is_not_logged_as_retrieves(self) -> None:
        self.fill_slots(*range(1, 31))
        self.plc.db[0:128] = bytes(128)  # PLC cleared the inventory: all cells and OrderSeq are 0
        self.wait_until(lambda: self.service.get_state()["data"]["total_stored"] == 0)
        self.assertEqual(self.events("RETRIEVE"), [])
        resets = [e["message"] for e in self.events("SYSTEM") if "30 booked cells" in e["message"]]
        self.assertEqual(len(resets), 1)
        self.plc.set_int(0, 1)
        self.plc.db[124:128] = struct.pack(">i", 1)
        self.wait_until(lambda: any(e["slot"] == 1 for e in self.events("STORE")[:1]))

    def test_log_lines_carry_the_date(self) -> None:
        ts = self.service.events.recent(1)[0]["ts"]
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertLess(abs((datetime.now() - datetime.fromisoformat(ts)).total_seconds()), 60)

    def test_changing_plc_drops_old_numbers_until_connected(self) -> None:
        self.fill_slots(1, 2, 3)
        self.assertEqual(self.post("/api/config", {"host": "127.0.0.2", "db_num": 1})[0], 200)
        for _ in range(5):
            state = self.service.get_state()
            self.assertEqual((state["connected"], state["data"], state["last_poll_ts"]), (False, None, None))
            time.sleep(0.1)
        other = FakePlc()
        other.set_int(20, 1)
        other.set_int(108, 1)
        self.service.client = S7Client("127.0.0.1", other.port, timeout=0.4)
        self.wait_until(lambda: self.service.get_state()["data"])
        self.assertEqual(self.service.get_state()["data"]["total_stored"], 1)
        self.assertEqual(self.events("RETRIEVE"), [], "a different PLC must not be compared with the old inventory")

    def test_read_in_progress_cannot_bring_old_numbers_back(self) -> None:
        self.fill_slots(1, 2, 3)
        reading = threading.Event()
        original = self.service._handle_transitions

        def slow(snap) -> None:
            reading.set()
            time.sleep(0.4)
            original(snap)

        self.service._handle_transitions = slow
        reading.wait(3)
        self.service.reconfigure("127.0.0.2", 1)
        time.sleep(0.6)
        self.assertIsNone(self.service.get_state()["data"])

    # --- Other websites must not control the PLC -----------------------------
    def test_same_origin_command_is_accepted(self) -> None:
        origin = f"http://127.0.0.1:{self.http.server_port}"
        status, _ = self.post("/api/command", {"action": "start"}, Origin=origin)
        self.assertEqual((status, self.plc.get_int(116)), (200, wms.CMD_START))

    def test_foreign_requests_are_rejected(self) -> None:
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Content_Type": "text/plain"},
            {"Host": "evil.example:8080"},
        ):
            for path, payload in (
                ("/api/command", {"action": "start"}),
                ("/api/config", {"host": "10.0.0.9", "db_num": 1}),
            ):
                with self.subTest(headers=headers, path=path):
                    self.assertEqual(self.post(path, payload, **headers)[0], 403)
        self.assertEqual(self.plc.get_int(116), 0)
        self.assertEqual(self.service.plc_ip, "127.0.0.1")

    # --- No false success messages -------------------------------------------
    def test_motion_commands_need_running_system(self) -> None:
        self.plc.db[128] = 0
        for payload in ({"action": "store", "slot": 3}, {"action": "retrieve_slot", "slot": 3}, {"action": "retrieve_fifo"}):
            with self.subTest(payload=payload):
                status, body = self.post("/api/command", payload)
                self.assertEqual(status, 400)
                self.assertIn("START", body["error"])
        self.assertEqual(self.plc.get_int(116), 0)

    def test_motion_commands_are_refused_while_fault_active(self) -> None:
        self.plc.db[128] = RUNNING_BIT | FAULT_BIT
        status, body = self.post("/api/command", {"action": "retrieve_fifo"})
        self.assertEqual((status, self.plc.get_int(116)), (400, 0))
        self.assertIn("RESET", body["error"])

    def test_second_retrieve_is_refused_while_one_is_waiting(self) -> None:
        self.assertEqual(self.post("/api/command", {"action": "retrieve_slot", "slot": 5})[0], 200)
        self.assertEqual(self.post("/api/command", {"action": "retrieve_slot", "slot": 9})[0], 400)
        self.assertEqual((self.plc.get_int(116), self.plc.get_int(118)), (wms.CMD_RETRIEVE_SLOT, 5))

    def test_operator_is_told_when_a_scheduled_store_is_replaced(self) -> None:
        self.assertNotIn("replaces", self.post("/api/command", {"action": "store", "slot": 5})[1]["message"])
        status, body = self.post("/api/command", {"action": "retrieve_slot", "slot": 9})
        self.assertEqual(status, 200)
        self.assertIn("replaces the scheduled store", body["message"])

    def test_clear_db_is_refused_while_crane_is_moving(self) -> None:
        self.plc.set_int(110, 140)
        self.assertEqual(self.post("/api/command", {"action": "clear_db"})[0], 400)
        self.plc.set_int(110, 0)
        self.assertEqual(self.post("/api/command", {"action": "clear_db"})[0], 200)
        self.assertEqual(self.plc.get_int(116), wms.CMD_CLEAR_DB)

    def test_stop_is_never_blocked(self) -> None:
        self.plc.set_int(110, 140)
        self.plc.set_int(116, wms.CMD_RETRIEVE_SLOT)
        self.plc.db[128] = FAULT_BIT
        self.assertEqual(self.post("/api/command", {"action": "stop"})[0], 200)
        self.assertEqual(self.plc.get_int(116), wms.CMD_STOP)


if __name__ == "__main__":
    unittest.main(verbosity=2)
