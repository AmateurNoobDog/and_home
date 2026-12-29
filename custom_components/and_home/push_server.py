"""TCP push server for receiving device-initiated reports."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.config_entries import ConfigEntry
    from .coordinator import Wb2Coordinator

from .const import CONF_HOST, CONF_HOST_IP, CONF_MAC, CONF_PORT, DEFAULT_PORT, DOMAIN, normalize_mac
from .ip_refresh import async_update_device_address

_LOGGER = logging.getLogger(__name__)

PUSH_PORT = 9101
_MAX_RETRIES = 3
_RETRY_DELAY = 2  # seconds


class PushServer:
    """Singleton TCP server that receives push reports from devices."""

    _instance: PushServer | None = None

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._server: asyncio.Server | None = None
        self._ip_map: dict[str, str] = {}  # ip -> entry_id
        self._starting: bool = False

    @classmethod
    def get_instance(cls, hass: HomeAssistant) -> PushServer:
        if cls._instance is None:
            cls._instance = cls(hass)
        return cls._instance

    def register(self, entry: ConfigEntry) -> None:
        """Register a config entry for push updates. Maps IP -> coordinator."""
        self.unregister(entry)
        entry_id = entry.entry_id
        host = entry.data.get(CONF_HOST, "")
        host_ip = entry.data.get(CONF_HOST_IP) or host
        if host_ip:
            self._ip_map[host_ip] = entry_id
        if host and host != host_ip:
            self._ip_map[host] = entry_id
        _LOGGER.debug("Registered push target: %s (ip=%s)", entry_id, host_ip)

    def unregister(self, entry: ConfigEntry) -> None:
        entry_id = entry.entry_id
        to_remove = [k for k, v in self._ip_map.items() if v == entry_id]
        for k in to_remove:
            del self._ip_map[k]

    def _coordinator_for_ip(self, ip: str) -> Wb2Coordinator | None:
        entry_id = self._ip_map.get(ip)
        if entry_id and entry_id in self.hass.data.get(DOMAIN, {}):
            return self.hass.data[DOMAIN][entry_id]
        return None

    async def _try_adopt_unknown_ip(self, src_ip: str) -> bool:
        """Learn a device's new IP by matching the MAC reported at src_ip."""
        from .tcp_client import probe_device

        probed: dict[int, object] = {}
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            mac = entry.data.get(CONF_MAC)
            if not mac:
                continue
            port = entry.data.get(CONF_PORT, DEFAULT_PORT)
            if port not in probed:
                probed[port] = await probe_device(src_ip, port, timeout=0.5)
            info = probed[port]
            if info is not None and normalize_mac(getattr(info, "mac", "")) == normalize_mac(mac):
                if not await async_update_device_address(self.hass, entry, src_ip, port):
                    self.register(entry)
                _LOGGER.info("Learned new IP %s for device %s from push", src_ip, entry.title)
                return True
        return False

    async def async_start(self) -> None:
        if self._server is not None or self._starting:
            return
        self._starting = True
        for attempt in range(_MAX_RETRIES):
            try:
                self._server = await asyncio.start_server(
                    self._handle_client, "0.0.0.0", PUSH_PORT
                )
                _LOGGER.info("Push server listening on port %d", PUSH_PORT)
                return
            except OSError as err:
                if attempt < _MAX_RETRIES - 1:
                    _LOGGER.warning(
                        "Port %d in use (attempt %d/%d), retrying in %ds...",
                        PUSH_PORT, attempt + 1, _MAX_RETRIES, _RETRY_DELAY,
                    )
                    await asyncio.sleep(_RETRY_DELAY)
                else:
                    _LOGGER.warning(
                        "Push server port %d unavailable after %d attempts: %s",
                        PUSH_PORT, _MAX_RETRIES, err,
                    )

    async def async_stop(self) -> None:
        """Shutdown the push server and release resources."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self._starting = False
        PushServer._instance = None
        _LOGGER.info("Push server stopped")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        addr = writer.get_extra_info("peername")
        src_ip = addr[0] if addr else ""
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not line:
                return
            data = json.loads(line.decode())

            # Match by TCP source IP; learn a new IP by MAC if unrecognized.
            coordinator = self._coordinator_for_ip(src_ip)
            if coordinator is None and await self._try_adopt_unknown_ip(src_ip):
                coordinator = self._coordinator_for_ip(src_ip)
            if coordinator:
                from .tcp_client import Wb2State

                state = Wb2State.from_dict(data)
                coordinator.async_set_updated_data(state)
                _LOGGER.debug("Push update from %s: %d entities",
                              src_ip, len(state.entities))
            else:
                _LOGGER.debug("Push from unknown IP %s", src_ip)
        except asyncio.TimeoutError:
            _LOGGER.debug("Push timeout from %s", addr)
        except Exception as exc:
            _LOGGER.debug("Push handler error from %s: %s", addr, exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
