"""Config flow for the AND Home integration."""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address, ip_address
import logging
from typing import Any

from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .const import (
    CONF_DEVICE_NAME,
    CONF_HOST_IP,
    CONF_MAC,
    CONF_TYPE,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DEFAULT_TYPE,
    DOMAIN,
    SCAN_TIMEOUT,
    normalize_mac,
    short_mac,
)
from .ip_refresh import async_update_device_address, candidate_hosts
from .tcp_client import Wb2DeviceInfo, probe_device

_LOGGER = logging.getLogger(__name__)

MANUAL_OPTION = "manual"


class Wb2ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for AND Home."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._scan_task: asyncio.Task[dict[str, Wb2DeviceInfo]] | None = None
        self._scan_found: dict[str, Wb2DeviceInfo] | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step: scan the local network directly."""
        return await self.async_step_scan()

    async def async_step_scan(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to scan the LAN for AND Home devices."""
        hosts = await candidate_hosts(self.hass)
        if not hosts:
            return self.async_abort(reason="no_network")

        self._scan_task = self.hass.async_create_task(self._scan(hosts))
        return self.async_show_progress(
            step_id="scan_progress",
            progress_action="scanning_lan",
            progress_task=self._scan_task,
        )

    async def _scan(self, hosts: list[str]) -> dict[str, Wb2DeviceInfo]:
        """Probe candidate hosts concurrently, return {host: Wb2DeviceInfo}."""
        semaphore = asyncio.Semaphore(64)

        async def probe(host: str) -> tuple[str, Wb2DeviceInfo] | None:
            async with semaphore:
                info = await probe_device(host, DEFAULT_PORT, timeout=SCAN_TIMEOUT)
                if info is not None:
                    return host, info
            return None

        results = await asyncio.gather(*(probe(h) for h in hosts))
        return {
            host: info
            for host, info in (item for item in results if item is not None)
        }

    async def async_step_scan_progress(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for the scan to finish and hand off to the result step."""
        if self._scan_task is None:
            return self.async_show_progress_done(next_step_id="scan_failed")

        if not self._scan_task.done():
            return self.async_show_progress(
                step_id="scan_progress",
                progress_action="scanning_lan",
                progress_task=self._scan_task,
            )

        if exception := self._scan_task.exception():
            _LOGGER.error("LAN scan failed: %s", exception)
            return self.async_show_progress_done(next_step_id="scan_failed")

        found = self._scan_task.result()
        if not found:
            return self.async_show_progress_done(next_step_id="no_devices_found")

        self._scan_found = found
        return self.async_show_progress_done(next_step_id="pick")

    async def async_step_scan_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Abort when the scan fails."""
        return self.async_abort(reason="scan_failed")

    async def async_step_no_devices_found(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show option to manually enter IP when no devices found."""
        if user_input is not None:
            return await self.async_step_manual()
        return self.async_show_form(
            step_id="no_devices_found",
            data_schema=vol.Schema(
                {
                    vol.Required("next"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="manual",
                                    label="手动输入 IP 地址",
                                )
                            ]
                        )
                    ),
                }
            ),
        )

    async def async_step_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show scan results or create an entry for a scanned device."""
        if CONF_HOST not in (user_input or {}):
            existing_hosts = {
                entry.data.get(CONF_HOST)
                for entry in self._async_current_entries()
            }
            existing_macs = {
                normalize_mac(entry.data.get(CONF_MAC))
                for entry in self._async_current_entries()
                if entry.data.get(CONF_MAC)
            }
            options: list[SelectOptionDict] = [
                SelectOptionDict(
                    value=host,
                    label=f"{info.name} ({short_mac(info.mac) or host})",
                )
                for host, info in sorted((self._scan_found or {}).items())
                if host not in existing_hosts
                and normalize_mac(info.mac) not in existing_macs
            ]
            options.append(
                SelectOptionDict(value=MANUAL_OPTION, label="手动输入 IP 地址")
            )
            return self.async_show_form(
                step_id="pick",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_HOST): SelectSelector(
                            SelectSelectorConfig(options=options)
                        ),
                    }
                ),
            )
        host = user_input[CONF_HOST]
        if host == MANUAL_OPTION:
            return await self.async_step_manual()
        info = (self._scan_found or {}).get(host)
        return await self._create_entry(host, DEFAULT_PORT, info)

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manually enter the device address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            try:
                ip = ip_address(host)
                if not isinstance(ip, IPv4Address):
                    raise ValueError
            except ValueError:
                errors[CONF_HOST] = "invalid_ip"
            else:
                info = await probe_device(host, port, timeout=1.0)
                if info is not None:
                    return await self._create_entry(host, port, info)
                errors["base"] = "cannot_connect"
            return self.async_show_form(
                step_id="manual",
                data_schema=self._manual_schema(host, port),
                errors=errors,
            )
        return self.async_show_form(
            step_id="manual", data_schema=self._manual_schema()
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle zeroconf discovery."""
        name = discovery_info.name
        host_ip = str(discovery_info.ip_address)
        props = discovery_info.properties
        port = int(props.get("port", DEFAULT_PORT))

        instance = name.split(".")[0]
        parts = instance.split("-", 2)
        dtype = parts[1] if len(parts) > 1 else DEFAULT_TYPE
        mac_suffix = parts[2] if len(parts) > 2 else ""

        matched_entries: list[ConfigEntry] = []
        seen_entries: set[str] = set()
        for entry in self._async_current_entries():
            entry_host = entry.data.get(CONF_HOST)
            entry_mac = normalize_mac(entry.data.get(CONF_MAC))
            suffix = normalize_mac(mac_suffix)
            if (
                entry_host == instance
                or (suffix and entry_mac and entry_mac.endswith(suffix))
                or (suffix and entry.unique_id == mac_suffix)
            ):
                if entry.entry_id not in seen_entries:
                    seen_entries.add(entry.entry_id)
                    matched_entries.append(entry)

        if matched_entries:
            # Known device announced a possibly new IP: verify by MAC and
            # refresh its address in place instead of asking to re-add it.
            info = await probe_device(host_ip, port, timeout=1.0)
            for entry in matched_entries:
                entry_mac = normalize_mac(entry.data.get(CONF_MAC))
                if info and entry_mac and normalize_mac(info.mac) == entry_mac:
                    await async_update_device_address(self.hass, entry, host_ip, port)
                elif entry.data.get(CONF_HOST) == instance and not entry_mac:
                    await async_update_device_address(self.hass, entry, host_ip, port)
            return self.async_abort(reason="already_configured")

        await self.async_set_unique_id(mac_suffix)
        self._abort_if_unique_id_configured()

        self._discovery_info = {
            "host": instance,
            "host_ip": host_ip,
            "port": port,
            "type": dtype,
            "mac_suffix": mac_suffix,
            "instance": instance,
        }

        info = await probe_device(host_ip, port, timeout=1.0)
        if info and info.model and info.name:
            display_name = f"{info.model} {info.name}"
        elif info and info.model:
            display_name = info.model
        else:
            display_name = instance

        self.context["title_placeholders"] = {"name": display_name}
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={"name": display_name},
        )

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm zeroconf discovery."""
        info_data = self._discovery_info
        if info_data is None:
            return self.async_abort(reason="cannot_connect")

        info = await probe_device(info_data["host_ip"], info_data["port"], timeout=1.0)
        if info is None:
            return self.async_abort(reason="cannot_connect")

        return await self._create_entry(
            info_data["host"], info_data["port"], info, host_ip=info_data["host_ip"]
        )

    @staticmethod
    def _manual_schema(host: str | None = None, port: int = DEFAULT_PORT) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_HOST, default=host or ""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
                vol.Required(CONF_PORT, default=port): cv.positive_int,
            }
        )

    async def _create_entry(
        self, host: str, port: int, info: Wb2DeviceInfo | None = None,
        host_ip: str | None = None,
    ) -> ConfigFlowResult:
        mac = info.mac if info else None
        normalized_mac = normalize_mac(mac)

        for existing in self._async_current_entries():
            existing_host = existing.data.get(CONF_HOST)
            existing_port = existing.data.get(CONF_PORT)
            existing_mac = normalize_mac(existing.data.get(CONF_MAC))

            if existing_host == host and existing_port == port:
                return self.async_abort(reason="already_configured")
            if normalized_mac and existing_mac and normalized_mac == existing_mac:
                return self.async_abort(reason="already_configured")

        short = short_mac(mac)
        model = info.model if info else None
        dev_name = info.name if info and info.name else None
        default_name = DEFAULT_NAME
        if model and dev_name:
            title = f"{model} {dev_name}"
        elif model and short:
            title = f"{model} {short}"
        elif short:
            title = f"AND Home {short}"
        else:
            title = f"AND Home {host}"
        data = {
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_DEVICE_NAME: dev_name or default_name,
            CONF_MAC: mac,
            CONF_TYPE: DEFAULT_TYPE,
        }
        if host_ip:
            data[CONF_HOST_IP] = host_ip
        entry = self.async_create_entry(title=title, data=data)
        return entry
