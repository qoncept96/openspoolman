# One-shot nozzle clamp: while the flag file exists and a print is running, any time the
# printer's nozzle target sits at FROM_C (the slicer's post-filament-change temp) for
# SETTLE_S, send M104 TO_C. Other targets (e.g. the 260 flush) are left alone. The flag
# file holds the print's subtask_name and is deleted when that print ends (finished,
# failed or cancelled) or a different print shows up, so it never carries over.
import os
import threading
import time

from logger import log

FLAG = "/home/app/data/temp_clamp.flag"
FROM_C = 255
TO_C = 250
SETTLE_S = 20

_lock = threading.Lock()
_seen_at = None
_sent_at = 0.0


def check(printer_state: dict, publish) -> None:
  global _seen_at, _sent_at
  if not os.path.exists(FLAG):
    return
  p = printer_state.get("print", {})
  state = p.get("gcode_state")
  with open(FLAG) as f:
    armed_for = f.read().strip()
  name = p.get("subtask_name")
  if state in ("FINISH", "FAILED", "IDLE") or (name and name != armed_for):
    os.remove(FLAG)
    log(f"[temp_clamp] print ended ({state}, {name}); disarmed")
    return
  if state != "RUNNING":
    return
  with _lock:
    if p.get("nozzle_target_temper") != FROM_C:
      _seen_at = None
      return
    now = time.time()
    if _seen_at is None:
      _seen_at = now
      return
    if now - _seen_at < SETTLE_S or now - _sent_at < 30:
      return
    _sent_at = now
  log(f"[temp_clamp] nozzle target {FROM_C} -> {TO_C}")
  publish({"print": {"command": "gcode_line", "param": f"M104 S{TO_C}\n", "sequence_id": "0"}})
