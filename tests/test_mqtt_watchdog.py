import time

import mqtt_bambulab


class _Thread:
  def __init__(self, alive):
    self._alive = alive

  def is_alive(self):
    return self._alive


class _Client:
  def __init__(self, alive):
    self._thread = _Thread(alive)


def _setup(monkeypatch, alive, last_message_at):
  monkeypatch.setattr(mqtt_bambulab, "MQTT_CLIENT", _Client(alive))
  monkeypatch.setattr(mqtt_bambulab, "MQTT_CLIENT_CONNECTED", True)
  monkeypatch.setattr(mqtt_bambulab, "LAST_MESSAGE_AT", last_message_at)


def test_healthy_when_thread_alive_and_recent(monkeypatch):
  _setup(monkeypatch, True, time.monotonic())
  assert mqtt_bambulab._connection_healthy()
  assert mqtt_bambulab.isMqttClientConnected()


def test_unhealthy_when_thread_dead(monkeypatch):
  _setup(monkeypatch, False, time.monotonic())
  assert not mqtt_bambulab._connection_healthy()
  assert not mqtt_bambulab.isMqttClientConnected()


def test_unhealthy_when_silent(monkeypatch):
  _setup(monkeypatch, True, time.monotonic() - mqtt_bambulab.STALE_AFTER - 1)
  assert not mqtt_bambulab._connection_healthy()
  assert not mqtt_bambulab.isMqttClientConnected()
