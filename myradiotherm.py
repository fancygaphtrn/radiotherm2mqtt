#!/usr/bin/env python3
"""Bridge a Radio Thermostat CT50/CT80 to MQTT.

Requires: requests, paho-mqtt>=2.0

Example config.ini:

    [downstairs]
    DEVICE_NAME = downstairs_thermostat
    TSTAT_IP    = 192.168.1.100
    MQTT_ID     = tstat_downstairs
    BROKER      = 192.168.1.50
    PORT        = 1883
    USERNAME    = mqtt_user
    PASSWORD    = mqtt_password

Design notes:
  * Only the main thread talks to the thermostat. MQTT callbacks just put
    commands on a queue, so requests never overlap and paho's network thread
    is never blocked by slow/retrying HTTP calls.
  * After every command the main loop polls immediately and publishes the
    *real* state, rather than echoing the requested value optimistically.
"""

import argparse
import json
import logging
import math
import queue
import signal
import sys
import threading
import time
from configparser import ConfigParser, NoOptionError, NoSectionError
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

import paho.mqtt.client as mqtt
import requests

log = logging.getLogger("myradiotherm")

# Seconds. A status poll takes about 2 s on the thermostat.
UPDATE_DELAY = 8
ERROR_DELAY = 5
TIMEOUT = 5
MAX_RETRIES = 5
FULL_UPDATE = 600           # republish every state topic this often
CLOCK_SYNC_INTERVAL = 86400  # re-set the thermostat clock daily (drift / DST)
RETAIN_STATE = True         # retain per-field state topics so HA sees them after a restart


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    device_name: str
    tstat_ip: str
    mqtt_id: str
    broker: str
    port: int
    username: Optional[str]
    password: Optional[str]

    @classmethod
    def load(cls, path: str, section: str) -> "Config":
        parser = ConfigParser()
        if not parser.read(path):
            raise SystemExit(f"Could not read configuration file: {path}")
        try:
            return cls(
                device_name=parser.get(section, "DEVICE_NAME"),
                tstat_ip=parser.get(section, "TSTAT_IP"),
                mqtt_id=parser.get(section, "MQTT_ID"),
                broker=parser.get(section, "BROKER"),
                port=parser.getint(section, "PORT", fallback=1883),
                username=parser.get(section, "USERNAME", fallback=None),
                password=parser.get(section, "PASSWORD", fallback=None),
            )
        except NoSectionError:
            raise SystemExit(f"Section [{section}] not found in {path}")
        except NoOptionError as ex:
            raise SystemExit(f"Missing option in [{section}]: {ex.option}")


class Topics:
    def __init__(self, device: str):
        stat = f"climate/stat/{device}"
        cmnd = f"climate/cmnd/{device}"
        self.status = f"{stat}/status"
        self.hvac_action = f"{stat}/hvac_action"
        self.current_temp = f"{stat}/current_temperature"
        self.target_temp = f"{stat}/target_temperature"
        self.target_temp_low = f"{stat}/target_temperature_low"
        self.target_temp_high = f"{stat}/target_temperature_high"
        self.fan = f"{stat}/fan"
        self.fan_mode = f"{stat}/fan_mode"
        self.mode = f"{stat}/mode"
        self.hold = f"{stat}/hold"
        self.set_temp = f"{cmnd}/settemp"
        self.set_temp_low = f"{cmnd}/settemp_low"
        self.set_temp_high = f"{cmnd}/settemp_high"
        self.set_mode = f"{cmnd}/setmode"
        self.set_fan = f"{cmnd}/setfan"
        self.set_hold = f"{cmnd}/sethold"
        self.available = f"climate/tele/{device}/available"


# --------------------------------------------------------------------------
# Thermostat
# --------------------------------------------------------------------------

class CT50:
    """Interface for Radio Thermostat CT50/CT80 thermostats (HTTP API).

    Not thread-safe by design: call from a single thread.

    Args:
        address: IP address of the thermostat
        stop: event that aborts retry waits when set (for fast shutdown)
        error_delay: seconds to wait between retries
        max_retries: maximum number of attempts per request
        timeout: HTTP request timeout in seconds
    """

    CODE_TO_TEMP_MODE = {0: "off", 1: "heat", 2: "cool", 3: "auto"}
    TEMP_MODE_TO_CODE = {v: k for k, v in CODE_TO_TEMP_MODE.items()}

    CODE_TO_FAN_MODE = {0: "auto", 1: "circulate", 2: "on"}
    FAN_MODE_TO_CODE = {v: k for k, v in CODE_TO_FAN_MODE.items()}

    CODE_TO_TEMP_STATE = {0: "off", 1: "heat", 2: "cool"}
    CODE_TO_FAN_STATE = {0: "off", 1: "on"}

    CODE_TO_HOLD_MODE = {0: "program", 1: "hold"}
    HOLD_MODE_TO_CODE = {v: k for k, v in CODE_TO_HOLD_MODE.items()}

    def __init__(self, address, stop: threading.Event,
                 error_delay=ERROR_DELAY, max_retries=MAX_RETRIES, timeout=TIMEOUT):
        self.base_url = f"http://{address}/"
        self.stop = stop
        self.error_delay = error_delay
        self.max_retries = max_retries
        self.timeout = timeout
        self.current_status: Optional[dict] = None

    # -- HTTP ---------------------------------------------------------------

    def _request(self, method: str, cmd: str, payload: Optional[dict] = None):
        url = self.base_url + cmd
        for attempt in range(1, self.max_retries + 1):
            try:
                r = requests.request(method, url, json=payload, timeout=self.timeout)
                if r.status_code == 200:
                    return r
                log.warning("%s %s -> HTTP %s %s (attempt %d/%d)",
                            method, cmd, r.status_code, r.text, attempt, self.max_retries)
            except requests.RequestException as ex:
                log.warning("%s %s failed (attempt %d/%d): %r",
                            method, cmd, attempt, self.max_retries, ex)
            # Wait between attempts (not after the last); bail out if shutting down.
            if attempt < self.max_retries and self.stop.wait(self.error_delay):
                return None
        log.error("%s %s: max retries exceeded", method, cmd)
        return None

    def _post(self, description: str, payload: dict) -> bool:
        log.info("Setting %s", description)
        if self._request("POST", "tstat", payload) is None:
            log.warning("Thermostat set %s failed", description)
            return False
        return True

    # -- Status -------------------------------------------------------------

    def update_status(self) -> Optional[dict]:
        """Fetch and normalise thermostat state. Returns None on failure."""
        r = self._request("GET", "tstat")
        if r is None:
            return None

        try:
            stat = dict(r.json())
            mode = self.CODE_TO_TEMP_MODE[stat.pop("tmode")]
            hvac_status = self.CODE_TO_TEMP_STATE[stat.pop("tstate")]
            fan_mode = self.CODE_TO_FAN_MODE[stat.pop("fmode")]
            fan_state = self.CODE_TO_FAN_STATE[stat.pop("fstate")]
            hold_mode = self.CODE_TO_HOLD_MODE[stat.pop("hold")]
            stat.pop("t_type_post", None)
        except (ValueError, TypeError, KeyError) as ex:
            log.error("Unexpected status response: %r", ex)
            return None

        stat.update(mode=mode, hvac_status=hvac_status, fan_mode=fan_mode,
                    fan_state=fan_state, hold_mode=hold_mode)

        # The CT50 reports t_heat / t_cool only when relevant to the current mode.
        if mode == "heat":
            stat["target_temp"] = stat.get("t_heat", "")
        elif mode == "cool":
            stat["target_temp"] = stat.get("t_cool", "")
        else:  # off, or auto (use target_temp_low / target_temp_high)
            stat["target_temp"] = ""
        stat["target_temp_low"] = stat.get("t_heat")
        stat["target_temp_high"] = stat.get("t_cool")

        if hvac_status == "heat":
            stat["hvac_action"] = "heating"
        elif hvac_status == "cool":
            stat["hvac_action"] = "cooling"
        elif fan_state == "on":
            stat["hvac_action"] = "fan"
        elif mode == "off":
            stat["hvac_action"] = "off"
        else:
            stat["hvac_action"] = "idle"

        self.current_status = stat
        return stat

    # -- Commands (all return True on success) ------------------------------

    @staticmethod
    def _parse_temp(value: str) -> Optional[float]:
        try:
            temp = float(value)
        except (TypeError, ValueError):
            temp = math.nan
        if not math.isfinite(temp):
            log.warning("Invalid temperature: %r", value)
            return None
        return temp

    def set_temp(self, value: str) -> bool:
        """Set the single target temperature (heat or cool mode only)."""
        temp = self._parse_temp(value)
        if temp is None:
            return False
        if self.current_status is None:
            log.error("No current status available; cannot set temperature")
            return False
        mode = self.current_status["mode"]
        if mode == "heat":
            return self._post(f"target temp to {temp}", {"t_heat": temp})
        if mode == "cool":
            return self._post(f"target temp to {temp}", {"t_cool": temp})
        log.warning("Use settemp_low/settemp_high in mode %r (settemp ignored)", mode)
        return False

    def set_temp_low(self, value: str) -> bool:
        temp = self._parse_temp(value)
        return temp is not None and self._post(f"heat setpoint to {temp}", {"t_heat": temp})

    def set_temp_high(self, value: str) -> bool:
        temp = self._parse_temp(value)
        return temp is not None and self._post(f"cool setpoint to {temp}", {"t_cool": temp})

    def set_mode(self, value: str) -> bool:
        value = value.lower()
        if value not in self.TEMP_MODE_TO_CODE:
            log.warning("Invalid HVAC mode: %r", value)
            return False
        return self._post(f"HVAC mode to {value}", {"tmode": self.TEMP_MODE_TO_CODE[value]})

    def set_fan(self, value: str) -> bool:
        value = value.lower()
        if value not in self.FAN_MODE_TO_CODE:
            log.warning("Invalid fan mode: %r", value)
            return False
        return self._post(f"fan to {value}", {"fmode": self.FAN_MODE_TO_CODE[value]})

    def set_hold(self, value: str) -> bool:
        value = value.lower()
        if value not in self.HOLD_MODE_TO_CODE:
            log.warning("Invalid hold mode: %r", value)
            return False
        return self._post(f"hold mode to {value}", {"hold": self.HOLD_MODE_TO_CODE[value]})

    def set_clock(self) -> bool:
        n = datetime.now()
        return self._post("clock", {"time": {"day": n.weekday(), "hour": n.hour, "minute": n.minute}})


# --------------------------------------------------------------------------
# MQTT bridge
# --------------------------------------------------------------------------

class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.topics = Topics(cfg.device_name)
        self.stop = threading.Event()
        self.commands: "queue.Queue[Optional[tuple]]" = queue.Queue()
        self.force_full = threading.Event()   # set on (re)connect: republish everything
        self.tstat = CT50(cfg.tstat_ip, self.stop)

        t = self.topics
        self.handlers: dict[str, Callable[[str], bool]] = {
            t.set_temp: self.tstat.set_temp,
            t.set_temp_low: self.tstat.set_temp_low,
            t.set_temp_high: self.tstat.set_temp_high,
            t.set_mode: self.tstat.set_mode,
            t.set_fan: self.tstat.set_fan,
            t.set_hold: self.tstat.set_hold,
        }
        # status key -> state topic
        self.state_topics = {
            "hvac_action": t.hvac_action,
            "temp": t.current_temp,
            "target_temp": t.target_temp,
            "target_temp_low": t.target_temp_low,
            "target_temp_high": t.target_temp_high,
            "fan_state": t.fan,
            "fan_mode": t.fan_mode,
            "mode": t.mode,
            "hold_mode": t.hold,
        }

        self.previous: dict = {}              # last published value per key (main thread only)
        self.available: Optional[bool] = None  # last published availability (main thread only)
        self.client = self._make_client()

    # -- MQTT setup / callbacks (run on paho's thread: keep them quick) -----

    def _make_client(self) -> mqtt.Client:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.cfg.mqtt_id)
        if self.cfg.username:
            client.username_pw_set(self.cfg.username, self.cfg.password)
        client.will_set(self.topics.available, "offline", retain=True)
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        client.on_log = lambda c, u, level, buf: log.debug("mqtt: %s %s", level, buf)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        return client

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connection failed: %s", reason_code)
            return
        log.info("Connected to MQTT broker")
        for topic in self.handlers:
            client.subscribe(topic)
        self.force_full.set()   # (re)publish availability + all state

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        if reason_code.is_failure:
            log.warning("Unexpected MQTT disconnect (%s); paho will reconnect", reason_code)

    def _on_message(self, client, userdata, msg):
        handler = self.handlers.get(msg.topic)
        if handler is None:
            return
        try:
            payload = msg.payload.decode().strip()
        except UnicodeDecodeError:
            log.warning("Undecodable payload on %s", msg.topic)
            return
        log.info("Command %s: %r", msg.topic, payload)
        self.commands.put((handler, payload))

    # -- Main loop (the only thread that touches the thermostat) ------------

    def request_stop(self):
        self.stop.set()
        self.commands.put(None)   # wake the main loop

    def run(self):
        self.client.connect_async(self.cfg.broker, self.cfg.port)
        self.client.loop_start()   # retries the first connection and reconnects automatically
        try:
            self.tstat.set_clock()
            last_clock_sync = time.monotonic()
            last_full = 0.0

            while not self.stop.is_set():
                self._drain_commands()
                if self.stop.is_set():
                    break

                now = time.monotonic()
                if now - last_clock_sync >= CLOCK_SYNC_INTERVAL:
                    self.tstat.set_clock()
                    last_clock_sync = now

                full = self.force_full.is_set() or now - last_full >= FULL_UPDATE
                if full:
                    self.force_full.clear()
                    last_full = now
                    self.previous.clear()
                    self.available = None
                    log.info("Sending full update...")

                try:
                    self._poll_and_publish()
                except Exception:
                    log.exception("Unexpected error in update loop")
        finally:
            self._shutdown()

    def _drain_commands(self):
        """Wait up to UPDATE_DELAY for a command; run it and any others queued."""
        try:
            item = self.commands.get(timeout=UPDATE_DELAY)
        except queue.Empty:
            return
        while item is not None:
            handler, payload = item
            try:
                handler(payload)
            except Exception:
                log.exception("Command %s(%r) failed", getattr(handler, "__name__", handler), payload)
            try:
                item = self.commands.get_nowait()
            except queue.Empty:
                return

    def _poll_and_publish(self):
        status = self.tstat.update_status()
        if status is None:
            log.info("Update status failed")
            self._set_available(False)
            return

        self._set_available(True)
        self.client.publish(self.topics.status, json.dumps(status), retain=False)
        log.debug("Status: %r", status)

        for key, topic in self.state_topics.items():
            value = status.get(key)
            if value is None or self.previous.get(key) == value:
                continue
            self.client.publish(topic, value, retain=RETAIN_STATE)
            self.previous[key] = value
            log.info("Updating %s: %s", key, value)

    def _set_available(self, available: bool):
        if self.available != available:
            self.available = available
            self.client.publish(self.topics.available, "online" if available else "offline", retain=True)

    def _shutdown(self):
        log.info("Stopping...")
        info = self.client.publish(self.topics.available, "offline", retain=True)
        try:
            info.wait_for_publish(timeout=2)
        except (ValueError, RuntimeError):
            pass   # not connected; the broker will send the last-will
        self.client.disconnect()
        self.client.loop_stop()
        log.info("Stopped")


# --------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Radio Thermostat CT50/CT80 to MQTT bridge")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    parser.add_argument("-c", "--config", required=True, help="Path to configuration file")
    parser.add_argument("-d", "--device", required=True, help="Device section in configuration file")
    args = parser.parse_args()

    logging.basicConfig(stream=sys.stdout, level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s - %(levelname)s - %(message)s")
    log.info("Starting (config: %s, device: %s)", args.config, args.device)

    cfg = Config.load(args.config, args.device)
    log.debug("Config: %s", {**cfg.__dict__, "password": "****" if cfg.password else None})

    bridge = Bridge(cfg)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda signum, frame: bridge.request_stop())

    bridge.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
