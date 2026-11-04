import requests
from config import SPOOLMAN_API_URL, SPOOL_SORTING
import json
from logger import append_to_rotating_file, log

SPOOLMAN_LOG_FILE = "/home/app/logs/spoolman.log"


# Bumped on every write to Spoolman, so /live_version can tell the pages their
# spool numbers are stale without them having to re-fetch the spool list.
CHANGE_COUNT = 0

def _log_spoolman_change(action, spool_id=None, payload=None, status=None):
  global CHANGE_COUNT
  CHANGE_COUNT += 1
  parts = [action]

  if spool_id is not None:
    parts.append(f"spool_id={spool_id}")

  if status is not None:
    parts.append(f"status={status}")

  if payload is not None:
    try:
      payload_str = json.dumps(payload)
    except TypeError:
      payload_str = str(payload)
    parts.append(f"payload={payload_str}")

  try:
    append_to_rotating_file(SPOOLMAN_LOG_FILE, " | ".join(parts))
  except Exception:
    pass

def patchExtraTags(spool_id, old_extras, new_extras):
  for key, value in new_extras.items():
    old_extras[key] = value

  resp = requests.patch(f"{SPOOLMAN_API_URL}/spool/{spool_id}", json={
    "extra": old_extras
  })
  _log_spoolman_change(
    "patch_extra_tags",
    spool_id=spool_id,
    payload={"extra": old_extras},
    status=resp.status_code,
  )
  #print(resp.text)
  #print(resp.status_code)


def getSpoolById(spool_id):
  response = requests.get(f"{SPOOLMAN_API_URL}/spool/{spool_id}")
  #print(response.status_code)
  #print(response.text)
  return response.json()


def fetchSpoolList():
  if SPOOL_SORTING:
    response = requests.get(f"{SPOOLMAN_API_URL}/spool?sort={SPOOL_SORTING}")
  else:
    response = requests.get(f"{SPOOLMAN_API_URL}/spool")
    
  #print(response.status_code)
  #print(response.text)
  return response.json()

def consumeSpool(spool_id, use_weight=None, use_length=None):
  if use_weight is None and use_length is None:
    raise ValueError("use_weight or use_length is required")

  payload = {}
  if use_weight is not None:
    payload["use_weight"] = use_weight
  if use_length is not None:
    payload["use_length"] = use_length

  log(f'Consuming {payload} from spool {spool_id}')

  response = requests.put(f"{SPOOLMAN_API_URL}/spool/{spool_id}/use", json=payload)
  _log_spoolman_change(
    "consume_spool",
    spool_id=spool_id,
    payload=payload,
    status=response.status_code,
  )
  # Empty is empty: a spool the tally has run to zero leaves the active list.
  try:
    remaining = response.json().get("remaining_weight")
  except ValueError:
    remaining = None
  if response.ok and remaining is not None and remaining <= 0:
    markSpoolEmpty(spool_id)

def markSpoolEmpty(spool_id):
  """The printer ran a spool out, so it is empty whatever the tally says. What
  the tally misses (feed-path leftovers, load primes) otherwise lingers as a
  few phantom grams that the next print plans around."""
  payload = {"remaining_weight": 0, "archived": True}
  log(f'Spool {spool_id} is empty; setting remaining weight to 0 and archiving it')
  response = requests.patch(f"{SPOOLMAN_API_URL}/spool/{spool_id}", json=payload)
  _log_spoolman_change(
    "mark_spool_empty",
    spool_id=spool_id,
    payload=payload,
    status=response.status_code,
  )

def fetchSettings():
  response = requests.get(f"{SPOOLMAN_API_URL}/setting/")
  #print(response.status_code)
  #print(response.text)

  # JSON in ein Python-Dictionary laden
  data = response.json()

  # Extrahiere die Werte aus den relevanten Feldern
  extra_fields_spool = json.loads(data["extra_fields_spool"]["value"])
  extra_fields_filament = json.loads(data["extra_fields_filament"]["value"])
  base_url = data["base_url"]["value"]
  currency = data["currency"]["value"]

  settings = {}
  settings["extra_fields_spool"] = extra_fields_spool 
  settings["extra_fields_filament"] = extra_fields_filament
  settings["base_url"] = base_url.replace('"', '')
  settings["currency"] = currency.replace('"', '')

  return settings
