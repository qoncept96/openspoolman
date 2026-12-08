

import json
import ssl
import traceback
from threading import Thread
from typing import Any, Iterable, Optional, Tuple

import paho.mqtt.client as mqtt

from config import (
    PRINTER_ID,
    PRINTER_CODE,
    PRINTER_IP,
    AUTO_SPEND,
    EXTERNAL_SPOOL_ID,
    TRACK_LAYER_USAGE,
    CLEAR_ASSIGNMENT_WHEN_EMPTY,
)
from messages import GET_VERSION, PUSH_ALL, AMS_FILAMENT_SETTING
from spoolman_service import spendFilaments, setActiveTray, fetchSpools, clear_active_spool_for_tray, getAMSFromTray, trayUid
from tools_3mf import getMetaDataFrom3mf
import time
import temp_clamp
import copy
from collections.abc import Mapping
from logger import append_to_rotating_file, log
from print_history import insert_print, insert_filament_usage
from filament_usage_tracker import LIVE_GCODE_STATES, FilamentUsageTracker
MQTT_CLIENT = {}  # Global variable storing MQTT Client
MQTT_CLIENT_CONNECTED = False
MQTT_KEEPALIVE = 60
# The printer reports several times a minute even when idle, so long silence
# means the connection is dead even if paho never called on_disconnect.
LAST_MESSAGE_AT = 0.0
LAST_PUSHALL_AT = 0.0
QUIET_AFTER = 180  # nudge with one PUSH_ALL (P1 series dislikes frequent pushall)
STALE_AFTER = 360  # give up on the client and reconnect
LAST_AMS_CONFIG = {}  # Global variable storing last AMS configuration

PRINTER_STATE = {}
PRINTER_STATE_LAST = {}

PENDING_PRINT_METADATA = {}
FILAMENT_TRACKER = FilamentUsageTracker()


def live_print_context() -> Tuple[Optional[int], Optional[str]]:
  """(live print id, printer gcode_state) from the in-process tracker.

  Used to keep the running print out of the "stuck" bucket. Preferred over any
  wall-clock heuristic - prints here run from minutes to days, and
  predicted_end_time is frequently NULL.

  Only correct because the app runs a single gunicorn worker (see Dockerfile).
  With more workers each would hold its own tracker and only one would be
  wired to MQTT, so a request served by any other worker would see no live
  print and report the running one as stuck.
  """
  tracker = FILAMENT_TRACKER
  state = (getattr(tracker, "gcode_state", None) or "").upper() or None
  print_id = getattr(tracker, "print_id", None)
  # No state yet means MQTT has told us nothing; trust the tracker rather than
  # raise a false alarm. A tracker holding a print_id while the printer reports
  # FINISH/IDLE means the tracker missed the end - that row really is stuck.
  # Unless the print only just started: see is_print_starting().
  live = state is None or state in LIVE_GCODE_STATES or tracker.is_print_starting()
  live_id = print_id if print_id and live else None
  return live_id, state


def _spool_label(spool: dict) -> str:
  """How a spool is named on screen: vendor and colour, never its database id."""
  filament = (spool or {}).get("filament") or {}
  vendor = ((filament.get("vendor") or {}).get("name") or "").strip()
  name = (filament.get("name") or "").strip()
  label = " ".join(part for part in (vendor, name) if part)
  return label or "Unknown spool"


def current_print_summary() -> dict:
  """What is printing right now and which trays it has claimed.

  Feeds the banner shown on every page. The locked trays are the point of it:
  pulling one of those mid-print is what used to move filament onto the wrong
  spool, so it needs to be visible before you reach for the spool, not after.
  """
  tracker = FILAMENT_TRACKER
  print_obj = (PRINTER_STATE or {}).get("print") or {}
  live_id, state = live_print_context()
  live = tracker.is_print_live()

  summary = {
      "live": live,
      "print_id": live_id,
      "state": state,
      "file_name": print_obj.get("subtask_name") or print_obj.get("gcode_file") or "",
      "current_layer": print_obj.get("layer_num"),
      "total_layers": print_obj.get("total_layer_num"),
      "percent": print_obj.get("mc_percent"),
      "remaining_minutes": print_obj.get("mc_remaining_time"),
      "slots": [],
  }
  if not live:
    return summary

  locked = tracker.locked_tray_uids()
  mapping = tracker.ams_mapping or []
  metadata_filaments = (tracker.print_metadata or {}).get("filaments") or {}

  try:
    spools = fetchSpools()
  except Exception:
    spools = []
  spools_by_tray = {}
  for spool in spools:
    active_tray = ((spool.get("extra") or {}).get("active_tray") or "").strip('"')
    if active_tray:
      spools_by_tray[active_tray] = spool

  for index, mapping_value in enumerate(mapping):
    tray_uid = tracker._tray_uid_from_mapping(mapping_value)
    if tray_uid is None:
      continue
    filament_key = index + 1
    pinned_spool_id = tracker._mid_print_rebinds.get(tray_uid)
    spool = spools_by_tray.get(tray_uid)
    meta = metadata_filaments.get(filament_key) or metadata_filaments.get(str(filament_key)) or {}

    try:
      estimated = float(meta.get("used_g")) if meta.get("used_g") is not None else None
    except (TypeError, ValueError):
      estimated = None

    summary["slots"].append({
        # Channel, not tray id: the slots are labelled 1-4 on the machine.
        "channel": (mapping_value - getAMSFromTray(mapping_value) * 4 + 1)
                   if mapping_value != EXTERNAL_SPOOL_ID else None,
        "external": mapping_value == EXTERNAL_SPOOL_ID,
        "tray_uid": tray_uid,
        "filament_type": meta.get("type") or "",
        "color": (meta.get("color") or "").lstrip("#")[:6],
        "spool_label": _spool_label(spool) if spool else None,
        "grams_used": round(tracker.cumulative_grams_used.get(filament_key, 0.0), 1),
        "estimated_grams": estimated,
        "locked": tray_uid in locked,
        # Billing pinned because the spool was swapped out while printing.
        "pinned": pinned_spool_id is not None,
    })

  summary["feed"] = _feed_needed(print_obj, spools_by_tray)
  return summary


def _feed_needed(print_obj: dict, spools_by_tray: dict) -> dict | None:
  """The tray the printer is stuck trying to load, while it is paused.

  A failed filament change (the previous one didn't retract far enough, the
  next one can't reach the extruder) pauses the print with tray_tar still
  pointing at the tray it wanted. That is the spool to hand-feed. Only shown
  while paused or erroring: during a normal swap tray_tar leads tray_now for a
  few seconds and would just flicker.
  """
  if print_obj.get("gcode_state") != "PAUSE" and not print_obj.get("print_error"):
    return None
  ams = print_obj.get("ams") or {}
  try:
    target = int(ams.get("tray_tar"))
  except (TypeError, ValueError):
    return None
  if target == EXTERNAL_SPOOL_ID or target < 0 or target >= 255:
    return None
  if str(ams.get("tray_now")) == str(target):
    return None

  ams_id = getAMSFromTray(target)
  tray_id = target - ams_id * 4
  spool = spools_by_tray.get(trayUid(ams_id, tray_id))

  color = ""
  for unit in LAST_AMS_CONFIG.get("ams") or []:
    if str(unit.get("id")) != str(ams_id):
      continue
    for tray in unit.get("tray") or []:
      if str(tray.get("id")) == str(tray_id):
        color = (tray.get("tray_color") or "")[:6]
  if spool and (spool.get("filament") or {}).get("color_hex"):
    color = spool["filament"]["color_hex"][:6]

  return {
      "channel": tray_id + 1,
      "color": color,
      "spool_label": _spool_label(spool) if spool else None,
  }


LOG_FILE = "/home/app/logs/mqtt.log"

def getPrinterModel():
    global PRINTER_ID
    model_code = PRINTER_ID[:3]

    model_map = {
      # H2-Serie
      "093": "H2S",
      "094": "H2D",
      "239": "H2D Pro",
      "109": "H2C",

      # X1-Serie
      "00W": "X1",
      "00M": "X1 Carbon",
      "03W": "X1E",

      # P1-Serie
      "01S": "P1P",
      "01P": "P1S",

      # P2-Serie
      "22E": "P2S",

      # A1-Serie
      "039": "A1",
      "030": "A1 Mini"
    }

    model_name = model_map.get(model_code, f"Unknown model ({model_code})")

    numeric_tail = ''.join(filter(str.isdigit, PRINTER_ID))
    device_id = numeric_tail[-3:] if len(numeric_tail) >= 3 else numeric_tail

    device_name = f"3DP-{model_code}-{device_id}"

    return {
        "model": model_name,
        "devicename": device_name
    }

def identify_ams_model_from_module(module: dict[str, Any]) -> str | None:
    """Guess the AMS variant that a version module represents."""

    product_name = (module.get("product_name") or "").strip().lower()
    module_name = (module.get("name") or "").strip().lower()

    if "ams lite" in product_name or module_name.startswith("ams_f1"):
        return "AMS Lite"
    if "ams 2 pro" in product_name or module_name.startswith("n3f"):
        return "AMS 2 Pro"
    if "ams ht" in product_name or module_name.startswith("ams_ht"):
        return "AMS HT"
    if module_name == "ams" or module_name.startswith("ams/"):
        return "AMS"

    return None


def identify_ams_models_from_modules(modules: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """Return per-module metadata, including the detected model when available."""

  results: dict[str, dict[str, Any]] = {}
  for module in modules or []:
    name = module.get("name")
    if not name:
      continue

    results[name] = {
      "model": identify_ams_model_from_module(module),
      "product_name": module.get("product_name"),
      "serial": module.get("sn"),
      "hw_ver": module.get("hw_ver"),
    }

  return results


def extract_ams_id_from_module_name(name: str) -> int | None:
  parts = name.split("/")
  if len(parts) != 2:
    return None
  try:
    return int(parts[1])
  except ValueError:
    return None


def identify_ams_models_by_id(modules: Iterable[dict[str, Any]]) -> dict[str, str]:
  """Return the detected AMS model per numeric AMS ID (module suffix)."""

  results: dict[str, str] = {}
  for module in modules or []:
    name = module.get("name")
    if not name:
      continue

    ams_id = extract_ams_id_from_module_name(name)
    if ams_id is None:
      continue

    model = identify_ams_model_from_module(module)
    if model:
      results[str(ams_id)] = model
      results[ams_id] = model

  return results


def num2letter(num):
  return chr(ord("A") + int(num))
  
def update_dict(original: dict, updates: dict) -> dict:
    for key, value in updates.items():
        if isinstance(value, Mapping) and key in original and isinstance(original[key], Mapping):
            original[key] = update_dict(original[key], value)
        else:
            original[key] = value
    return original


def _parse_grams(value):
  try:
    return float(value)
  except (TypeError, ValueError):
    return None

def _mask_serial(serial: str | None, keep_chars: int = 3) -> str:
  if not serial:
    return ""
  visible = serial[:keep_chars]
  if len(serial) <= keep_chars:
    return visible
  return f"{visible}..."

def _mask_sn_values(value):
  if isinstance(value, dict):
    for key, item in value.items():
      if key.lower() == "sn" and isinstance(item, str):
        value[key] = _mask_serial(item)
      else:
        _mask_sn_values(item)
  elif isinstance(value, list):
    for elem in value:
      _mask_sn_values(elem)

def _mask_mqtt_payload(payload: str) -> str:
  try:
    data = json.loads(payload)
    _mask_sn_values(data)
    masked = json.dumps(data, separators=(",", ":"))
  except ValueError:
    masked = payload

  masked_serial = _mask_serial(PRINTER_ID)
  if masked_serial:
    masked = masked.replace(PRINTER_ID, masked_serial)

  return masked

def map_filament(tray_tar):
  global PENDING_PRINT_METADATA
  # Prüfen, ob ein Filamentwechsel aktiv ist (stg_cur == 4)
  #if stg_cur == 4 and tray_tar is not None:
  if PENDING_PRINT_METADATA:
    PENDING_PRINT_METADATA["filamentChanges"].append(tray_tar)  # Jeder Wechsel zählt, auch auf das gleiche Tray
    log(f'Filamentchange {len(PENDING_PRINT_METADATA["filamentChanges"])}: Tray {tray_tar}')

    if PENDING_PRINT_METADATA.get("ams_mapping_from_printer"):
      # Nothing to infer - the printer already said which tray each filament uses.
      return False

    # Anzahl der erkannten Wechsel
    change_count = len(PENDING_PRINT_METADATA["filamentChanges"]) - 1  # -1, weil der erste Eintrag kein Wechsel ist

    filament_order = PENDING_PRINT_METADATA.get("filamentOrder") or {}
    ordered_filaments = sorted(filament_order.items(), key=lambda entry: entry[1])
    assigned_trays = PENDING_PRINT_METADATA.setdefault("assigned_trays", [])
    filament_assigned = None
    if tray_tar not in assigned_trays:
      assigned_trays.append(tray_tar)
      unique_index = len(assigned_trays) - 1
      if unique_index < len(ordered_filaments):
        filament_assigned = ordered_filaments[unique_index][0]
      else:
        for filamentId, usage_count in filament_order.items():
          if usage_count == change_count:
            filament_assigned = filamentId
            break

    if filament_assigned is not None:
      mapping = PENDING_PRINT_METADATA.setdefault("ams_mapping", [])
      filament_idx = int(filament_assigned)
      while len(mapping) <= filament_idx:
        mapping.append(None)
      mapping[filament_idx] = tray_tar
      log(f"✅ Tray {tray_tar} assigned to Filament {filament_assigned}")

      for filament, tray in enumerate(mapping):
        if tray is None:
          continue
        log(f"  Filament pos: {filament} → Tray {tray}")

    target_filaments = set(filament_order.keys())
    if target_filaments:
      assigned_filaments = {
        idx for idx, tray in enumerate(PENDING_PRINT_METADATA.get("ams_mapping", []))
        if tray is not None
      }
      if target_filaments.issubset(assigned_filaments):
        log("\n✅ All trays assigned:")
        return True
  
  return False
  
def processMessage(data):
  global LAST_AMS_CONFIG, PRINTER_STATE, PRINTER_STATE_LAST, PENDING_PRINT_METADATA

   # Prepare AMS spending estimation
  if "print" in data:    
    update_dict(PRINTER_STATE, data)
    
    if data["print"].get("command") == "project_file" and data["print"].get("url"):
      PENDING_PRINT_METADATA = getMetaDataFrom3mf(data["print"]["url"])
      if not PENDING_PRINT_METADATA:
        # An unreadable/absent 3MF leaves us with no filament list. Log it and record nothing:
        # a missing history row is a visible failure, a row we can never close out is not.
        log(f"[WARNING] No usable 3MF metadata for {data['print']['url']}; not recording this print.")
      else:
        PENDING_PRINT_METADATA["print_type"] = PRINTER_STATE["print"].get("print_type")
        PENDING_PRINT_METADATA["task_id"] = PRINTER_STATE["print"].get("task_id")
        PENDING_PRINT_METADATA["subtask_id"] = PRINTER_STATE["print"].get("subtask_id")
        if TRACK_LAYER_USAGE:
          FILAMENT_TRACKER.set_print_metadata(PENDING_PRINT_METADATA)

        print_id = insert_print(PRINTER_STATE["print"]["subtask_name"], "cloud", PENDING_PRINT_METADATA.get("image"))

        if PRINTER_STATE["print"].get("use_ams"):
          PENDING_PRINT_METADATA["ams_mapping"] = PRINTER_STATE["print"]["ams_mapping"]
        else:
          PENDING_PRINT_METADATA["ams_mapping"] = [EXTERNAL_SPOOL_ID]

        PENDING_PRINT_METADATA["print_id"] = print_id
        PENDING_PRINT_METADATA["complete"] = True

        for id, filament in PENDING_PRINT_METADATA.get("filaments", {}).items():
          parsed_grams = _parse_grams(filament.get("used_g"))
          parsed_length_m = _parse_grams(filament.get("used_m"))
          estimated_length_mm = parsed_length_m * 1000 if parsed_length_m is not None else None
          grams_used = parsed_grams if parsed_grams is not None else 0.0
          length_used = estimated_length_mm if estimated_length_mm is not None else 0.0
          if TRACK_LAYER_USAGE:
            grams_used = 0.0
            length_used = 0.0
          insert_filament_usage(
              print_id,
              filament["type"],
              filament["color"],
              grams_used,
              id,
              estimated_grams=parsed_grams,
              length_used=length_used,
              estimated_length=estimated_length_mm,
          )
  
    #if ("gcode_state" in data["print"] and data["print"]["gcode_state"] == "RUNNING") and ("print_type" in data["print"] and data["print"]["print_type"] != "local") \
    #  and ("tray_tar" in data["print"] and data["print"]["tray_tar"] != "255") and ("stg_cur" in data["print"] and data["print"]["stg_cur"] == 0 and PRINT_CURRENT_STAGE != 0):
    
    #TODO: What happens when printed from external spool, is ams and tray_tar set?
    if PRINTER_STATE.get("print", {}).get("print_type") == "local" and PRINTER_STATE_LAST.get("print"):

      if (
          PRINTER_STATE["print"].get("gcode_state") == "RUNNING" and
          PRINTER_STATE_LAST["print"].get("gcode_state") == "PREPARE" and 
          PRINTER_STATE["print"].get("gcode_file")
        ):

        if not PENDING_PRINT_METADATA:
          PENDING_PRINT_METADATA = getMetaDataFrom3mf(PRINTER_STATE["print"]["gcode_file"])
        if PENDING_PRINT_METADATA:
          PENDING_PRINT_METADATA["print_type"] = PRINTER_STATE["print"].get("print_type")
          PENDING_PRINT_METADATA["task_id"] = PRINTER_STATE["print"].get("task_id")
          PENDING_PRINT_METADATA["subtask_id"] = PRINTER_STATE["print"].get("subtask_id")

          if not PENDING_PRINT_METADATA.get("tracking_started"):
            print_id = insert_print(PENDING_PRINT_METADATA.get("file"), PRINTER_STATE["print"]["print_type"], PENDING_PRINT_METADATA.get("image"))

            PENDING_PRINT_METADATA["ams_mapping"] = PRINTER_STATE["print"].get("ams_mapping") or []
            # The printer handed us the real mapping. map_filament() only guesses one
            # from the order trays are used in, and that guess must never overwrite it:
            # on print 71 it rewrote filament 3 onto the brown tray, so blue's grams
            # were deducted from the brown spool for the rest of a 10-hour print.
            PENDING_PRINT_METADATA["ams_mapping_from_printer"] = bool(
                PENDING_PRINT_METADATA["ams_mapping"])
            PENDING_PRINT_METADATA["filamentChanges"] = []
            PENDING_PRINT_METADATA["assigned_trays"] = []
            PENDING_PRINT_METADATA["complete"] = False
            PENDING_PRINT_METADATA["print_id"] = print_id
            FILAMENT_TRACKER.start_local_print_from_metadata(PENDING_PRINT_METADATA)

            for id, filament in PENDING_PRINT_METADATA.get("filaments", {}).items():
              parsed_grams = _parse_grams(filament.get("used_g"))
              parsed_length_m = _parse_grams(filament.get("used_m"))
              estimated_length_mm = parsed_length_m * 1000 if parsed_length_m is not None else None
              grams_used = parsed_grams if parsed_grams is not None else 0.0
              length_used = estimated_length_mm if estimated_length_mm is not None else 0.0
              if TRACK_LAYER_USAGE:
                grams_used = 0.0
                length_used = 0.0
              insert_filament_usage(
                  print_id,
                  filament["type"],
                  filament["color"],
                  grams_used,
                  id,
                  estimated_grams=parsed_grams,
                  length_used=length_used,
                  estimated_length=estimated_length_mm,
              )

            PENDING_PRINT_METADATA["tracking_started"] = True

        #TODO 
    
      # When stage changed to "change filament" and PENDING_PRINT_METADATA is set
      if (PENDING_PRINT_METADATA and 
          (
            (
              int(PRINTER_STATE["print"].get("stg_cur", -1)) == 4 and      # change filament stage (beginning of print)
              ( 
                PRINTER_STATE_LAST["print"].get("stg_cur", -1) == -1 or                                           # last stage not known
                (
                  int(PRINTER_STATE_LAST["print"].get("stg_cur")) != int(PRINTER_STATE["print"].get("stg_cur")) and
                  PRINTER_STATE_LAST["print"].get("ams", {}).get("tray_tar") == "255"             # stage has changed and last state was 255 (retract to ams)
                )
                or not PRINTER_STATE_LAST["print"].get("ams")                                               # ams not set in last state
              )
            )
            or                                                                                            # filament changes during printing are in mc_print_sub_stage
            (
              int(PRINTER_STATE_LAST["print"].get("mc_print_sub_stage", -1)) == 4  # last state was change filament
              and int(PRINTER_STATE["print"].get("mc_print_sub_stage", -1)) == 2                                                           # current state 
            )
            or (
              PRINTER_STATE["print"].get("ams", {}).get("tray_tar") == "254"
            )
            or 
            (
              int(PRINTER_STATE["print"].get("stg_cur", -1)) == 24 and int(PRINTER_STATE_LAST["print"].get("stg_cur", -1)) == 13
            )
            or (
              int(PRINTER_STATE["print"].get("stg_cur", -1)) == 4 and
              PRINTER_STATE["print"].get("ams", {}).get("tray_tar") not in (None, "255") and
              (PRINTER_STATE_LAST["print"].get("ams", {}).get("tray_tar") is None or PRINTER_STATE_LAST["print"].get("ams", {}).get("tray_tar") != PRINTER_STATE["print"].get("ams", {}).get("tray_tar"))
            )

          )
      ):
        if PRINTER_STATE["print"].get("ams"):
            mapped = False
            tray_tar_value = PRINTER_STATE["print"].get("ams").get("tray_tar")
            if tray_tar_value and tray_tar_value != "255":
                mapped = map_filament(int(tray_tar_value))
            FILAMENT_TRACKER.apply_ams_mapping(PENDING_PRINT_METADATA.get("ams_mapping") or [])
            if mapped:
                PENDING_PRINT_METADATA["complete"] = True

    if PENDING_PRINT_METADATA and PENDING_PRINT_METADATA.get("complete"):
      if TRACK_LAYER_USAGE:
        FILAMENT_TRACKER.set_print_metadata(PENDING_PRINT_METADATA)
        FILAMENT_TRACKER.apply_ams_mapping(PENDING_PRINT_METADATA.get("ams_mapping") or [])
        # Per-layer tracker will handle consumption; skip upfront spend.
      else:
        spendFilaments(PENDING_PRINT_METADATA)

      PENDING_PRINT_METADATA = {}
  
    PRINTER_STATE_LAST = copy.deepcopy(PRINTER_STATE)

def publish(client, msg):
  result = client.publish(f"device/{PRINTER_ID}/request", json.dumps(msg))
  status = result[0]
  if status == 0:
    log(f"Sent {msg} to topic device/{PRINTER_ID}/request")
    return True

  log(f"Failed to send message to topic device/{PRINTER_ID}/request")
  return False


def clear_ams_tray_assignment(ams_id, tray_id):
  if not MQTT_CLIENT:
    return

  ams_message = copy.deepcopy(AMS_FILAMENT_SETTING)
  ams_message["print"]["ams_id"] = int(ams_id)
  ams_message["print"]["tray_id"] = int(tray_id)
  ams_message["print"]["tray_color"] = ""
  ams_message["print"]["nozzle_temp_min"] = None
  ams_message["print"]["nozzle_temp_max"] = None
  ams_message["print"]["tray_type"] = ""
  ams_message["print"]["setting_id"] = ""
  ams_message["print"]["tray_info_idx"] = ""

  publish(MQTT_CLIENT, ams_message)

# Inspired by https://github.com/Donkie/Spoolman/issues/217#issuecomment-2303022970
def on_message(client, userdata, msg):
  global LAST_AMS_CONFIG, PRINTER_STATE, PRINTER_STATE_LAST, PENDING_PRINT_METADATA, PRINTER_MODEL, LAST_MESSAGE_AT
  LAST_MESSAGE_AT = time.monotonic()
  
  try:
    data = json.loads(msg.payload.decode())

    info = data.get("info")
    if info and info.get("command") == "get_version":
      modules = info.get("module", [])
      detected = identify_ams_models_from_modules(modules)
      models_by_id = identify_ams_models_by_id(modules)
      LAST_AMS_CONFIG["get_version"] = {
        "info": info,
        "modules": modules,
        "detected_models": detected,
        "models_by_id": models_by_id,
      }

    if "print" in data:
      append_to_rotating_file("/home/app/logs/mqtt.log", _mask_mqtt_payload(msg.payload.decode()))

    #print(data)

    if AUTO_SPEND:
        processMessage(data)
        FILAMENT_TRACKER.on_message(data)
        temp_clamp.check(PRINTER_STATE, lambda m: publish(client, m))
      
    # Save external spool tray data
    if "print" in data and "vt_tray" in data["print"]:
      LAST_AMS_CONFIG["vt_tray"] = data["print"]["vt_tray"]

    # Save ams spool data
    if "print" in data and "ams" in data["print"] and "ams" in data["print"]["ams"]:
      LAST_AMS_CONFIG["ams"] = data["print"]["ams"]["ams"]
      for ams in data["print"]["ams"]["ams"]:
        log(f"AMS [{num2letter(ams['id'])}] (hum: {ams['humidity']}, temp: {ams['temp']}ºC)")
        for tray in ams["tray"]:
          if "tray_sub_brands" in tray:
            log(
                f"    - [{num2letter(ams['id'])}{tray['id']}] {tray['tray_sub_brands']} {tray['tray_color']} ({str(tray['remain']).zfill(3)}%) [[ {tray['tray_uuid']} ]]")

            found = False
            tray_uuid = "00000000000000000000000000000000"

            for spool in fetchSpools(True):

              tray_uuid = tray["tray_uuid"]

              if not spool.get("extra", {}).get("tag"):
                continue
              tag = json.loads(spool["extra"]["tag"])
              if tag != tray["tray_uuid"]:
                continue

              found = True

              setActiveTray(spool['id'], spool["extra"], ams['id'], tray["id"])

              # TODO: filament remaining - Doesn't work for AMS Lite
              # requests.patch(f"http://{SPOOLMAN_IP}:7912/api/v1/spool/{spool['id']}", json={
              #  "remaining_weight": tray["remain"] / 100 * tray["tray_weight"]
              # })

            if not found and tray_uuid == "00000000000000000000000000000000":
              log("      - non Bambulab Spool!")
            elif not found:
              log("      - Not found. Update spool tag!")
              tray["unmapped_bambu_tag"] = tray_uuid
              tray["issue"] = True
              clear_active_spool_for_tray(ams['id'], tray['id'])
              # The printer read this spool's RFID itself; resetting its tray here would
              # publish a command on every AMS report (mid-print too).
          else:
            log(
                f"    - [{num2letter(ams['id'])}{tray['id']}]")
            log("      - No Spool!")

  except Exception:
    traceback.print_exc()

def on_connect(client, userdata, flags, rc):
  global MQTT_CLIENT_CONNECTED, LAST_MESSAGE_AT, LAST_PUSHALL_AT
  MQTT_CLIENT_CONNECTED = True
  LAST_MESSAGE_AT = LAST_PUSHALL_AT = time.monotonic()
  log("Connected with result code " + str(rc))
  client.subscribe(f"device/{PRINTER_ID}/report")
  publish(client, GET_VERSION)
  publish(client, PUSH_ALL)

def on_disconnect(client, userdata, rc):
  global MQTT_CLIENT_CONNECTED
  MQTT_CLIENT_CONNECTED = False
  log("Disconnected with result code " + str(rc))
  
def _new_client():
  client = mqtt.Client()
  client.username_pw_set("bblp", PRINTER_CODE)
  ssl_ctx = ssl.create_default_context()
  ssl_ctx.check_hostname = False
  ssl_ctx.verify_mode = ssl.CERT_NONE
  client.tls_set_context(ssl_ctx)
  client.tls_insecure_set(True)
  client.on_connect = on_connect
  client.on_disconnect = on_disconnect
  client.on_message = on_message
  return client

def _unhealthy_reason():
  thread = getattr(MQTT_CLIENT, "_thread", None)
  if thread is None or not thread.is_alive():
    return "thread dead"
  silent = time.monotonic() - LAST_MESSAGE_AT
  if silent > STALE_AFTER:
    return f"no message for {int(silent)}s"
  return None

def _connection_healthy():
  return _unhealthy_reason() is None

def _watchdog():
  global MQTT_CLIENT, MQTT_CLIENT_CONNECTED, LAST_PUSHALL_AT
  reason = _unhealthy_reason()
  if reason:
    log(f"⚠️ MQTT watchdog: {reason}, reconnecting", flush=True)
    old = MQTT_CLIENT
    for stop in (old.loop_stop, old.disconnect):
      try:
        stop()
      except Exception:
        pass
    MQTT_CLIENT = _new_client()
    MQTT_CLIENT_CONNECTED = False
    return
  now = time.monotonic()
  if now - LAST_MESSAGE_AT > QUIET_AFTER and now - LAST_PUSHALL_AT > QUIET_AFTER:
    LAST_PUSHALL_AT = now
    publish(MQTT_CLIENT, PUSH_ALL)

def async_subscribe():
  global MQTT_CLIENT
  global MQTT_CLIENT_CONNECTED
  
  MQTT_CLIENT_CONNECTED = False
  MQTT_CLIENT = _new_client()
  
  while True:
    while not MQTT_CLIENT_CONNECTED:
      try:
          log("🔄 Trying to connect ...", flush=True)
          MQTT_CLIENT.connect(PRINTER_IP, 8883, MQTT_KEEPALIVE)
          MQTT_CLIENT.loop_start()
          
      except Exception as exc:
          log(f"⚠️ connection failed: {exc}, new try in 15 seconds...", flush=True)

      time.sleep(15)

    time.sleep(15)
    _watchdog()

def init_mqtt(daemon: bool = False):
  # Start the asynchronous processing in a separate thread
  thread = Thread(target=async_subscribe, daemon=daemon)
  thread.start()

def getLastAMSConfig():
  global LAST_AMS_CONFIG
  return LAST_AMS_CONFIG


def getDetectedAmsModelsById():
  global LAST_AMS_CONFIG
  detected = LAST_AMS_CONFIG.get("get_version", {}).get("models_by_id") or {}
  return dict(detected)


def getMqttClient():
  global MQTT_CLIENT
  return MQTT_CLIENT

def isMqttClientConnected():
  global MQTT_CLIENT_CONNECTED

  return MQTT_CLIENT_CONNECTED and _connection_healthy()
