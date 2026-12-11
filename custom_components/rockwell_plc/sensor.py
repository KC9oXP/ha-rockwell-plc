"""Sensors: numeric / string tags."""

from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import RockwellEntity, entities_for

_LOGGER = logging.getLogger(__name__)

# Gaps longer than this many scan intervals (or 60 s, whichever is longer) are not
# integrated, so a PLC outage or HA restart doesn't invent energy.
MAX_GAP_SCANS = 5
MIN_MAX_GAP_S = 60.0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    entities: list[SensorEntity] = entities_for(entry, "sensor", RockwellSensor)
    for cfg in entry.runtime_data.tags:
        if cfg.energy_name:
            entities.append(RockwellEnergySensor(entry.runtime_data.coordinator, entry, cfg, reverse=False))
        if cfg.energy_reverse_name:
            entities.append(RockwellEnergySensor(entry.runtime_data.coordinator, entry, cfg, reverse=True))
    async_add_entities(entities)


class RockwellSensor(RockwellEntity, SensorEntity):
    def __init__(self, coordinator, entry, cfg) -> None:
        super().__init__(coordinator, entry, cfg)
        self._attr_native_unit_of_measurement = cfg.unit
        self._attr_suggested_display_precision = cfg.precision
        if cfg.device_class:
            try:
                self._attr_device_class = SensorDeviceClass(cfg.device_class)
            except ValueError:
                _LOGGER.warning("%s: unknown sensor device_class '%s' ignored", cfg.tag, cfg.device_class)
        if cfg.state_class:
            try:
                self._attr_state_class = SensorStateClass(cfg.state_class)
            except ValueError:
                _LOGGER.warning("%s: unknown state_class '%s' ignored", cfg.tag, cfg.state_class)

    @property
    def native_value(self) -> Any:
        raw = self.raw
        if isinstance(raw, (dict, list, tuple)):
            return None  # structures/arrays are exposed as an attribute instead
        if isinstance(raw, bool):
            return int(raw)
        if isinstance(raw, str):
            return raw[:255]
        return self.cfg.to_ha(raw)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(self._attr_extra_state_attributes)
        raw = self.raw
        if isinstance(raw, (dict, list, tuple)):
            attrs["value"] = raw
        return attrs


class RockwellEnergySensor(RockwellEntity, RestoreSensor):
    """kWh total built from a power tag (trapezoidal Riemann sum), for the Energy dashboard.

    Forward counts positive power, reverse counts negative power, so one signed battery
    power tag can feed both "energy into battery" and "energy out of battery".
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator, entry, cfg, reverse: bool) -> None:
        super().__init__(coordinator, entry, cfg)
        self._reverse = reverse
        self._attr_name = cfg.energy_reverse_name if reverse else cfg.energy_name
        self._attr_unique_id = f"{entry.entry_id}_{cfg.key}_{'energy_reverse' if reverse else 'energy'}"
        self._attr_icon = None
        self._kw_factor = cfg.power_to_kw or 0.001
        self._total = 0.0
        self._last_kw: float | None = None
        self._last_t: float | None = None
        self._attr_extra_state_attributes = {
            **self._attr_extra_state_attributes,
            "source": "integrated from power tag",
            "direction": "negative power" if reverse else "positive power",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, (int, float)):
            self._total = float(last.native_value)
        self._sample()

    @property
    def native_value(self) -> float:
        return round(self._total, 6)

    def _power_kw(self) -> float | None:
        raw = self.raw
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        kw = float(self.cfg.to_ha(raw)) * self._kw_factor
        return max(-kw, 0.0) if self._reverse else max(kw, 0.0)

    def _sample(self) -> None:
        kw = self._power_kw() if super().available else None
        now = time.monotonic()
        if kw is None:
            self._last_kw = self._last_t = None
            return
        if self._last_kw is not None and self._last_t is not None:
            dt = now - self._last_t
            interval = self.coordinator.update_interval
            max_gap = max(MIN_MAX_GAP_S, MAX_GAP_SCANS * interval.total_seconds()) if interval else MIN_MAX_GAP_S
            if 0 < dt <= max_gap:
                self._total += (self._last_kw + kw) / 2.0 * dt / 3600.0
        self._last_kw, self._last_t = kw, now

    @callback
    def _handle_coordinator_update(self) -> None:
        self._sample()
        super()._handle_coordinator_update()

    @property
    def available(self) -> bool:
        # Keep showing the running total through short tag dropouts.
        return True
