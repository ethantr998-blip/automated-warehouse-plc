"""Pure-Python Siemens S7 ISO-on-TCP (RFC 1006 / S7comm) client.

Standard library only — zero external dependencies.
Supports connecting to S7-1500 / S7-PLCSIM Advanced (with PUT/GET enabled)
and reading/writing non-optimized Data Blocks such as DB_Warehouse [DB1].
"""

from __future__ import annotations

import socket
import struct
import threading
from typing import Any, Dict, List

DB_WAREHOUSE_SIZE = 354
MAX_READ_CHUNK = 180
MAX_WRITE_CHUNK = 180

# S7 error return codes for individual data items
_ITEM_RET_OK = 0xFF
_ITEM_RET_MAP = {
    0x01: "Hardware fault",
    0x03: "Accessing the object not allowed (check PUT/GET permission)",
    0x05: "Invalid address (out of range)",
    0x06: "Data type not supported",
    0x07: "Data type inconsistent",
    0x0A: "Object does not exist (check DB number)",
}


class S7Error(RuntimeError):
    """Raised on ISO-on-TCP / S7comm protocol or connection errors."""


def _build_tpkt(payload: bytes) -> bytes:
    total_len = 4 + len(payload)
    return struct.pack(">BBH", 0x03, 0x00, total_len) + payload


def _build_cotp_cr(src_tsap: int, dst_tsap: int) -> bytes:
    cotp = bytes([
        0x11, 0xE0,  # Length = 17, PDU type = CR
        0x00, 0x00,  # Destination reference
        0x00, 0x01,  # Source reference
        0x00,        # Class 0
        0xC0, 0x01, 0x0A,  # TPDU size = 1024 bytes
        0xC1, 0x02, (src_tsap >> 8) & 0xFF, src_tsap & 0xFF,
        0xC2, 0x02, (dst_tsap >> 8) & 0xFF, dst_tsap & 0xFF,
    ])
    return _build_tpkt(cotp)


def _build_cotp_dt(s7_pdu: bytes) -> bytes:
    return _build_tpkt(bytes([0x02, 0xF0, 0x80]) + s7_pdu)


def _build_setup_comm(pdu_ref: int, pdu_size: int = 480) -> bytes:
    params = struct.pack(">BBHHH", 0xF0, 0x00, 1, 1, pdu_size)
    header = struct.pack(">BBHHHH", 0x32, 0x01, 0x0000, pdu_ref & 0xFFFF, len(params), 0)
    return _build_cotp_dt(header + params)


def _encode_bit_addr(byte_offset: int) -> bytes:
    bit_addr = byte_offset * 8
    return bytes([(bit_addr >> 16) & 0xFF, (bit_addr >> 8) & 0xFF, bit_addr & 0xFF])


def _build_read_db_packet(pdu_ref: int, db_num: int, start: int, length: int) -> bytes:
    if length <= 0 or length > MAX_READ_CHUNK:
        raise ValueError(f"Read chunk length must be 1..{MAX_READ_CHUNK}, got {length}")
    item = (
        bytes([0x12, 0x0A, 0x10, 0x02])
        + struct.pack(">HH", length, db_num)
        + bytes([0x84])
        + _encode_bit_addr(start)
    )
    params = bytes([0x04, 0x01]) + item
    header = struct.pack(">BBHHHH", 0x32, 0x01, 0x0000, pdu_ref & 0xFFFF, len(params), 0)
    return _build_cotp_dt(header + params)


def _build_write_db_packet(pdu_ref: int, db_num: int, start: int, data: bytes) -> bytes:
    length = len(data)
    if length <= 0 or length > MAX_WRITE_CHUNK:
        raise ValueError(f"Write chunk length must be 1..{MAX_WRITE_CHUNK}, got {length}")
    item = (
        bytes([0x12, 0x0A, 0x10, 0x02])
        + struct.pack(">HH", length, db_num)
        + bytes([0x84])
        + _encode_bit_addr(start)
    )
    params = bytes([0x05, 0x01]) + item
    data_item = struct.pack(">BBH", 0x00, 0x04, length * 8) + data
    header = struct.pack(">BBHHHH", 0x32, 0x01, 0x0000, pdu_ref & 0xFFFF, len(params), len(data_item))
    return _build_cotp_dt(header + params + data_item)


def parse_warehouse_bytes(raw: bytes) -> Dict[str, Any]:
    """Parse exact 354-byte non-optimized DB_Warehouse [DB1] snapshot.

    Verified against TIA Portal V20 Offset column:
      0..107   Slots[1..54]          (54 x Int, 2B each)
      108      TotalStored           (Int)
      110      CurrentStep           (Int)
      112      ActiveSlot            (Int)
      114      FaultCode             (Int)
      116      Web_Cmd               (Int)
      118      Web_TargetSlot        (Int)
      120      TargetPosition        (DInt)
      124      OrderSeq              (DInt)
      128.0..7 AutoStoreEnable, SystemRunning, ModeAuto, FaultActive,
               EStopActive, CraneBusy, BoxAtEntry, BoxAtLoad
      129.0..7 BoxAtUnload, BoxAtExit, CraneMovingX, CraneMovingZ,
               ForkAtLeft, ForkAtMiddle, ForkAtRight, LiftActive
      130..345 SlotOrder[1..54]      (54 x DInt, 4B each)
      346      Stats_StoredCount     (DInt)
      350      Stats_RetrievedCount  (DInt)
    """
    if len(raw) < DB_WAREHOUSE_SIZE:
        raise ValueError(f"Expected at least {DB_WAREHOUSE_SIZE} bytes, got {len(raw)}")

    slots: List[int] = list(struct.unpack_from(">54h", raw, 0))
    total_stored, current_step, active_slot, fault_code, web_cmd, web_target_slot = struct.unpack_from(
        ">6h", raw, 108
    )
    target_position, order_seq = struct.unpack_from(">2i", raw, 120)
    b128 = raw[128]
    b129 = raw[129]
    slot_order: List[int] = list(struct.unpack_from(">54i", raw, 130))
    stats_stored, stats_retrieved = struct.unpack_from(">2i", raw, 346)

    return {
        "slots": slots,
        "slot_order": slot_order,
        "total_stored": total_stored,
        "current_step": current_step,
        "active_slot": active_slot,
        "fault_code": fault_code,
        "web_cmd": web_cmd,
        "web_target_slot": web_target_slot,
        "target_position": target_position,
        "order_seq": order_seq,
        "auto_store_enable": bool(b128 & (1 << 0)),
        "system_running": bool(b128 & (1 << 1)),
        "mode_auto": bool(b128 & (1 << 2)),
        "fault_active": bool(b128 & (1 << 3)),
        "estop_active": bool(b128 & (1 << 4)),
        "crane_busy": bool(b128 & (1 << 5)),
        "box_at_entry": bool(b128 & (1 << 6)),
        "box_at_load": bool(b128 & (1 << 7)),
        "box_at_unload": bool(b129 & (1 << 0)),
        "box_at_exit": bool(b129 & (1 << 1)),
        "crane_moving_x": bool(b129 & (1 << 2)),
        "crane_moving_z": bool(b129 & (1 << 3)),
        "fork_at_left": bool(b129 & (1 << 4)),
        "fork_at_middle": bool(b129 & (1 << 5)),
        "fork_at_right": bool(b129 & (1 << 6)),
        "lift_active": bool(b129 & (1 << 7)),
        "stats_stored_count": stats_stored,
        "stats_retrieved_count": stats_retrieved,
    }


class S7Client:
    """Thread-safe Siemens S7 ISO-on-TCP client."""

    def __init__(
        self,
        host: str = "192.168.0.1",
        port: int = 102,
        rack: int = 0,
        slot: int = 1,
        timeout: float = 2.0,
    ) -> None:
        self.host = host
        self.port = port
        self.rack = rack
        self.slot = slot
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._pdu_ref = 0
        self._pdu_size = 480
        self._lock = threading.RLock()

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._sock is not None

    def _next_ref(self) -> int:
        self._pdu_ref = (self._pdu_ref + 1) & 0xFFFF
        return self._pdu_ref

    def _recv_exact(self, sock: socket.socket, count: int) -> bytes:
        chunks: List[bytes] = []
        remaining = count
        while remaining > 0:
            part = sock.recv(remaining)
            if not part:
                raise S7Error("Connection closed by PLC")
            chunks.append(part)
            remaining -= len(part)
        return b"".join(chunks)

    def _recv_tpkt(self, sock: socket.socket) -> bytes:
        header = self._recv_exact(sock, 4)
        version, reserved, total_len = struct.unpack(">BBH", header)
        if version != 0x03 or reserved != 0x00 or total_len < 7:
            raise S7Error(f"Invalid TPKT header: {header.hex()}")
        return self._recv_exact(sock, total_len - 4)

    def _recv_s7_ack(self, sock: socket.socket) -> bytes:
        cotp = self._recv_tpkt(sock)
        if len(cotp) < 3 or cotp[1] != 0xF0:
            raise S7Error(f"Unexpected COTP response: {cotp[:4].hex()}")
        cotp_hdr_len = cotp[0] + 1
        s7 = cotp[cotp_hdr_len:]
        if len(s7) < 12 or s7[0] != 0x32 or s7[1] != 0x03:
            raise S7Error(f"Invalid S7 Ack_Data PDU: {s7[:12].hex()}")
        err_class, err_code = s7[10], s7[11]
        if err_class != 0 or err_code != 0:
            raise S7Error(f"S7 protocol error class=0x{err_class:02X} code=0x{err_code:02X}")
        return s7

    def connect(self) -> None:
        with self._lock:
            self.disconnect()
            rack_slot = ((self.rack & 0x07) << 5) | (self.slot & 0x1F)
            tsap_candidates = [
                (0x0100, (0x01 << 8) | rack_slot),  # PG connection (S7-1500 default)
                (0x0100, (0x02 << 8) | rack_slot),  # OP connection fallback
            ]
            last_err: Exception | None = None
            for src_tsap, dst_tsap in tsap_candidates:
                sock: socket.socket | None = None
                try:
                    sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                    sock.settimeout(self.timeout)
                    sock.sendall(_build_cotp_cr(src_tsap, dst_tsap))
                    cc = self._recv_tpkt(sock)
                    if len(cc) < 2 or cc[1] != 0xD0:
                        raise S7Error(f"COTP connection rejected: {cc[:4].hex()}")
                    sock.sendall(_build_setup_comm(self._next_ref(), 480))
                    s7 = self._recv_s7_ack(sock)
                    if len(s7) >= 20:
                        self._pdu_size = struct.unpack_from(">H", s7, 18)[0]
                    self._sock = sock
                    return
                except OSError as exc:
                    last_err = exc
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass
                except S7Error as exc:
                    last_err = exc
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass
            raise S7Error(f"Cannot connect to S7 PLC {self.host}:{self.port} ({last_err})")

    def disconnect(self) -> None:
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _require_sock(self) -> socket.socket:
        if self._sock is None:
            raise S7Error("PLC not connected")
        return self._sock

    def read_db(self, db_num: int, start: int, size: int) -> bytes:
        if db_num < 1 or start < 0 or size < 1:
            raise ValueError("Invalid DB read parameters")
        with self._lock:
            sock = self._require_sock()
            out = bytearray()
            offset = start
            remaining = size
            try:
                while remaining > 0:
                    chunk = min(remaining, MAX_READ_CHUNK)
                    sock.sendall(_build_read_db_packet(self._next_ref(), db_num, offset, chunk))
                    s7 = self._recv_s7_ack(sock)
                    param_len = struct.unpack_from(">H", s7, 6)[0]
                    data_off = 12 + param_len
                    if data_off + 4 > len(s7):
                        raise S7Error("Truncated S7 Read response")
                    ret_code = s7[data_off]
                    if ret_code != _ITEM_RET_OK:
                        msg = _ITEM_RET_MAP.get(ret_code, f"0x{ret_code:02X}")
                        raise S7Error(f"DB{db_num} read failed at byte {offset}: {msg}")
                    tsize = s7[data_off + 1]
                    raw_len = struct.unpack_from(">H", s7, data_off + 2)[0]
                    byte_len = raw_len // 8 if tsize in (0x03, 0x04, 0x05) else raw_len
                    payload = s7[data_off + 4 : data_off + 4 + byte_len]
                    if len(payload) != chunk:
                        raise S7Error(f"Short read from DB{db_num}: expected {chunk} B, got {len(payload)} B")
                    out.extend(payload)
                    offset += chunk
                    remaining -= chunk
            except OSError as exc:
                self.disconnect()
                raise S7Error(f"Lost connection to PLC while reading DB{db_num}: {exc}") from exc
            except S7Error:
                self.disconnect()
                raise
            return bytes(out)

    def write_db(self, db_num: int, start: int, data: bytes) -> None:
        if db_num < 1 or start < 0 or not data:
            raise ValueError("Invalid DB write parameters")
        with self._lock:
            sock = self._require_sock()
            offset = start
            pos = 0
            try:
                while pos < len(data):
                    chunk = data[pos : pos + MAX_WRITE_CHUNK]
                    sock.sendall(_build_write_db_packet(self._next_ref(), db_num, offset, chunk))
                    s7 = self._recv_s7_ack(sock)
                    param_len = struct.unpack_from(">H", s7, 6)[0]
                    data_off = 12 + param_len
                    if data_off >= len(s7):
                        raise S7Error("Truncated S7 Write response")
                    ret_code = s7[data_off]
                    if ret_code != _ITEM_RET_OK:
                        msg = _ITEM_RET_MAP.get(ret_code, f"0x{ret_code:02X}")
                        raise S7Error(f"DB{db_num} write failed at byte {offset}: {msg}")
                    offset += len(chunk)
                    pos += len(chunk)
            except OSError as exc:
                self.disconnect()
                raise S7Error(f"Lost connection to PLC while writing DB{db_num}: {exc}") from exc
            except S7Error:
                self.disconnect()
                raise

    def read_warehouse_db(self, db_num: int = 1) -> Dict[str, Any]:
        raw = self.read_db(db_num, 0, DB_WAREHOUSE_SIZE)
        return parse_warehouse_bytes(raw)

    def send_web_command(self, cmd: int, target_slot: int = 0, db_num: int = 1) -> None:
        """Write Web_Cmd (116) and Web_TargetSlot (118) in one telegram.

        A retrieve may stay pending in Web_Cmd, so the PLC must never see the old
        command combined with the new target slot.
        """
        if not (0 <= target_slot <= 54):
            raise ValueError("target_slot must be 0..54")
        self.write_db(db_num, 116, struct.pack(">hh", cmd, target_slot))

    def set_auto_store(self, enabled: bool, db_num: int = 1) -> None:
        """Toggle AutoStoreEnable bit (byte 128, bit 0) safely."""
        with self._lock:
            current = self.read_db(db_num, 128, 1)[0]
            updated = (current | 0x01) if enabled else (current & ~0x01)
            self.write_db(db_num, 128, bytes([updated]))
