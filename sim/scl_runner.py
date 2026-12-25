"""Run FB_Warehouse_Control straight from the .scl file on a PC.

Translates exactly the SCL subset used by Warehouse_PLC_V20.scl to Python and executes it
scan by scan. This is NOT the Siemens compiler: the block still has to be compiled in TIA Portal.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

SCAN_MS = 20


class Struct:
    """A group of PLC tags; assigning to an undeclared name fails, as in TIA Portal."""

    def __init__(self, values: Dict[str, Any]) -> None:
        self.__dict__.update(values)

    def __setattr__(self, name: str, value: Any) -> None:
        if name not in self.__dict__:
            raise AttributeError(f"Undeclared tag: {name}")
        self.__dict__[name] = value


class SclArray:
    def __init__(self, low: int, high: int) -> None:
        self.low, self.data = low, [0] * (high - low + 1)

    def _index(self, i: int) -> int:
        if not 0 <= i - self.low < len(self.data):
            raise IndexError(f"Array index out of range: {i}")
        return i - self.low

    def __getitem__(self, i: int) -> int:
        return self.data[self._index(i)]

    def __setitem__(self, i: int, value: int) -> None:
        self.data[self._index(i)] = value


class Timer:
    """TON / TOF as defined in IEC 61131-3."""

    def __init__(self, kind: str) -> None:
        self.kind, self.Q, self.elapsed = kind, False, 0

    def __call__(self, IN: bool, PT: int) -> None:  # noqa: N803
        if IN == (self.kind == "TON"):
            self.elapsed = min(self.elapsed + SCAN_MS, PT)
        else:
            self.elapsed = 0
        done = self.elapsed >= PT
        self.Q = done if self.kind == "TON" else (IN or (self.Q and not done))


def _expr(text: str) -> str:
    text = re.sub(r'"DB_Warehouse"\.', "db.", text)
    text = re.sub(r"\bINT_TO_DINT\b", "", text)
    text = re.sub(r"T#(\d+)ms", r"\1", text)
    text = re.sub(r"T#(\d+)s", lambda m: str(int(m[1]) * 1000), text)
    text = re.sub(r"#(\w+)", r"v.\1", text)
    text = text.replace("<>", "!=")
    text = re.sub(r"(?<![<>!:=])=(?!=)", "==", text)
    for scl, py in (("AND", "and"), ("OR", "or"), ("NOT", "not"), ("TRUE", "True"), ("FALSE", "False")):
        text = re.sub(rf"\b{scl}\b", py, text)
    return " ".join(text.split())


def _statements(body: str) -> List[str]:
    """Split the FB body into statements; CASE labels and THEN/DO/OF/ELSE also end one."""
    body = re.sub(r"//[^\n]*", "", body)
    pattern = re.compile(r"\b(?:THEN|DO|OF|ELSE)\b|;|(?<=\d):(?!=)")
    out, pos = [], 0
    for match in pattern.finditer(body):
        end = match.end()
        piece = " ".join(body[pos:end].split())
        if piece and piece != ";":
            out.append(piece)
        pos = end
    if body[pos:].strip():
        raise SyntaxError(f"Unterminated SCL statement: {body[pos:].strip()[:60]}")
    return out


def translate(body: str) -> str:
    lines: List[str] = ["def scan(v, db):"]
    stack: List[str] = []
    depth = 1

    def emit(text: str) -> None:
        lines.append("    " * depth + text)

    for st in _statements(body):
        if m := re.fullmatch(r"IF (.+) THEN", st):
            emit(f"if {_expr(m[1])}:")
            stack.append("IF")
            depth += 1
            emit("pass")
        elif m := re.fullmatch(r"ELSIF (.+) THEN", st):
            depth -= 1
            emit(f"elif {_expr(m[1])}:")
            depth += 1
            emit("pass")
        elif st == "ELSE":
            depth -= 1
            emit("else:")
            depth += 1
            emit("pass")
        elif m := re.fullmatch(r"CASE (.+) OF", st):
            emit(f"_case = {_expr(m[1])}")
            emit("if False:")
            stack.append("CASE")
            depth += 1
            emit("pass")
        elif m := re.fullmatch(r"([\d, ]+):", st):
            if not stack or stack[-1] != "CASE":
                raise SyntaxError(f"Misplaced CASE label: {st}")
            depth -= 1
            emit(f"elif _case in ({m[1]},):")
            depth += 1
            emit("pass")
        elif m := re.fullmatch(r"FOR #(\w+) := (\d+) TO (\d+) DO", st):
            emit(f"for v.{m[1]} in range({m[2]}, {m[3]} + 1):")
            stack.append("FOR")
            depth += 1
        elif m := re.fullmatch(r"END_(IF|CASE|FOR);", st):
            if not stack or stack.pop() != m[1]:
                raise SyntaxError(f"Block mismatch at {st}")
            depth -= 1
        elif st == "EXIT;":
            emit("break")
        elif m := re.fullmatch(r"#(\w+)\((.+)\);", st):
            args = re.sub(r"\b(IN|PT) :=", r"\1 =", m[2])
            args = ", ".join(f"{k.strip()}={_expr(a)}" for k, a in (p.split("=", 1) for p in args.split(", ")))
            emit(f"v.{m[1]}({args})")
        elif m := re.fullmatch(r"(.+?) := (.+);", st):
            emit(f"{_expr(m[1])} = {_expr(m[2])}")
        else:
            raise SyntaxError(f"Unsupported SCL statement: {st}")
    if stack:
        raise SyntaxError(f"Missing END_{stack[-1]}")
    return "\n".join(lines)


def _declarations(block: str) -> Dict[str, Any]:
    values: Dict[str, Any] = {}
    for name, kind, default in re.findall(r"^\s*(\w+)\s*(?:\{[^}]*\})?\s*:\s*([^;:]+?)\s*(?::=\s*([^;]+))?;", block, re.M):
        if m := re.match(r"Array\[(\d+)\.\.(\d+)\]", kind):
            values[name] = SclArray(int(m[1]), int(m[2]))
        elif m := re.match(r"(TON|TOF)_TIME", kind):
            values[name] = Timer(m[1])
        elif kind == "Bool":
            values[name] = default == "TRUE"
        elif kind in ("Int", "DInt"):
            values[name] = int(default or 0)
        else:
            raise SyntaxError(f"Unsupported data type: {name} : {kind}")
    return values


class PlcProgram:
    _compiled: Dict[str, Any] = {}

    def __init__(self, scl_path: Path) -> None:
        source = scl_path.read_text(encoding="utf-8")
        db_text = re.search(r'DATA_BLOCK "DB_Warehouse"(.*?)END_DATA_BLOCK', source, re.S)[1]
        fb_text = re.search(r'FUNCTION_BLOCK "FB_Warehouse_Control"(.*?)END_FUNCTION_BLOCK', source, re.S)[1]
        header, body = fb_text.split("\nBEGIN", 1)
        if source not in self._compiled:
            scope: Dict[str, Any] = {}
            exec(compile(translate(body), scl_path.name, "exec"), scope)  # noqa: S102
            self._compiled[source] = scope["scan"]
        self._scan = self._compiled[source]
        self.db = Struct(_declarations(db_text.split("\nBEGIN", 1)[0]))
        self.fb = Struct(_declarations(re.sub(r"//[^\n]*", "", header)))

    def scan(self) -> None:
        self._scan(self.fb, self.db)
