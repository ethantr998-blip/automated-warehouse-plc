"""Minimal S7 (ISO-on-TCP) server that stands in for the PLC on this PC."""

from __future__ import annotations

import socket
import struct
import sys
import threading
import time


class FakePlc:
    """Answers the part of the S7 protocol that s7_client.py uses; can also fake network trouble."""

    def __init__(self) -> None:
        self.lock = threading.Lock()  # guards db against a scan running at the same time
        self.db = bytearray(354)
        self.mode = "ok"  # ok | hang | reset
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def set_int(self, offset: int, value: int) -> None:
        self.db[offset : offset + 2] = struct.pack(">h", value)

    def get_int(self, offset: int) -> int:
        return struct.unpack_from(">h", self.db, offset)[0]

    def _accept(self) -> None:
        while True:
            conn, _ = self._listener.accept()
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _read(conn: socket.socket, count: int) -> bytes:
        data = b""
        while len(data) < count:
            part = conn.recv(count - len(data))
            if not part:
                raise EOFError
            data += part
        return data

    def _serve(self, conn: socket.socket) -> None:
        try:
            while True:
                header = self._read(conn, 4)
                body = self._read(conn, struct.unpack(">H", header[2:])[0] - 4)
                if self.mode == "hang":
                    time.sleep(1.0)
                    conn.close()
                    return
                if self.mode == "reset":
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0))
                    conn.close()
                    return
                reply = bytes([6, 0xD0, 0, 1, 0, 1, 0]) if body[1] == 0xE0 else self._s7(body[3:])
                conn.sendall(struct.pack(">BBH", 3, 0, len(reply) + 4) + reply)
        except (EOFError, OSError):
            pass

    def _s7(self, pdu: bytes) -> bytes:
        func = pdu[10]
        if func == 0xF0:
            params, data = pdu[10:18], b""
        else:
            length = struct.unpack(">H", pdu[16:18])[0]
            start = int.from_bytes(pdu[21:24], "big") // 8
            if func == 0x04:
                params = b"\x04\x01"
                with self.lock:
                    data = b"\xff\x04" + struct.pack(">H", length * 8) + bytes(self.db[start : start + length])
            else:
                with self.lock:
                    self.db[start : start + length] = pdu[28 : 28 + length]
                params, data = b"\x05\x01", b"\xff"
        head = b"\x32\x03\x00\x00" + pdu[4:6] + struct.pack(">HH", len(params), len(data)) + b"\x00\x00"
        return b"\x02\xf0\x80" + head + params + data
