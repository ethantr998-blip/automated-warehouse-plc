# Design: I/O, sequence and interlocks

- **PLC:** Siemens S7-1500 (CPU 1513-1 PN), simulated with S7-PLCSIM Advanced
- **Plant:** Factory I/O, scene *Automated Warehouse*: 54 rack cells, home position 55
- **Program:** [`plc/Warehouse_PLC_V20.scl`](../plc/Warehouse_PLC_V20.scl) for TIA Portal V20

## 1. I/O list (Zuordnungsliste)

NC = normally closed: the signal is `1` when nothing is wrong, so a broken wire reads as *pressed* or *blocked*.

### Digital inputs

| Address | Signal | German term | Contact | Meaning |
| :--- | :--- | :--- | :---: | :--- |
| `%I0.0` | At Entry | Lichtschranke Einlauf | NC | `0` = pallet at the infeed |
| `%I0.1` | At Load | Lichtschranke Übergabe Einlagerung | NC | `0` = pallet ready to be picked |
| `%I0.2` | At Left | Endlage Gabel links | NO | forks fully extended to the load station |
| `%I0.3` | At Middle | Endlage Gabel Mitte | NO | forks retracted, crane may travel |
| `%I0.4` | At Right | Endlage Gabel rechts | NO | forks fully extended to rack / unload |
| `%I0.5` | At Unload | Lichtschranke Übergabe Auslagerung | NC | `0` = pallet at the unload station |
| `%I0.6` | At Exit | Lichtschranke Auslauf | NC | `0` = pallet at the end of the outfeed |
| `%I0.7` | Moving X | Fahrbewegung X-Achse | NO | crane travelling horizontally |
| `%I1.0` | Moving Z | Hubbewegung Z-Achse | NO | lift platform travelling vertically |
| `%I1.1` | Start | Taster Start | NO | green push button |
| `%I1.2` | Reset | Taster Quittierung | NO | blue push button |
| `%I1.3` | Stop | Taster Stopp | NC | `0` = pressed |
| `%I1.4` | Emergency stop | NOT-HALT-Taster | NC | `0` = pressed |
| `%I1.5` | Auto | Betriebsart Automatik | NO | selector switch, `1` = automatic |
| `%I1.6` | Running | Simulation aktiv | NO | Factory I/O is playing |

### Outputs

| Address | Signal | German term | Function |
| :--- | :--- | :--- | :--- |
| `%Q0.0` / `%Q0.1` | Entry / Load conveyor | Zulauf- / Aufgabeförderer | bring pallets to the crane |
| `%Q0.2` / `%Q0.3` | Forks left / right | Gabel links / rechts | reach into load station / rack and unload |
| `%Q0.4` | Lift | Gabel anheben | `1` = lift the pallet, `0` = set it down |
| `%Q0.5` / `%Q0.6` | Unload / Exit conveyor | Abgabe- / Ablaufförderer | take retrieved pallets away |
| `%Q0.7`, `%Q1.0`, `%Q1.1` | Start, reset, stop lamp | Meldeleuchten | reset lamp blinks at 1 Hz on a fault |
| `%QD30` | Target position | Sollposition Regalbediengerät | `1..54` = cell, `55` = home, `0` = hold |

## 2. Sequence (GRAFCET, DIN EN 60848)

```text
[0] Idle / dispatcher. Every cycle needs SystemRunning = 1.
     ├── Web_Cmd 2 or 3, unload station free ───────────────► retrieve 200..270
     │     station busy: the command stays pending and is retried every scan
     └── pallet at Load and (Auto + AutoStore, or Web_Cmd 1) ► store 100..180

Store (Einlagerung)                          Retrieve (Auslagerung)
 100 go home, forks centred   (0.5 s)         200 travel to the cell        (0.5 s)
 110 forks left                (At Left)      210 forks right               (At Right)
 120 lift the pallet           (0.6 s)        220 lift, clear the cell      (0.6 s)
 130 retract                   (At Middle)    230 retract                   (At Middle)
 140 travel to the cell        (0.5 s)        240 travel home               (0.5 s)
 150 forks right               (At Right)     250 wait for a free station,
 160 set down, book the cell   (0.6 s)            then forks right          (At Right)
 170 retract                   (At Middle)    260 set down                  (0.6 s)
 180 go home                   (0.5 s) ► 0    270 retract                   (At Middle) ► 0
```

### Emergency stop and recovery

```text
any step ── E-stop ──► 900  conveyors off, crane holds (target 0),
                            forks and lift stay exactly as they are
900 ── released + reset ──► 905 lift was up:   finish lifting clear of the rail
                       └──► 907 lift was down: finish lowering
        both correct the inventory if the stop hit during step 160 or 220
905 / 907 ──► 910 retract ──► 920 go home
        ├── no pallet on the forks ─► fault cleared ─► 0
        └── pallet on the forks ───► 930 wait for a free unload station
                                     940 set it down ─► 950 retract ─► 0
```

## 3. Interlocks (Verriegelungen)

1. **Forks:** left and right exclude each other and are blocked while the crane moves. The forks in this scene are spring-return: output `0` pulls them back instead of holding them. That is why an emergency stop freezes the fork command; dropping it would pull the pallet off.
2. **Cycle stop (Zyklusstopp):** *Stop* during a cycle finishes that cycle first, so the crane never stops with a pallet half in the rack.
3. **Conveyors:** infeed is locked while the forks reach left, outfeed while they reach into the unload station. While the crane waits in step 250 or 930 the outfeed keeps running, otherwise it would wait forever.
4. **Web commands:** store and retrieve are dropped when the system is stopped, so an old command cannot start the crane later.

## 4. Data block `DB_Warehouse`

Not optimized (`S7_Optimized_Access := 'FALSE'`), so the byte offsets are fixed and the dashboard can read it over the network. The offsets are listed in [`web/s7_client.py`](../web/s7_client.py).

| Tag | Type | Meaning |
| :--- | :--- | :--- |
| `Slots[1..54]` | Int | `0` = empty, `1` = pallet stored |
| `SlotOrder[1..54]` | DInt | storing order, for first-in-first-out |
| `CurrentStep`, `ActiveSlot` | Int | current step and cell |
| `FaultCode` | Int | 0 OK, 1 emergency stop, 2 full, 3 cell empty, 4 invalid cell, 5 cell occupied |
| `Web_Cmd` | Int | 1 store, 2 retrieve cell, 3 retrieve oldest, 10 start, 11 stop, 12 reset, 13 clear inventory |
| `Web_TargetSlot` | Int | target cell for command 1 or 2, `0` = PLC picks the first empty one |
