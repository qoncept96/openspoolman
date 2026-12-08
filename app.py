import hashlib
import json
import math
import os
import traceback
import uuid
from collections import Counter

from flask import Flask, request, render_template, redirect, url_for

from config import (
    BASE_URL,
    AUTO_SPEND,
    SPOOLMAN_BASE_URL,
    SPOOLMAN_TAILNET_URL,
    TAILNET_SUFFIX,
    EXTERNAL_SPOOL_AMS_ID,
    EXTERNAL_SPOOL_ID,
    PRINTER_NAME,
    CLEAR_ASSIGNMENT_WHEN_EMPTY,
)
from filament import generate_filament_brand_code, generate_filament_temperatures
from frontend_utils import color_is_dark
from messages import AMS_FILAMENT_SETTING
import mqtt_bambulab
import print_history as print_history_service
import spoolman_client
import spoolman_service
import test_data
from spoolman_service import augmentTrayDataWithSpoolMan, trayUid, normalize_color_hex
from logger import log

_TEST_PATCH_CONTEXT = None
if test_data.TEST_MODE_FLAG:
  _TEST_PATCH_CONTEXT = test_data.activate_test_data_patches()

USE_TEST_DATA = test_data.test_data_active()
READ_ONLY_MODE = (not USE_TEST_DATA) and os.getenv("OPENSPOOLMAN_LIVE_READONLY") == "1"

LAYER_TRACKING_STATUS_DISPLAY = {
    "RUNNING": ("Printing", "warning"),
    "COMPLETED": ("Finished", "success"),
    "ABORTED": ("Cancelled", "danger"),
    "FAILED": ("Failed", "danger"),
    # Container was down when the print ended, so the finish was never seen.
    "INTERRUPTED": ("Interrupted", "secondary"),
}

if not USE_TEST_DATA:
  mqtt_bambulab.init_mqtt()

app = Flask(__name__)


@app.context_processor
def inject_current_print():
  """Every template gets print_summary, so base.html can render the banner on
  first paint rather than waiting a poll interval for it to appear.

  live_version seeds the poller, so a change landing right after the page loaded
  is not mistaken for the baseline and missed."""
  try:
    return {"print_summary": mqtt_bambulab.current_print_summary(), "live_version": _live_digest()}
  except Exception:
    return {"print_summary": None, "live_version": ""}

def spoolman_link_base():
  """The Spoolman URL to put in an <a href>, which is not always the one we call.

  SPOOLMAN_BASE_URL is the API base too, so it has to resolve from inside the
  container -- a LAN IP. A phone reading this page over the tailnet cannot reach
  that IP, so when the page itself came in over the tailnet, link to the tailnet
  address instead. Unset SPOOLMAN_TAILNET_URL and everything behaves as before.
  """
  base = (SPOOLMAN_BASE_URL or "").rstrip("/")
  if not SPOOLMAN_TAILNET_URL:
    return base
  host = (request.host or "").split(":")[0].lower()
  if host.endswith(TAILNET_SUFFIX):
    return SPOOLMAN_TAILNET_URL.rstrip("/")
  return base


@app.context_processor
def fronted_utilities():
  printer_model = mqtt_bambulab.getPrinterModel() or {}
  ams_models_by_id = mqtt_bambulab.getDetectedAmsModelsById()

  return dict(
    SPOOLMAN_BASE_URL=spoolman_link_base(),
    AUTO_SPEND=AUTO_SPEND,
    AMS_MODELS_BY_ID=ams_models_by_id,
    color_is_dark=color_is_dark,
    BASE_URL=BASE_URL,
    EXTERNAL_SPOOL_AMS_ID=EXTERNAL_SPOOL_AMS_ID,
    EXTERNAL_SPOOL_ID=EXTERNAL_SPOOL_ID,
    PRINTER_MODEL=printer_model,
    PRINTER_NAME=PRINTER_NAME,
  )


def build_ams_labels(ams_data):
  models_by_id = mqtt_bambulab.getDetectedAmsModelsById()
  base_labels = []
  for ams in ams_data:
    ams_id = ams.get("id")
    key = str(ams_id)
    base_name = models_by_id.get(key) or models_by_id.get(ams_id) or "AMS"
    base_labels.append(base_name)

  totals = Counter(base_labels)
  takt = Counter()
  labels = {}

  for ams, base_name in zip(ams_data, base_labels):
    takt[base_name] += 1
    suffix = f" {takt[base_name]}" if totals[base_name] > 1 else ""
    label = f"{base_name}{suffix}"
    ams_id = ams.get("id")
    labels[str(ams_id)] = label
    labels[ams_id] = label

  return labels


def _augment_tray(spool_list, tray_data, ams_id, tray_id):
  augmentTrayDataWithSpoolMan(spool_list, tray_data, ams_id, tray_id)
  if tray_data.get("unmapped_bambu_tag"):
    spoolman_service.clear_active_spool_for_tray(ams_id, tray_id)
    augmentTrayDataWithSpoolMan(spool_list, tray_data, ams_id, tray_id)
  empty_condition = (
      CLEAR_ASSIGNMENT_WHEN_EMPTY
      and not tray_data.get("spool_material")
      and not tray_data.get("unmapped_bambu_tag")
  )
  if empty_condition:
    spoolman_service.clear_active_spool_for_tray(ams_id, tray_id)
    # Only reset the printer slot while it still reports a material; otherwise this would
    # publish a command for every empty tray on every page load.
    if (tray_data.get("tray_type") or "").strip():
      mqtt_bambulab.clear_ams_tray_assignment(ams_id, tray_id)


def _select_spool_color_hex(spool_data):
  filament = spool_data.get("filament", {})
  multi = filament.get("multi_color_hexes")
  candidate = ""

  if multi:
    if isinstance(multi, (list, tuple)) and multi:
      candidate = multi[0]
    elif isinstance(multi, str):
      candidate = multi.split(",")[0]

  if not candidate:
    candidate = filament.get("color_hex") or ""

  return normalize_color_hex(candidate)

@app.route("/issue")
def issue():
  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")
    
  ams_id = request.args.get("ams")
  tray_id = request.args.get("tray")
  if not all([ams_id, tray_id]):
    return render_template('error.html', exception="Missing AMS ID, or Tray ID.")

  fix_ams = None
  tray_data = None

  spool_list = mqtt_bambulab.fetchSpools()
  last_ams_config = mqtt_bambulab.getLastAMSConfig()
  if ams_id == EXTERNAL_SPOOL_AMS_ID:
    fix_ams = last_ams_config.get("vt_tray", {})
    tray_data = fix_ams
  else:
    for ams in last_ams_config.get("ams", []):
      if str(ams["id"]) == str(ams_id):
        fix_ams = ams
        break

  if fix_ams:
    for tray in fix_ams.get("tray", []):
      if str(tray["id"]) == str(tray_id):
        tray_data = tray
        break

  active_spool = None
  for spool in spool_list:
    if spool.get("extra") and spool["extra"].get("active_tray") and spool["extra"].get("active_tray") == json.dumps(trayUid(ams_id, tray_id)):
      active_spool = spool
      break

  if tray_data:
    _augment_tray(spool_list, tray_data, ams_id, tray_id)

  #TODO: Determine issue
  #New bambulab spool
  #Tray empty, but spoolman has record
  #Extra tag mismatch?
  #COLor/type mismatch

  return render_template('issue.html', fix_ams=fix_ams, tray_data=tray_data, ams_id=ams_id, tray_id=tray_id, active_spool=active_spool)

@app.route("/fill")
def fill():
  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")
    
  ams_id = request.args.get("ams")
  tray_id = request.args.get("tray")
  if not all([ams_id, tray_id]):
    return render_template('error.html', exception="Missing AMS ID, or Tray ID.")

  spool_id = request.args.get("spool_id")
  if spool_id:
    if READ_ONLY_MODE:
      return render_template('error.html', exception="Live read-only mode: assigning spools to trays is disabled.")

    spool_data = spoolman_client.getSpoolById(spool_id)
    locked = mqtt_bambulab.setActiveTray(spool_id, spool_data["extra"], ams_id, tray_id)
    setActiveSpool(ams_id, tray_id, spool_data)
    return redirect(url_for('home',
                            success_message=_assigned_message(spool_data, ams_id, tray_id),
                            warning_message=_mid_print_rebind_warning(locked, tray_id)))
  else:
    spools = mqtt_bambulab.fetchSpools()

    materials = extract_materials(spools)
    selected_materials = []

    try:
      last_ams_config = mqtt_bambulab.getLastAMSConfig()
      default_material = None

      if ams_id == EXTERNAL_SPOOL_AMS_ID:
        default_material = last_ams_config.get("vt_tray", {}).get("tray_type")
      else:
        for ams in last_ams_config.get("ams", []):
          if str(ams.get("id")) != str(ams_id):
            continue

          for tray in ams.get("tray", []):
            if str(tray.get("id")) == str(tray_id):
              default_material = tray.get("tray_type")
              break

      if default_material and default_material in materials:
        selected_materials.append(default_material)
    except Exception:
      pass

    return render_template('fill.html', spools=spools, ams_id=ams_id, tray_id=tray_id, materials=materials, selected_materials=selected_materials)

@app.route("/assign_bambu_spool")
def assign_bambu_spool():
  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")

  bambu_tag = request.args.get("tag")
  ams_id = request.args.get("ams")
  tray_id = request.args.get("tray")
  spool_id = request.args.get("spool_id")

  if not all([bambu_tag, ams_id, tray_id]):
    return render_template('error.html', exception="Missing AMS ID, Tray ID, or Bambu spool tag.")

  if bambu_tag == "00000000000000000000000000000000":
    return render_template('error.html', exception="No Bambu spool was detected in this tray.")

  if spool_id:
    if READ_ONLY_MODE:
      return render_template('error.html', exception="Live read-only mode: linking Bambu spools is disabled.")

    spool_data = spoolman_client.getSpoolById(spool_id)
    extras = spool_data.get("extra") or {}

    spoolman_client.patchExtraTags(spool_id, extras, {
      "tag": json.dumps(bambu_tag),
    })

    locked = mqtt_bambulab.setActiveTray(spool_id, extras, ams_id, tray_id)
    setActiveSpool(ams_id, tray_id, spool_data)

    return redirect(url_for('home',
                            success_message="Linked Bambu tag: " + _assigned_message(spool_data, ams_id, tray_id),
                            warning_message=_mid_print_rebind_warning(locked, tray_id)))

  spools = mqtt_bambulab.fetchSpools()
  materials = extract_materials(spools)
  selected_materials = []

  try:
    last_ams_config = mqtt_bambulab.getLastAMSConfig()
    default_material = None

    if ams_id == EXTERNAL_SPOOL_AMS_ID:
      default_material = last_ams_config.get("vt_tray", {}).get("tray_type")
    else:
      for ams in last_ams_config.get("ams", []):
        if str(ams.get("id")) != str(ams_id):
          continue

        for tray in ams.get("tray", []):
          if str(tray.get("id")) == str(tray_id):
            default_material = tray.get("tray_type")
            break

    if default_material and default_material in materials:
      selected_materials.append(default_material)
  except Exception:
    pass

  return render_template(
    'assign_bambu_spool.html',
    spools=spools,
    ams_id=ams_id,
    tray_id=tray_id,
    bambu_tag=bambu_tag,
    materials=materials,
    selected_materials=selected_materials,
  )

def _build_spool_view(tag_id, spool_id):
  """Everything spool_info.html needs, or an error string.

  Shared with /spool_trays_fragment so the polled tray grid is rendered from
  exactly the same data as the first page load.
  """
  if not tag_id and not spool_id:
    return None, "TAG ID or spool_id is required as a query parameter (e.g., ?tag_id=RFID123 or ?spool_id=1)"

  spool_id_int = None
  if spool_id is not None:
    try:
      spool_id_int = int(spool_id)
    except ValueError:
      return None, "Invalid spool_id provided"

  view = _build_ams_view()
  spools = mqtt_bambulab.fetchSpools()
  current_spool = None

  for spool in spools:
    if spool_id_int is not None and spool['id'] == spool_id_int:
      current_spool = spool
      if not tag_id:
        tag_value = spool.get("extra", {}).get("tag")
        if tag_value:
          tag_id = json.loads(tag_value)
      break

    if not tag_id:
      continue

    if not spool.get("extra", {}).get("tag"):
      continue

    tag = json.loads(spool["extra"]["tag"])
    if tag != tag_id:
      continue

    current_spool = spool
    break

  if not current_spool:
    return None, "Spool not found"

  view.update(tag_id=tag_id, current_spool=current_spool)
  return view, None


@app.route("/spool_info")
def spool_info():
  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")

  try:
    view, error = _build_spool_view(request.args.get("tag_id"), request.args.get("spool_id"))
    if error:
      return render_template('error.html', exception=error)
    return render_template('spool_info.html', **view)
  except Exception as e:
    traceback.print_exc()
    return render_template('error.html', exception=str(e))


@app.route("/spool_trays_fragment")
def spool_trays_fragment():
  """Just the tray grid of the spool page, for the poller. Quiet on failure."""
  try:
    view, error = _build_spool_view(request.args.get("tag_id"), request.args.get("spool_id"))
    if error:
      return "", 204
    return render_template('fragments/spool_trays.html', **view)
  except Exception:
    traceback.print_exc()
    return "", 204


@app.route("/spool/info/<int:spool_id>")
@app.route("/spool/show/<int:spool_id>")
def spoolman_compatible_spool_info(spool_id):
  query_params = {"spool_id": spool_id}
  tag_id = request.args.get("tag_id")

  if tag_id:
    query_params["tag_id"] = tag_id

  return redirect(url_for('spool_info', **query_params))


@app.route("/tray_load")
def tray_load():
  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")
  
  tag_id = request.args.get("tag_id")
  ams_id = request.args.get("ams")
  tray_id = request.args.get("tray")
  spool_id = request.args.get("spool_id")

  if not all([ams_id, tray_id, spool_id]):
    return render_template('error.html', exception="Missing AMS ID, or Tray ID or spool_id.")

  if READ_ONLY_MODE:
    return render_template('error.html', exception="Live read-only mode: assigning spools to trays is disabled.")

  try:
    # Update Spoolman with the selected tray
    spool_data = spoolman_client.getSpoolById(spool_id)
    locked = mqtt_bambulab.setActiveTray(spool_id, spool_data["extra"], ams_id, tray_id)
    setActiveSpool(ams_id, tray_id, spool_data)

    return redirect(url_for('home',
                            success_message=_assigned_message(spool_data, ams_id, tray_id),
                            warning_message=_mid_print_rebind_warning(locked, tray_id)))
  except Exception as e:
    traceback.print_exc()
    return render_template('error.html', exception=str(e))

def setActiveSpool(ams_id, tray_id, spool_data):
  if USE_TEST_DATA or READ_ONLY_MODE:
    return None

  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")
  
  ams_message = AMS_FILAMENT_SETTING
  ams_message["print"]["sequence_id"] = 0
  ams_message["print"]["ams_id"] = int(ams_id)
  ams_message["print"]["tray_id"] = int(tray_id)
  color_hex = _select_spool_color_hex(spool_data)
  if color_hex:
    ams_message["print"]["tray_color"] = color_hex.upper() + "FF"
  else:
    ams_message["print"]["tray_color"] = ""
      
  if "nozzle_temperature" in spool_data["filament"]["extra"]:
    nozzle_temperature_range = spool_data["filament"]["extra"]["nozzle_temperature"].strip("[]").split(",")
    ams_message["print"]["nozzle_temp_min"] = int(nozzle_temperature_range[0])
    ams_message["print"]["nozzle_temp_max"] = int(nozzle_temperature_range[1])
  else:
    nozzle_temperature_range_obj = generate_filament_temperatures(spool_data["filament"]["material"],
                                                                  spool_data["filament"]["vendor"]["name"])
    ams_message["print"]["nozzle_temp_min"] = int(nozzle_temperature_range_obj["filament_min_temp"])
    ams_message["print"]["nozzle_temp_max"] = int(nozzle_temperature_range_obj["filament_max_temp"])

  ams_message["print"]["tray_type"] = spool_data["filament"]["material"]

  filament_brand_code = {}
  filament_brand_code["brand_code"] = spool_data["filament"]["extra"].get("filament_id", "").strip('"')
  filament_brand_code["sub_brand_code"] = ""

  if filament_brand_code["brand_code"] == "":
    filament_brand_code = generate_filament_brand_code(spool_data["filament"]["material"],
                                                      spool_data["filament"]["vendor"]["name"],
                                                      spool_data["filament"]["extra"].get("type", ""))
    
  ams_message["print"]["tray_info_idx"] = filament_brand_code["brand_code"]

  # TODO: test sub_brand_code
  # ams_message["print"]["tray_sub_brands"] = filament_brand_code["sub_brand_code"]
  ams_message["print"]["tray_sub_brands"] = ""

  log(ams_message)
  mqtt_bambulab.publish(mqtt_bambulab.getMqttClient(), ams_message)

@app.route("/")
def home():
  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")

  try:
    view = _build_ams_view()
    return render_template('index.html',
                           success_message=request.args.get("success_message"),
                           warning_message=request.args.get("warning_message"),
                           **view)
  except Exception as e:
    traceback.print_exc()
    return render_template('error.html', exception=str(e))


def _build_ams_view():
  """Tray state for the home page, augmented with what Spoolman knows.

  Shared with /ams_trays_fragment so the polled refresh cannot drift from the
  first render.
  """
  last_ams_config = mqtt_bambulab.getLastAMSConfig()
  ams_data = last_ams_config.get("ams", [])
  vt_tray_data = last_ams_config.get("vt_tray", {})
  spool_list = mqtt_bambulab.fetchSpools()

  issue = False
  #TODO: Fix issue when external spool info is reset via bambulab interface
  _augment_tray(spool_list, vt_tray_data, EXTERNAL_SPOOL_AMS_ID, EXTERNAL_SPOOL_ID)
  issue |= vt_tray_data["issue"]

  for ams in ams_data:
    for tray in ams["tray"]:
      _augment_tray(spool_list, tray, ams["id"], tray["id"])
      issue |= tray["issue"]

  return {
      "ams_data": ams_data,
      "vt_tray_data": vt_tray_data,
      "issue": issue,
      "ams_labels": build_ams_labels(ams_data),
  }


@app.route("/ams_trays_fragment")
def ams_trays_fragment():
  """Just the tray grid, for the poller on the home page.

  The page renders from a cached AMS snapshot, so after a tap a tray could sit
  showing a stale "filament type mismatch" until it was reloaded by hand. Like
  the banner route, this stays quiet rather than erroring - it is polled.
  """
  try:
    return render_template('fragments/ams_trays.html', **_build_ams_view())
  except Exception:
    traceback.print_exc()
    return "", 204

def _assigned_message(spool_data, ams_id, tray_id):
  """"Blue PETG -> AMS slot 2" for the toast after an assignment.

  Named by colour and material rather than Spoolman id, and with the slot
  numbered the way the AMS labels it (tray ids are 0-based).
  """
  filament = spool_data.get("filament") or {}
  what = " ".join(p for p in (filament.get("name"), filament.get("material")) if p) or f"Spool {spool_data.get('id')}"
  try:
    ams_num, tray_num = int(ams_id), int(tray_id)
  except (TypeError, ValueError):
    return f"{what} assigned."
  if ams_num == EXTERNAL_SPOOL_AMS_ID:
    return f"{what} \u2192 external spool"
  unit = f"AMS {chr(ord('A') + ams_num)}" if ams_num else "AMS"
  return f"{what} \u2192 {unit} slot {tray_num + 1}"


def _mid_print_rebind_warning(locked, tray_id):
  """Message shown after rebinding a tray the running print is using.

  The rebind is never blocked - nothing new should stop you at the printer - but
  you get told, because this is the swap that used to move the whole slot's
  filament onto the next job's spool.
  """
  if not locked:
    return None
  try:
    channel = int(tray_id) + 1
  except (TypeError, ValueError):
    channel = tray_id
  return (f"Channel {channel} is in use by the running print. Its filament stays "
          f"charged to the spool that was on it, so this print's numbers stay "
          f"right; the new spool takes over when the print ends.")


def sort_spools(spools):
  def condition(item):
    # Ensure the item has an "extra" key and is a dictionary
    if not isinstance(item, dict) or "extra" not in item or not isinstance(item["extra"], dict):
      return False

    # Check the specified condition
    return item["extra"].get("tag") or item["extra"].get("tag") == ""

  # Sort with the custom condition: False values come first
  return sorted(spools, key=lambda spool: bool(condition(spool)))


def extract_materials(spools):
  materials = set()

  for spool in spools:
    filament = None

    if isinstance(spool, dict):
      filament = spool.get("filament")
    else:
      filament = getattr(spool, "filament", None)

    if isinstance(filament, dict):
      material = filament.get("material")
    else:
      material = getattr(filament, "material", None)

    if material:
      materials.add(material)

  return sorted(materials)

@app.route("/assign_tag")
def assign_tag():
  if not mqtt_bambulab.isMqttClientConnected():
    return render_template('error.html', exception="MQTT is disconnected. Is the printer online?")

  try:
    spools = sort_spools(mqtt_bambulab.fetchSpools())

    materials = extract_materials(spools)
    selected_materials = []
    requested_material = request.args.get("material")

    if requested_material and requested_material in materials:
      selected_materials.append(requested_material)

    return render_template('assign_tag.html', spools=spools, materials=materials, selected_materials=selected_materials)
  except Exception as e:
    traceback.print_exc()
    return render_template('error.html', exception=str(e))

@app.route("/write_tag")
def write_tag():
  try:
    spool_id = request.args.get("spool_id")

    if not spool_id:
      return render_template('error.html', exception="spool ID is required as a query parameter (e.g., ?spool_id=1)")

    # The new id is only saved to Spoolman once the tag has actually been
    # written (see write_tag_commit). Saving it here, as upstream does, meant
    # merely opening this page -- or cancelling -- orphaned the spool's
    # existing tag.
    myuuid = str(uuid.uuid4())
    return render_template('write_tag.html', myuuid=myuuid, spool_id=spool_id)
  except Exception as e:
    traceback.print_exc()
    return render_template('error.html', exception=str(e))

@app.route("/write_tag/commit", methods=["POST"])
def write_tag_commit():
  """Record a tag id on the spool after write_tag.html wrote it to the tag."""
  body = request.get_json(silent=True) or {}
  spool_id = body.get("spool_id")
  tag = body.get("tag")
  try:
    uuid.UUID(str(tag))
    int(spool_id)
  except (TypeError, ValueError):
    return {"ok": False, "error": "spool_id and a tag uuid are required"}, 400

  try:
    spoolman_client.patchExtraTags(spool_id, {}, {
      "tag": json.dumps(tag),
    })
    # patchExtraTags does not report HTTP failures, so read it back.
    saved = (spoolman_client.getSpoolById(spool_id).get("extra") or {}).get("tag")
    if not saved or json.loads(saved) != tag:
      return {"ok": False, "error": "Spoolman did not save the tag id"}, 502
  except Exception as e:
    traceback.print_exc()
    return {"ok": False, "error": str(e)}, 502
  return {"ok": True}

@app.route('/health', methods=['GET'])
def health():
  return "OK", 200

# Only the fields the pages actually draw. Hashing the whole payload would flip
# on every temperature report, and the tray dicts also collect the Spoolman
# fields _augment_tray writes into them, which change when a page renders.
_LIVE_TRAY_KEYS = ("id", "tray_type", "tray_sub_brands", "tray_color", "tray_uuid",
                   "tag_uid", "remain", "tray_info_idx", "cols")
_LIVE_PRINT_KEYS = ("gcode_state", "mc_percent", "layer_num", "total_layer_num",
                    "mc_remaining_time", "subtask_name", "ams_mapping")


def _live_digest():
  """A short fingerprint of what the live pages show.

  The pages poll /live_version every couple of seconds and only re-fetch their
  fragments (which hit Spoolman) when this changes, so polling fast stays cheap.
  Spoolman writes made by this app bump spoolman_client.CHANGE_COUNT; edits made
  in Spoolman's own UI are caught by the pages' slow fallback refresh instead.
  """
  def trays(items):
    return [{k: t.get(k) for k in _LIVE_TRAY_KEYS} for t in items or [] if isinstance(t, dict)]

  try:
    config = mqtt_bambulab.getLastAMSConfig()
    state = (mqtt_bambulab.PRINTER_STATE or {}).get("print", {})
    snapshot = [
      [{"id": a.get("id"), "humidity": a.get("humidity"), "tray": trays(a.get("tray"))}
       for a in config.get("ams", [])],
      trays([config.get("vt_tray") or {}]),
      {k: state.get(k) for k in _LIVE_PRINT_KEYS},
      spoolman_client.CHANGE_COUNT,
      mqtt_bambulab.isMqttClientConnected(),
    ]
    return hashlib.sha1(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()[:16]
  except Exception:
    traceback.print_exc()
    return ""


@app.route("/live_version")
def live_version():
  return {"v": _live_digest()}, 200, {"Cache-Control": "no-store"}


@app.route("/current_print_banner")
def current_print_banner():
  """Just the banner markup, for the poller in base.html.

  Deliberately never errors: the banner sits on every page, so a printer that
  has gone offline must make it go quiet, not take the page down with it (which
  is what home() does).
  """
  try:
    summary = mqtt_bambulab.current_print_summary()
  except Exception:
    traceback.print_exc()
    return ""
  return render_template('fragments/current_print.html', print_summary=summary)


@app.route("/print_history")
def print_history():
  spoolman_settings = spoolman_service.getSettings()

  try:
    def _to_float(value):
      try:
        return float(value)
      except (TypeError, ValueError):
        return None

    def _to_int(value):
      try:
        return int(value)
      except (TypeError, ValueError):
        return None

    page = max(int(request.args.get("page", 1)), 1)
  except ValueError:
    page = 1
  per_page = 50
  offset = max((page - 1) * per_page, 0)

  # Narrow the list to the rows that need fixing. Same predicates the
  # /api/v1/prints/attention chip counts, so a deep link from it lands on
  # exactly what it counted.
  filter_key = print_history_service.resolve_filter(request.args.get("filter"))

  ams_slot = request.args.get("ams_slot")
  print_id = request.args.get("print_id")
  spool_id = request.args.get("spool_id")
  old_spool_id = request.args.get("old_spool_id")

  if not old_spool_id:
    old_spool_id = -1

  if READ_ONLY_MODE and all([ams_slot, print_id, spool_id]):
    return render_template('error.html', exception="Live read-only mode: updating print-to-spool assignments is disabled.")

  def _consume_for_spool(spool_id_value, grams_value=None, length_value=None):
    if spool_id_value is None:
      return
    if length_value is not None:
      spoolman_client.consumeSpool(spool_id_value, use_length=length_value)
    elif grams_value is not None:
      spoolman_client.consumeSpool(spool_id_value, use_weight=grams_value)

  def _grams_from_length(spool_id_value, length_mm):
    spool = spoolman_client.getSpoolById(spool_id_value) or {}
    filament_data = spool.get("filament", {}) or {}
    radius_cm = (filament_data.get("diameter", 1.75) / 2) / 10
    volume_cm3 = math.pi * radius_cm * radius_cm * (length_mm / 10)
    return volume_cm3 * filament_data.get("density", 1.24)

  if all([ams_slot, print_id, spool_id]):
    filament = print_history_service.get_filament_for_slot(print_id, ams_slot)
    print_history_service.update_filament_spool(print_id, ams_slot, spool_id)

    # Who currently carries the charge for this slot. NULL when the print ran on a
    # tray with no spool bound, which is exactly the case we want to be able to fix.
    current_spool_id = _to_int(filament.get("spool_id"))
    requested_old_spool_id = _to_int(old_spool_id)
    stale_request = (
        requested_old_spool_id is not None
        and requested_old_spool_id != -1
        and requested_old_spool_id != current_spool_id
    )

    if current_spool_id != int(spool_id) and not stale_request:
      grams_used = _to_float(filament.get("grams_used"))
      length_used = _to_float(filament.get("length_used"))

      # Nothing was charged while the print ran - the tray had no spool bound, so the
      # tracker only recorded the length (or, with tracking off, nothing at all).
      # Fall back to the tracked length, then to the slicer estimate, otherwise
      # assigning a spool after the fact silently deducts zero.
      backfilled = not (grams_used or 0)
      if backfilled and not (length_used or 0):
        length_used = _to_float(filament.get("estimated_length"))
        grams_used = _to_float(filament.get("estimated_grams"))

      use_length = length_used is not None and length_used > 0

      if current_spool_id is not None and current_spool_id != -1:
        _consume_for_spool(
            current_spool_id,
            grams_value=-(grams_used or 0),
            length_value=-(length_used or 0) if use_length else None,
        )

      _consume_for_spool(
          spool_id,
          grams_value=grams_used,
          length_value=length_used if use_length else None,
      )

      if backfilled and (use_length or (grams_used or 0) > 0):
        # Write the charge back onto the history row so it stops reporting 0 g printed.
        if use_length:
          grams_used = _grams_from_length(spool_id, length_used)
        if grams_used:
          print_history_service.update_filament_grams_used(
              print_id, ams_slot, round(grams_used, 2),
              length_used=length_used if use_length else None,
          )
          # update_layer_tracking inserts the row if it is missing, and the schema
          # defaults status to RUNNING - so assigning a spool to an old print that
          # never got a tracking row would mint a brand new "Printing" row that can
          # never close. Stamp COMPLETED in that case; leave an existing row's
          # status (ABORTED, FAILED, ...) alone.
          tracking_fields = {
              "filament_grams_billed": round(
                  sum(
                      _to_float(row.get("grams_used")) or 0
                      for row in (print_history_service.get_all_filament_usage_for_print(print_id) or {}).values()
                  ),
                  2,
              ),
          }
          if not print_history_service.get_layer_tracking_for_prints([print_id]):
            tracking_fields["status"] = "COMPLETED"
          print_history_service.update_layer_tracking(print_id, **tracking_fields)

  live_print_id, _ = mqtt_bambulab.live_print_context()
  prints, total_prints = print_history_service.get_prints_with_filament(
      limit=per_page, offset=offset, filter_key=filter_key, live_print_id=live_print_id,
  )
  layer_tracking_map = print_history_service.get_layer_tracking_for_prints([print["id"] for print in prints])

  spool_list = mqtt_bambulab.fetchSpools()

  for print in prints:
    tracking_row = layer_tracking_map.get(print["id"])
    if tracking_row:
      status_key = (tracking_row.get("status") or "").upper()
      status_label, status_badge = LAYER_TRACKING_STATUS_DISPLAY.get(
          status_key, ("Unbekannt", "secondary")
      )
      total_layers = _to_int(tracking_row.get("total_layers"))
      layers_printed = _to_int(tracking_row.get("layers_printed")) or 0
      billed = _to_float(tracking_row.get("filament_grams_billed"))
      total_grams = _to_float(tracking_row.get("filament_grams_total"))

      progress = None
      if total_layers:
        progress = min(100, int(layers_printed / total_layers * 100))

      print["layer_tracking"] = {
        "status_label": status_label,
        "status_badge": status_badge,
        "layers_printed": layers_printed,
        "total_layers": total_layers,
        "progress_percent": progress,
        "filament_grams_billed": billed,
        "filament_grams_total": total_grams,
        "predicted_end_time": tracking_row.get("predicted_end_time"),
        "actual_end_time": tracking_row.get("actual_end_time"),
      }
    else:
      print["layer_tracking"] = None

    filament_usage_data = json.loads(print["filament_info"])
    filament_usage_sum = sum(
        _to_float(f.get("grams_used")) or 0 for f in filament_usage_data
    )
    tracking_total = (
        _to_float(print["layer_tracking"]["filament_grams_total"])
        if print["layer_tracking"]
        else None
    )
    print["display_filament_total"] = tracking_total if tracking_total is not None else filament_usage_sum

    print["filament_usage"] = filament_usage_data
    print["total_cost"] = 0

    for filament in print["filament_usage"]:
      if filament["spool_id"]:
        for spool in spool_list:
          if spool['id'] == filament["spool_id"]:
            filament["spool"] =  spool
            filament["cost"] = filament['grams_used'] * filament['spool']['cost_per_gram']
            print["total_cost"] += filament["cost"]
            break
  
  total_pages = max(1, math.ceil(total_prints / per_page))

  return render_template(
    'print_history.html',
    prints=prints,
    currencysymbol=spoolman_settings["currency_symbol"],
    page=page,
    total_pages=total_pages,
    per_page=per_page,
    filter_key=filter_key,
    filter_options=print_history_service.ATTENTION_FILTER_LABELS,
    total_prints=total_prints,
  )

@app.route("/print_select_spool")
def print_select_spool():

  try:
    ams_slot = request.args.get("ams_slot")
    print_id = request.args.get("print_id")
    old_spool_id = request.args.get("old_spool_id")
    
    change_spool = request.args.get("change_spool", "false").lower() == "true"
    # Carried so that assigning a spool returns to the same filtered view it was
    # reached from, instead of dumping you back on page 1 of everything.
    filter_key = print_history_service.resolve_filter(request.args.get("filter"))
    
    if not old_spool_id:
      old_spool_id = -1

    if not all([ams_slot, print_id]):
      return render_template('error.html', exception="Missing spool ID or print ID.")

    spools = mqtt_bambulab.fetchSpools()

    materials = extract_materials(spools)
    selected_materials = []

    filament = print_history_service.get_filament_for_slot(print_id, ams_slot)

    try:
      filament_material = filament["filament_type"] if filament else None

      if filament_material and filament_material in materials:
        selected_materials.append(filament_material)
    except Exception:
      pass

    return render_template(
      'print_select_spool.html',
      spools=spools,
      ams_slot=ams_slot,
      print_id=print_id,
      old_spool_id=old_spool_id,
      change_spool=change_spool,
      filter_key=filter_key,
      materials=materials,
      selected_materials=selected_materials,
    )
  except Exception as e:
    traceback.print_exc()
    return render_template('error.html', exception=str(e))

# Register REST API blueprint
from api_routes import api_bp
app.register_blueprint(api_bp)
