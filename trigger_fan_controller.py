#!/usr/bin/env python3

import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("trigger_fan_controller")

#==========================================#
#   CONFIGURATION                          #
#   ADD ENV VAR?                           #
#==========================================#
COOLERCONTROL_BASE_URL = os.environ.get("COOLERCONTROL_URL", "http://localhost:11987")
COOLERCONTROL_TOKEN = os.environ.get("COOLERCONTROL_TOKEN", "")
POLL_INTERVAL_SECONDS = 2.0


#==========================================#
#   CLASS DEFINITIONS                      #
#==========================================#
@dataclass
class TriggerPoint:
    trigger_temp: float
    idle_temp: float
    duty: int
    profile_uid: str

    def __post_init__(self):
        if self.idle_temp >= self.trigger_temp:
            raise ValueError(
                f"idle_temp ({self.idle_temp}) must be lower than " f"trigger_temp({self.trigger_temp})"
                )
        if not (0 <= self.duty <= 100):
            raise ValueError(f"duty must be 0-100, got {self.duty}")

@dataclass
class FanChannelConfig:
    name: str
    device_uid: str
    channel_name: str
    temp_device_uid: str
    temp_sensor_key: str
    base_duty: int
    base_profile_uid: str
    triggers: list = field(default_factory=list)


#==========================================#
#   INSTANTIATE CHANNELS                   #
#==========================================#
CHANNELS = [
    FanChannelConfig()
]


#==========================================#
#   COOLERCONTROL CLIENT                   #
#==========================================#
class CoolerControlClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def get_temp(self, device_uid: str, sensor_key: str):
        try:
            resp = self.session.get(f"{self.base_url}/status", timeout=5)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as e:
            log.error("Failed to fetch /status: %s", e)
            return None

        for device in data.get("devices", []):
            if device.get("uid") != device_uid:
                continue
            history = device.get("status_history", [])
            if not history:
                return None
            latest = history[-1]
            for temp in latest.get("temps", []):
                if temp.get("name") == sensor_key:
                    return float(temp.get("temp"))
        return None

    def assign_profile(self, device_uid: str, channel_name: str, profile_uid: str) -> bool:
        url = f"{self.base_url}/devices/{device_uid}/settings/{channel_name}/profile"
        payload = {"profile_uid": profile_uid}
        try:
            resp = self.session.put(url, json=payload, timeout=5)
            resp.raise_for_status()
            return True
        except requests.RequestException as e:
            log.error(
                "Failed to assign profile %s to %s/%s: %s",
                profile_uid, device_uid, channel_name, e,
            )
            return False

    def list_profiles(self):
        try:
            resp = self.session.get(f"{self.base_url}/profiles", timeout=5)
            resp.raise_for_status()
            return resp.json().get("profiles", [])
        except requests.RequestException as e:
            log.error("Failed to fetch /profiles: %s", e)
            return None


#==========================================#
#   MAIN LOGIC                             #
#==========================================#
class TriggerLatchController:
    def __init__(self, config: FanChannelConfig):
        self.config = config
        self.triggers = sorted(config.triggers, key=lambda t: t.trigger_temp)
        self.latched = [False] * len(self.triggers)
        self.last_profile_uid: Optional[str] = None

    def update(self, current_temp: float):
        for i, trig in enumerate(self.triggers):
            if not self.latched[i] and current_temp >= trig.trigger_temp:
                self.latched[i] = True
                log.info(
                    "[%s] trigger engaged: temp=%.1f >= %.1f -> duty %d%%",
                    self.config.name, current_temp, trig.trigger_temp, trig.duty,
                )
            elif self.latched[i] and current_temp <= trig.idle_temp:
                self.latched[i] = False
                log.info(
                    "[%s] trigger released: temp=%.1f <= %.1f (idle)",
                    self.config.name, current_temp, trig.idle_temp,
                )

        active = [t for t, on in zip(self.triggers, self.latched) if on]
        if active:
            winner = max(active, key=lambda t: t.duty)
            return winner.duty, winner.profile_uid
        return self.config.base_duty, self.config.base_profile_uid


#==========================================#
#   MAIN FUNCTION                          #
#==========================================#
def main():
    if not COOLERCONTROL_TOKEN:
        log.warning(
            "No COOLERCONTROL_TOKEN set. If you've enabled Access Protection "
            "in CoolerControl, requests will be rejected. Generate a "
            "Write-access token under Settings -> Access Protection."
        )

    client = CoolerControlClient(COOLERCONTROL_BASE_URL, COOLERCONTROL_TOKEN)
    controllers = [TriggerLatchController(cfg) for cfg in CHANNELS]

    log.info("Starting trigger fan controller for %d channel(s)", len(controllers))

    while True:
        for ctrl in controllers:
            cfg = ctrl.config
            temp = client.get_temp(cfg.temp_device_uid, cfg.temp_sensor_key)
            if temp is None:
                continue

            target_duty, target_profile_uid = ctrl.update(temp)

            if target_profile_uid != ctrl.last_profile_uid:
                if client.assign_profile(cfg.device_uid, cfg.channel_name, target_profile_uid):
                    log.info(
                        "[%s] temp=%.1f°C -> duty %d%% (profile %s)",
                        cfg.name, temp, target_duty, target_profile_uid,
                    )
                    ctrl.last_profile_uid = target_profile_uid

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Stopped.")
        sys.exit(0)
