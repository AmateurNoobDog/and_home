"""Button entities for AND Home devices (data-driven by entity id)."""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, device_info
from .coordinator import Wb2Coordinator

_LOGGER = logging.getLogger(__name__)

# Commands pressed on a button may run long device-side flows (radar mode switch
# performs up to three config round-trips); the default 3s client timeout is too
# short and would surface as "Button ... failed".
BUTTON_CMD_TIMEOUT = 10.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: Wb2Coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = []
    for edef in coordinator.device_info.entities:
        if edef.type == "button":
            entities.append(Wb2Button(coordinator, edef))
    async_add_entities(entities)


class Wb2Button(CoordinatorEntity[Wb2Coordinator], ButtonEntity):
    """Button entity driven by device-reported entity definition."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: Wb2Coordinator, edef) -> None:
        super().__init__(coordinator)
        self._dev_id = edef.id                    # id used on the wire (device side)
        self.entity_id = f"button.{edef.id.lower()}"    # HA 公开属性，添加前设置以指定 entity_id
        self._action = edef.action
        self._attr_unique_id = f"{DOMAIN}_{edef.id}"
        self._attr_name = edef.name
        self._attr_icon = edef.icon
        self._attr_device_info = device_info(coordinator)

    async def async_press(self) -> None:
        try:
            # Buttons trigger device-side commands (e.g. radar mode switch) that
            # may take several seconds, so allow a longer timeout.
            await self.coordinator.client.send_cmd(self._action, self._dev_id,
                                                   timeout=BUTTON_CMD_TIMEOUT)
        except Exception as err:
            _LOGGER.error("Button %s failed: %s", self._action,
                          f"{type(err).__name__}: {err}")
