"""Zero-dependency HTTP + SQLite + S7-1500 Web WMS / SCADA Server.

Connects directly to DB_Warehouse [DB1] on S7-PLCSIM Advanced V7.0
via pure-Python ISO-on-TCP (s7_client.py) and serves a live 54-slot dashboard.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import socket
import sqlite3
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from s7_client import S7Client, S7Error

BASE_DIR = Path(__file__).resolve().parent
INDEX_PATH = BASE_DIR / "index.html"
DEFAULT_DB_PATH = BASE_DIR / "warehouse_wms.db"

STEP_LABELS = {
    0: "Idle, waiting for a command (Bereit)",
    100: "Moving to home position 55 (Grundstellung)",
    110: "Forks left into the load station (Gabel links)",
    120: "Lifting the pallet off the conveyor (Anheben)",
    130: "Retracting forks with the pallet (Einfahren)",
    140: "Travelling to the target cell (Fahrt zum Regal)",
    150: "Forks right into the rack cell (Gabel rechts)",
    160: "Setting the pallet down, booking the cell (Absetzen)",
    170: "Retracting forks from the cell (Einfahren)",
    180: "Returning to home position 55 (Rückfahrt)",
    200: "Travelling to the cell to retrieve (Fahrt zum Regal)",
    210: "Forks right into the rack cell (Gabel rechts)",
    220: "Lifting the pallet, clearing the cell (Anheben)",
    230: "Retracting forks with the pallet (Einfahren)",
    240: "Carrying the pallet home to 55 (Rückfahrt)",
    250: "Waiting for a free unload station (Übergabe)",
    260: "Setting the pallet down at unload (Absetzen)",
    270: "Retracting forks, retrieval done (Einfahren)",
    900: "Held by emergency stop, release and reset (NOT-HALT)",
    905: "Recovery: finishing the interrupted lift",
    907: "Recovery: finishing the interrupted lowering",
    910: "Recovery: retracting forks (Rettungsfahrt)",
    920: "Recovery: homing the crane (Grundstellungsfahrt)",
    930: "Recovery: waiting to discharge (Ausschleusung)",
    940: "Recovery: setting the pallet down (Absetzen)",
    950: "Recovery: acknowledging the fault (Fehler quittieren)",
}

FAULT_LABELS = {
    0: "No fault (OK)",
    1: "Emergency stop active (NOT-HALT aktiv)",
    2: "Warehouse full, 54/54 cells (Lager voll)",
    3: "Requested cell or warehouse is empty (Fach leer)",
    4: "Invalid cell number (Ungültiges Fach)",
    5: "Requested cell is occupied (Fach belegt)",
}

CMD_STORE = 1
CMD_RETRIEVE_SLOT = 2
CMD_RETRIEVE_FIFO = 3
CMD_START = 10
CMD_STOP = 11
CMD_RESET = 12
CMD_CLEAR_DB = 13

HOST_RE = re.compile(r"^[a-zA-Z0-9._-]{1,253}$")


class EventStore:
    """Thread-safe SQLite logger for warehouse movements and operator actions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                event_type TEXT NOT NULL,
                slot INTEGER,
                message TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    def log(self, event_type: str, message: str, slot: Optional[int] = None) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, event_type, slot, message) VALUES (?, ?, ?, ?)",
                (ts, event_type, slot, message),
            )
            self._conn.commit()

    def recent(self, limit: int = 40) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, event_type, slot, message FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {"id": r[0], "ts": r[1], "event_type": r[2], "slot": r[3], "message": r[4]}
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class WarehouseService:
    """Manages PLC polling thread, telemetry snapshot, commands, and event log."""

    def __init__(
        self,
        plc_ip: str = "192.168.0.1",
        db_num: int = 1,
        sqlite_path: Path = DEFAULT_DB_PATH,
    ) -> None:
        self.plc_ip = plc_ip
        self.db_num = db_num
        self.client = S7Client(host=plc_ip, port=102, rack=0, slot=1, timeout=1.5)
        self.events = EventStore(sqlite_path)
        self._state_lock = threading.Lock()
        self._cmd_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._force_reconnect = threading.Event()

        self._connected = False
        self._last_error: Optional[str] = "Waiting for the PLC connection..."
        self._last_poll_ts: Optional[str] = None
        self._snapshot: Optional[Dict[str, Any]] = None
        self._prev_slots: Optional[List[int]] = None
        self._prev_order_seq: int = 0
        self._prev_fault: int = 0
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="s7-poller")

    def start(self) -> None:
        self.events.log("SYSTEM", f"Web WMS started (target PLC {self.plc_ip}, DB{self.db_num})")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=2.0)
        self.client.disconnect()
        self.events.close()

    def reconfigure(self, host: str, db_num: int) -> None:
        if not HOST_RE.match(host):
            raise ValueError("Invalid IP address or hostname")
        if not (1 <= db_num <= 65535):
            raise ValueError("DB number must be 1..65535")
        with self._cmd_lock:
            self.plc_ip = host
            self.db_num = db_num
            self.client.disconnect()
            self.client = S7Client(host=host, port=102, rack=0, slot=1, timeout=1.5)
            self._prev_slots = None
            self._prev_fault = 0
            with self._state_lock:
                self._connected = False
                self._snapshot = None  # numbers of the previous PLC must not stay on screen
                self._last_poll_ts = None
                self._last_error = f"Reconnecting to {host} (DB{db_num})..."
            self._force_reconnect.set()
        self.events.log("CONFIG", f"PLC configuration changed to {host} / DB{db_num}")

    def _poll_loop(self) -> None:
        next_connect_at = 0.0
        while not self._stop_event.is_set():
            if self._force_reconnect.is_set():
                self._force_reconnect.clear()
                next_connect_at = 0.0

            if not self.client.connected:
                now = time.monotonic()
                if now < next_connect_at:
                    self._stop_event.wait(0.2)
                    continue
                try:
                    with self._cmd_lock:
                        self.client.connect()
                        with self._state_lock:
                            self._connected = True
                            self._last_error = None
                    self.events.log("CONN", f"Connected to the PLC ({self.plc_ip}, DB{self.db_num})")
                except S7Error as exc:
                    with self._state_lock:
                        self._connected = False
                        self._last_error = str(exc)
                    next_connect_at = time.monotonic() + 2.0
                    self._stop_event.wait(0.2)
                    continue

            try:
                # Publish under _cmd_lock so reconfigure() cannot slip in between and
                # have the previous PLC's numbers shown again afterwards.
                with self._cmd_lock:
                    snap = self.client.read_warehouse_db(self.db_num)
                    self._handle_transitions(snap)
                    with self._state_lock:
                        self._connected = True
                        self._last_error = None
                        self._snapshot = snap
                        self._last_poll_ts = datetime.now().strftime("%H:%M:%S")
            except S7Error as exc:
                with self._state_lock:
                    was_connected = self._connected
                    self._connected = False
                    self._last_error = str(exc)
                if was_connected:
                    self.events.log("CONN", f"PLC connection lost: {exc}")
                next_connect_at = time.monotonic() + 2.0

            self._stop_event.wait(0.25)

    def _handle_transitions(self, snap: Dict[str, Any]) -> None:
        slots = snap["slots"]
        # OrderSeq only counts up while the warehouse works; it drops when the inventory
        # is cleared or the DB is downloaded again. No pallet was moved in that case.
        inventory_reset = snap["order_seq"] < self._prev_order_seq
        if self._prev_slots is not None and inventory_reset:
            self.events.log(
                "SYSTEM", f"Inventory was reset ({sum(self._prev_slots)} booked cells removed)"
            )
        elif self._prev_slots is not None:
            for idx in range(54):
                old_v = self._prev_slots[idx]
                new_v = slots[idx]
                if old_v == 0 and new_v == 1:
                    self.events.log("STORE", f"Pallet stored in cell #{idx + 1}", slot=idx + 1)
                elif old_v == 1 and new_v == 0:
                    self.events.log("RETRIEVE", f"Pallet retrieved from cell #{idx + 1}", slot=idx + 1)
        self._prev_slots = list(slots)
        self._prev_order_seq = snap["order_seq"]

        fault = snap["fault_code"]
        if fault != self._prev_fault:
            if fault > 0:
                msg = FAULT_LABELS.get(fault, f"Fault #{fault}")
                self.events.log("FAULT", f"Alarm: {msg}")
            elif self._prev_fault > 0:
                self.events.log("RECOVERY", "Fault cleared, system ready")
            self._prev_fault = fault

    def get_state(self) -> Dict[str, Any]:
        with self._state_lock:
            snap = dict(self._snapshot) if self._snapshot is not None else None
            connected = self._connected
            last_error = self._last_error
            last_poll_ts = self._last_poll_ts

        if snap is not None:
            snap["step_label"] = STEP_LABELS.get(
                snap["current_step"], f"Step {snap['current_step']}"
            )
            snap["fault_label"] = FAULT_LABELS.get(
                snap["fault_code"], f"Fault code {snap['fault_code']}"
            )

        return {
            "connected": connected,
            "plc_ip": self.plc_ip,
            "db_num": self.db_num,
            "last_error": last_error,
            "last_poll_ts": last_poll_ts,
            "data": snap,
            "events": self.events.recent(40),
        }

    def _check_motion_allowed(self) -> str:
        """Refuse crane commands the PLC would ignore. Caller must hold _cmd_lock.

        Returns a note for the operator when the new command replaces a waiting one.
        """
        snap = self.client.read_warehouse_db(self.db_num)
        if snap["fault_active"]:
            label = FAULT_LABELS.get(snap["fault_code"], f"Fault code {snap['fault_code']}")
            raise ValueError(f"PLC reports a fault: {label}. Fix it, then press RESET first")
        if not snap["system_running"]:
            raise ValueError("System is stopped. Press START before storing or retrieving")
        if snap["web_cmd"] in (CMD_RETRIEVE_SLOT, CMD_RETRIEVE_FIFO):
            raise ValueError("The previous retrieval is still waiting for the crane")
        return " (replaces the scheduled store)" if snap["web_cmd"] == CMD_STORE else ""

    def execute_command(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        action = str(payload.get("action", "")).strip().lower()
        raw_slot = payload.get("slot", 0)

        if action == "set_autostore":
            enabled = payload.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError("Parameter 'enabled' must be a boolean")
            if not self.client.connected:
                raise S7Error("PLC is not connected")
            with self._cmd_lock:
                self.client.set_auto_store(enabled, db_num=self.db_num)
            label = "ON" if enabled else "OFF"
            self.events.log("CMD", f"Auto-store switched {label}")
            return {"ok": True, "message": f"Auto-store {label}"}

        if action in ("start", "stop", "reset", "clear_db", "retrieve_fifo"):
            cmd_map = {
                "start": (CMD_START, "START sent"),
                "stop": (CMD_STOP, "STOP sent (finishes the running cycle)"),
                "reset": (CMD_RESET, "RESET / home sent"),
                "clear_db": (CMD_CLEAR_DB, "Inventory cleared (cells 1..54)"),
                "retrieve_fifo": (CMD_RETRIEVE_FIFO, "FIFO retrieval requested (oldest pallet)"),
            }
            cmd_code, msg = cmd_map[action]
            if not self.client.connected:
                raise S7Error("PLC is not connected")
            with self._cmd_lock:
                if action == "retrieve_fifo":
                    msg += self._check_motion_allowed()
                elif action == "clear_db":
                    # The PLC only clears the inventory in step 0 and drops the command otherwise.
                    step = self.client.read_warehouse_db(self.db_num)["current_step"]
                    if step != 0:
                        raise ValueError(
                            f"Crane is busy (step {step}), so the PLC would ignore the reset. Wait for step 0"
                        )
                self.client.send_web_command(cmd_code, target_slot=0, db_num=self.db_num)
            self.events.log("CMD", msg)
            return {"ok": True, "message": msg}

        if action in ("store", "retrieve_slot"):
            if isinstance(raw_slot, bool) or not isinstance(raw_slot, int):
                raise ValueError("Parameter 'slot' must be an integer 0..54")
            if action == "store" and not (0 <= raw_slot <= 54):
                raise ValueError("Store cell must be 0..54")
            if action == "retrieve_slot" and not (1 <= raw_slot <= 54):
                raise ValueError("Retrieve cell must be 1..54")
            if not self.client.connected:
                raise S7Error("PLC is not connected")

            cmd_code = CMD_STORE if action == "store" else CMD_RETRIEVE_SLOT
            with self._cmd_lock:
                note = self._check_motion_allowed()
                self.client.send_web_command(cmd_code, target_slot=raw_slot, db_num=self.db_num)
            if action == "store":
                msg = (
                    f"Next pallet scheduled for cell #{raw_slot}"
                    if raw_slot > 0
                    else "Store requested, PLC picks the cell"
                )
            else:
                msg = f"Retrieval requested for cell #{raw_slot}"
            msg += note
            self.events.log("CMD", msg, slot=raw_slot if raw_slot > 0 else None)
            return {"ok": True, "message": msg}

        raise ValueError(f"Unsupported command: '{action}'")


def _is_local_host_header(host_header: str) -> bool:
    """Accept only IP addresses, localhost and this PC's name (blocks DNS rebinding)."""
    try:
        name = (urlsplit(f"//{host_header}").hostname or "").lower()
    except ValueError:
        return False
    if name in ("localhost", socket.gethostname().lower()):
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def make_handler(service: WarehouseService):
    class WMSHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep console clean during 300ms UI polling

        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length < 0 or length > 65536:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Invalid JSON") from exc
            if not isinstance(obj, dict):
                raise ValueError("JSON body must be an object")
            return obj

        def _is_trusted_request(self) -> bool:
            """Only this dashboard may send commands, not another site open in the browser."""
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            return (
                self.headers.get_content_type() == "application/json"
                and _is_local_host_header(host)
                and (origin is None or origin.lower() == f"http://{host}".lower())
            )

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/" or path == "/index.html":
                if not INDEX_PATH.exists():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "index.html is missing"})
                    return
                content = INDEX_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if path == "/api/state":
                self._send_json(HTTPStatus.OK, service.get_state())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if not self._is_trusted_request():
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "Rejected: request does not come from this dashboard"},
                )
                return

            if path == "/api/command":
                try:
                    result = service.execute_command(body)
                    self._send_json(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except S7Error as exc:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)})
                return

            if path == "/api/config":
                host = str(body.get("host", "")).strip()
                db_num = body.get("db_num")
                if isinstance(db_num, bool) or not isinstance(db_num, int):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "Parameter 'db_num' must be an integer"},
                    )
                    return
                try:
                    service.reconfigure(host, db_num)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": f"Connecting to {host} (DB{db_num})"},
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

    return WMSHandler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Automated Warehouse Web WMS Server")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="HTTP port (default 8080)")
    parser.add_argument("--plc-ip", default="192.168.0.1", help="S7-1500 PLC IP (default 192.168.0.1)")
    parser.add_argument("--db", type=int, default=1, help="DB_Warehouse number (default 1)")
    parser.add_argument("--sqlite", default=str(DEFAULT_DB_PATH), help="Path to SQLite event log DB")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    service = WarehouseService(
        plc_ip=args.plc_ip,
        db_num=args.db,
        sqlite_path=Path(args.sqlite),
    )
    service.start()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(service))
    print(f"=== Automated Warehouse Web WMS ===")
    print(f"Web UI : http://{args.host}:{args.port}")
    print(f"PLC    : {args.plc_ip}:102 (DB{args.db})")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Web WMS...")
    finally:
        server.server_close()
        service.stop()


if __name__ == "__main__":
    main()
