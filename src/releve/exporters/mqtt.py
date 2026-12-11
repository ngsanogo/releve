"""MQTT exporter, with Home Assistant discovery.

Retained topics:

    {base_topic}/{pdl}/state                                  one usage point, JSON
    {base_topic}/rte/state                                    today's Tempo and Ecowatt, JSON
    {discovery_prefix}/sensor/releve_{pdl}/{key}/config  discovery
    {discovery_prefix}/sensor/releve_rte/{key}/config    discovery

A value the cache cannot state truthfully — yesterday not published yet, a
week with a missing day — is null (Home Assistant shows "unknown"), never a
misleading zero. Discovery follows the configuration: a sensor whose dataset
is disabled gets an empty retained config, which removes it. Topics, JSON keys
and unique ids are stable, so entities survive upgrades.

The connection lives only for a delivery: connect, publish, wait for every
acknowledgement, disconnect.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import paho.mqtt.client as paho
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.reasoncodes import ReasonCode

from releve.clock import Clock, paris_today, utc_now
from releve.config import MqttSettings, UsagePointSettings
from releve.errors import ExportError
from releve.state import rte_state, state
from releve.store import Store

TIMEOUT_SECONDS = 10.0

Message = tuple[str, str]
Deliver = Callable[[MqttSettings, Sequence[Message]], None]


@dataclass(frozen=True, slots=True)
class Sensor:
    key: str
    name: str
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    icon: str | None = None

    def config(self, unique_prefix: str, state_topic: str, device: dict[str, Any]) -> str:
        fields: dict[str, Any] = {
            "unique_id": f"{unique_prefix}_{self.key}",
            "name": self.name,
            "state_topic": state_topic,
            "value_template": f"{{{{ value_json.{self.value_key} }}}}",
            "device": device,
            "unit_of_measurement": self.unit,
            "device_class": self.device_class,
            "state_class": self.state_class,
            "icon": self.icon,
        }
        return json.dumps({k: v for k, v in fields.items() if v is not None}, sort_keys=True)

    @property
    def value_key(self) -> str:
        suffix = {"kWh": "_kwh", "VA": "_va"}.get(self.unit or "", "")
        return f"{self.key}{suffix}"


# Rolling totals are not meter readings: no state_class, so Home Assistant does
# not build long-term statistics from them (the home_assistant exporter does).
_ENERGY = {"unit": "kWh", "device_class": "energy"}
CONSUMPTION_SENSORS = (
    Sensor("energy_yesterday", "Energy yesterday", **_ENERGY),
    Sensor("energy_last_7_days", "Energy last 7 days", **_ENERGY),
    Sensor("energy_last_30_days", "Energy last 30 days", **_ENERGY),
)
MAX_POWER_SENSORS = (
    Sensor(
        "max_power_yesterday",
        "Max power yesterday",
        unit="VA",
        device_class="apparent_power",
        state_class="measurement",
    ),
)
PRODUCTION_SENSORS = (
    Sensor("production_yesterday", "Production yesterday", **_ENERGY),
    Sensor("production_last_7_days", "Production last 7 days", **_ENERGY),
    Sensor("production_last_30_days", "Production last 30 days", **_ENERGY),
)
RTE_SENSORS = (
    Sensor("tempo_today", "Tempo today", icon="mdi:calendar-today"),
    Sensor("ecowatt_today", "Ecowatt today", icon="mdi:lightning-bolt"),
)


class MqttExporter:
    name = "mqtt"

    def __init__(
        self,
        settings: MqttSettings,
        usage_points: Sequence[UsagePointSettings],
        *,
        rte: bool,
        clock: Clock = utc_now,
        deliver: Deliver | None = None,
    ) -> None:
        self._settings = settings
        self._usage_points = usage_points
        self._rte = rte
        self._clock = clock
        self._deliver = deliver or deliver_with_paho
        self.sink = f"mqtt {settings.host}:{settings.port}"

    def export(self, store: Store, *, after_run: int, up_to_run: int) -> str:
        del after_run, up_to_run  # the state is recomputed from the cache on every pass
        messages = self.messages(store, paris_today(self._clock()))
        self._deliver(self._settings, messages)
        return f"{len(messages)} retained messages published"

    def messages(self, store: Store, today: date) -> list[Message]:
        base = self._settings.base_topic
        messages: list[Message] = []
        for up in self._usage_points:
            state_topic = f"{base}/{up.id}/state"
            if self._settings.home_assistant_discovery:
                device = {
                    "identifiers": [f"releve_{up.id}"],
                    "name": f"Electricity meter {up.id}",
                    "manufacturer": "releve",
                    "model": "Electricity meter cache",
                }
                wanted = (
                    (CONSUMPTION_SENSORS, up.consumption),
                    (MAX_POWER_SENSORS, up.max_power),
                    (PRODUCTION_SENSORS, up.production),
                )
                for sensors, enabled in wanted:
                    messages.extend(
                        self._discovery(f"releve_{up.id}", sensors, enabled, state_topic, device)
                    )
            messages.append((state_topic, json.dumps(state(store, up, today), sort_keys=True)))
        # Turned off, the grid signals are cleared rather than left behind: a retained
        # message outlives the setting, and the last Tempo color would stay "today".
        state_topic = f"{base}/rte/state"
        if self._settings.home_assistant_discovery:
            device = {
                "identifiers": ["releve_rte"],
                "name": "Grid signals",
                "model": "Grid signals",
                "manufacturer": "releve",
            }
            messages.extend(
                self._discovery("releve_rte", RTE_SENSORS, self._rte, state_topic, device)
            )
        rte = json.dumps(rte_state(store, today), sort_keys=True) if self._rte else ""
        messages.append((state_topic, rte))
        return messages

    def _discovery(
        self,
        unique_prefix: str,
        sensors: Sequence[Sensor],
        enabled: bool,
        state_topic: str,
        device: dict[str, Any],
    ) -> list[Message]:
        prefix = self._settings.discovery_prefix
        return [
            (
                f"{prefix}/sensor/{unique_prefix}/{sensor.key}/config",
                sensor.config(unique_prefix, state_topic, device) if enabled else "",
            )
            for sensor in sensors
        ]


def deliver_with_paho(settings: MqttSettings, messages: Sequence[Message]) -> None:
    """Publish retained QoS 1 messages and wait until the broker acknowledged each."""
    client = paho.Client(CallbackAPIVersion.VERSION2)
    if settings.username:
        client.username_pw_set(settings.username, settings.password.get_secret_value() or None)
    connected = threading.Event()
    refusals: list[str] = []

    def on_connect(
        client: paho.Client,
        userdata: Any,
        flags: paho.ConnectFlags,
        reason_code: ReasonCode,
        properties: Any,
    ) -> None:
        del client, userdata, flags, properties
        if reason_code.is_failure:
            refusals.append(str(reason_code))
        connected.set()

    client.on_connect = on_connect
    destination = f"{settings.host}:{settings.port}"
    try:
        if settings.tls:
            # Inside the try: a missing or unreadable CA file fails this export only.
            client.tls_set(ca_certs=str(settings.tls_ca_certs) if settings.tls_ca_certs else None)
        client.connect(settings.host, settings.port)
        client.loop_start()
        if not connected.wait(TIMEOUT_SECONDS):
            raise ExportError(f"MQTT broker {destination} did not answer within {TIMEOUT_SECONDS}s")
        if refusals:
            raise ExportError(f"MQTT broker {destination} refused the connection: {refusals[0]}")
        pending = [
            (topic, client.publish(topic, payload, qos=1, retain=True))
            for topic, payload in messages
        ]
        for topic, info in pending:
            info.wait_for_publish(timeout=TIMEOUT_SECONDS)
            if not info.is_published():
                raise ExportError(f"MQTT broker {destination} did not acknowledge {topic}")
    except (OSError, ValueError, RuntimeError) as exc:
        raise ExportError(f"MQTT delivery to {destination} failed: {exc}") from exc
    finally:
        client.disconnect()
        client.loop_stop()
