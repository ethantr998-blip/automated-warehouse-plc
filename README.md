# Automated Warehouse · Siemens S7-1500

[![tests](https://github.com/ethantr998-blip/automated-warehouse-plc/actions/workflows/tests.yml/badge.svg)](https://github.com/ethantr998-blip/automated-warehouse-plc/actions/workflows/tests.yml)

PLC program for a 54-cell high-bay warehouse (*Hochregallager*), written in Siemens SCL, with a live web dashboard that talks to the PLC over the S7 protocol.

![Dashboard while the PLC program stores pallets](docs/images/dashboard.gif)

*Recorded from `run_demo.py`: the real PLC source running on a PC against a simulated warehouse, 2× speed.*

## What it does

- **Stores and retrieves pallets** with a stacker crane: 9 bays × 6 levels, first in, first out.
- **Runs as a GRAFCET step sequence:** store, retrieve and recovery, with interlocks for forks, crane and conveyors.
- **Recovers from an emergency stop without losing a pallet.** Forks and lift freeze where they are. After the reset the crane finishes the interrupted move, brings the pallet out and corrects the inventory.
- **Shows everything live in the browser:** rack map, sensors, current step, event log. It refuses commands the PLC would ignore and says why.

## Try it, no PLC needed

```bash
git clone https://github.com/ethantr998-blip/automated-warehouse-plc
cd automated-warehouse-plc
python run_demo.py
```

The dashboard opens at <http://127.0.0.1:8080>. Type `e` + Enter in the terminal to hit the emergency stop. Python standard library only, tested with Python 3.12.

## How it is tested

The tests execute the actual `.scl` file scan by scan against a simulated warehouse.

| Tests | What they check |
| :--- | :--- |
| 14 for the PLC logic | The emergency stop is pressed in **2,385 different situations**, including a second stop during recovery. Each time the inventory must match the real rack and no pallet may fall. |
| 16 for the dashboard | Lost connection, commands from foreign websites, commands while the system is stopped or faulted. |

```bash
python tests/test_plc_logic.py
python tests/test_wms_server.py
```

## Use it with TIA Portal

1. Add an S7-1500 (CPU 1513-1 PN) in TIA Portal V20 and allow PUT/GET access.
2. Import `plc/Warehouse_PLC_V20.scl` as an external source, generate the blocks, compile.
3. Start S7-PLCSIM Advanced and the *Automated Warehouse* scene in Factory I/O. Wire the I/O as listed in [docs/DESIGN.md](docs/DESIGN.md).
4. Run `python web/server.py --plc-ip 192.168.0.1`.

**Still open:** the current version passes all tests here, but has not yet been compiled again in TIA Portal and run against Factory I/O since the last fixes.

## Structure

| Path | Content |
| :--- | :--- |
| `plc/` | SCL source: data block, function block, OB1 |
| `web/` | dashboard, web server, S7 client written from scratch |
| `sim/` | SCL runner, warehouse model, stand-in S7 server |
| `tests/` | 30 automated tests |
| `docs/DESIGN.md` | I/O list, step sequence, interlocks |

Built with AI assistance (Claude Code). Not affiliated with Siemens or Real Games.
