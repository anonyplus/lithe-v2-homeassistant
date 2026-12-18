"""Home Assistant integration for the replacement speaker's authenticated API."""

from datetime import timedelta
import asyncio
import logging
from uuid import uuid4

from homeassistant.const import Platform
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
import voluptuous as vol

from .output import confirmed_output
from .lithe_native_ha.client import (
    AdminRequiredError,
    CooldownError,
    NativeClient,
    NativeClientError,
    UnauthorizedError,
)

DOMAIN = "lithe_speaker"
_LOGGER = logging.getLogger(__name__)
PLATFORMS = [
    Platform.BUTTON,
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
]
ADMIN_FIELDS = frozenset({"airplay_auth_enabled", "bluetooth_pin_enabled"})


def _resolve_coordinators(hass, raw_device_ids):
    device_ids = [raw_device_ids] if isinstance(raw_device_ids, str) else list(raw_device_ids or [])
    if not device_ids:
        raise HomeAssistantError("Select at least one Lithe speaker device")
    dev_reg = dr.async_get(hass)
    seen = set()
    coordinators = []
    for device_id in device_ids:
        device = dev_reg.async_get(device_id)
        if device is None:
            raise HomeAssistantError(f"Unknown device {device_id}")
        matched = False
        for entry_id in device.config_entries:
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is not None and entry.domain == DOMAIN and getattr(entry, "runtime_data", None) is not None:
                matched = True
                if entry.entry_id not in seen:
                    seen.add(entry.entry_id)
                    coordinators.append(entry.runtime_data)
        if not matched:
            raise HomeAssistantError(f"Device {device_id} is not an active Lithe Speaker")
    return coordinators


def _register_services(hass):
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("services_registered"):
        return

    async def handle_set_admin_password(call):
        for coordinator in _resolve_coordinators(hass, call.data["device_id"]):
            await coordinator.async_set_admin_password(
                call.data["new_password"],
                current_password=call.data.get("current_password", ""),
                disable_ssh=call.data.get("disable_ssh"),
            )

    async def handle_unlock_admin(call):
        for coordinator in _resolve_coordinators(hass, call.data["device_id"]):
            await coordinator.async_unlock_admin(call.data["password"])

    async def handle_lock_admin(call):
        for coordinator in _resolve_coordinators(hass, call.data["device_id"]):
            await coordinator.async_lock_admin()

    async def handle_set_device_name(call):
        for coordinator in _resolve_coordinators(hass, call.data["device_id"]):
            await coordinator.async_set_device_name(call.data["name"])

    async def _run_priority_batch(call, action_name, runner):
        coordinators = _resolve_coordinators(hass, call.data["device_id"])
        results = await asyncio.gather(
            *(runner(coord) for coord in coordinators),
            return_exceptions=True,
        )
        errors = []
        for coord, result in zip(coordinators, results):
            if isinstance(result, Exception):
                _LOGGER.warning("%s failed for %s (%s): %s", action_name, coord.name, coord.device_id, result)
                errors.append(f"{coord.name}: {result}")
        if len(errors) == len(coordinators):
            raise HomeAssistantError("; ".join(errors))

    async def handle_set_priority_lock(call):
        await _run_priority_batch(
            call,
            "set_priority_lock",
            lambda coordinator: coordinator.async_set_playback_priority(
                priority=call.data.get("priority", "high"),
                owner=call.data.get("owner", "Home Assistant"),
                label=call.data.get("label", ""),
                ttl_seconds=call.data.get("ttl_seconds", 420),
            ),
        )

    async def handle_clear_priority_lock(call):
        await _run_priority_batch(
            call,
            "clear_priority_lock",
            lambda coordinator: coordinator.async_clear_playback_priority(
                force=bool(call.data.get("force", False)),
            ),
        )

    hass.services.async_register(
        DOMAIN,
        "set_admin_password",
        handle_set_admin_password,
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("new_password"): cv.string,
            vol.Optional("current_password", default=""): cv.string,
            vol.Optional("disable_ssh"): cv.boolean,
        }),
    )
    hass.services.async_register(
        DOMAIN,
        "unlock_admin",
        handle_unlock_admin,
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("password"): cv.string,
        }),
    )
    hass.services.async_register(
        DOMAIN,
        "lock_admin",
        handle_lock_admin,
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
        }),
    )
    hass.services.async_register(
        DOMAIN,
        "set_device_name",
        handle_set_device_name,
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("name"): cv.string,
        }),
    )
    hass.services.async_register(
        DOMAIN,
        "set_priority_lock",
        handle_set_priority_lock,
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("priority", default="high"): vol.In(["normal", "high"]),
            vol.Optional("owner", default="Home Assistant"): cv.string,
            vol.Optional("label", default=""): cv.string,
            vol.Optional("ttl_seconds", default=420): vol.All(vol.Coerce(int), vol.Range(min=0, max=86400)),
        }),
    )
    hass.services.async_register(
        DOMAIN,
        "clear_priority_lock",
        handle_clear_priority_lock,
        schema=vol.Schema({
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("force", default=False): cv.boolean,
        }),
    )
    domain_data["services_registered"] = True


def _unregister_services(hass):
    domain_data = hass.data.get(DOMAIN, {})
    if not domain_data.get("services_registered"):
        return
    for name in (
        "set_admin_password",
        "unlock_admin",
        "lock_admin",
        "set_device_name",
        "set_priority_lock",
        "clear_priority_lock",
    ):
        hass.services.async_remove(DOMAIN, name)
    domain_data["services_registered"] = False


async def async_setup_entry(hass, entry):
    entry.runtime_data = SpeakerCoordinator(hass, entry)
    await entry.runtime_data.async_config_entry_first_refresh()
    _register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_unload_entry(hass, entry):
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        remaining = [e for e in hass.config_entries.async_entries(DOMAIN)
                     if e.entry_id != entry.entry_id and getattr(e, "runtime_data", None) is not None]
        if not remaining:
            _unregister_services(hass)
    return unloaded


async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


class SpeakerCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        super().__init__(hass, logging.getLogger(__name__), name=entry.title, config_entry=entry,
                         update_interval=timedelta(seconds=5), always_update=False)
        self.device_id = entry.data["device_id"]
        self.entry = entry
        self.runtime_fingerprint = ""
        self._capabilities_boot = None
        self._admin_password = entry.options.get("admin_password") or ""
        self._admin_token = None
        self.lock = asyncio.Lock()
        self.client = NativeClient(entry.data["url"], self.device_id, entry.data["fingerprint"],
                                   entry.data["token"], allow_lan=True)

    async def _async_update_data(self):
        async with self.lock:
            try:
                snapshot = await self.hass.async_add_executor_job(self._fetch_snapshot)
            except UnauthorizedError as error:
                raise ConfigEntryAuthFailed("Speaker pairing needs to be renewed") from error
            except (NativeClientError, OSError, ValueError) as error:
                raise UpdateFailed(str(error)) from error
        device_name = ((snapshot.get("network") or {}).get("device_name") or "").strip()
        if device_name:
            self._sync_device_name(device_name)
        return snapshot

    def _sync_device_name(self, device_name: str):
        clean = (device_name or "").strip()
        if not clean:
            return
        self.name = clean
        entry = getattr(self, "entry", None)
        if entry is not None and getattr(entry, "title", None) != clean:
            config_entries = getattr(self.hass, "config_entries", None)
            if config_entries is not None and hasattr(config_entries, "async_update_entry"):
                config_entries.async_update_entry(entry, title=clean)
        hass_data = getattr(self.hass, "data", None)
        if isinstance(hass_data, dict) and "device_registry" in hass_data:
            registry = dr.async_get(self.hass)
            if device := registry.async_get_device(identifiers={(DOMAIN, self.device_id)}):
                if device.name != clean:
                    registry.async_update_device(device.id, name=clean)

    def _fetch_snapshot(self):
        state = self.client.get_state()
        if self._capabilities_boot != state["boot_id"]:
            try:
                self.runtime_fingerprint = self.client.get_capabilities().get("runtime_fingerprint", "")
            except UnauthorizedError:
                raise
            except (NativeClientError, OSError):
                self.runtime_fingerprint = ""
            else:
                self._capabilities_boot = state["boot_id"]
        try:
            audio = self.client.get_hardware_audio()
        except UnauthorizedError:
            raise
        except (NativeClientError, OSError):
            audio = {}
        admin = {}
        if hasattr(self.client, "get_admin_status"):
            try:
                admin = self.client.get_admin_status(admin_token=getattr(self, "_admin_token", None))
            except UnauthorizedError:
                raise
            except (NativeClientError, OSError):
                admin = {}
        network = {}
        if hasattr(self.client, "get_network_status"):
            try:
                network = self.client.get_network_status()
            except UnauthorizedError:
                raise
            except (NativeClientError, OSError):
                network = {}
        return {**state, "hardware_audio": audio, "admin": admin, "network": network}

    def _run_admin_sync(self, func):
        try:
            return func(self._admin_token)
        except AdminRequiredError:
            self._admin_token = None
            if not self._admin_password:
                raise
            unlocked = self.client.unlock_admin(self._admin_password)
            self._admin_token = unlocked.get("admin_token")
            return func(self._admin_token)

    async def _run_admin_action(self, func, error_message):
        async with self.lock:
            try:
                return await self.hass.async_add_executor_job(lambda: self._run_admin_sync(func))
            except AdminRequiredError as error:
                raise HomeAssistantError(
                    "Admin Mode is locked on this speaker. Add the Admin password in Configure or unlock Admin Mode first."
                ) from error
            except CooldownError as error:
                raise HomeAssistantError("Too many failed admin password attempts; try again shortly") from error
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError(f"{error_message}: {error}") from error

    async def async_verify_runtime(self):
        async with self.lock:
            try:
                caps = await self.hass.async_add_executor_job(self.client.get_capabilities)
            except (NativeClientError, OSError) as error:
                raise HomeAssistantError("Cannot verify the speaker release for grouping") from error
            self.runtime_fingerprint = caps.get("runtime_fingerprint", "")
            return self.runtime_fingerprint

    async def async_update_hardware_audio(self, **change):
        async with self.lock:
            try:
                audio = await self.hass.async_add_executor_job(
                    lambda: self.client.update_hardware_audio(**change)
                )
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError("Speaker volume or input change failed") from error
            self.async_set_updated_data({**self.data, "hardware_audio": audio})

    async def async_set_playback_priority(
        self,
        priority: str = "high",
        owner: str = "Home Assistant",
        label: str = "",
        ttl_seconds: int = 420,
    ):
        async with self.lock:
            try:
                audio = await self.hass.async_add_executor_job(
                    lambda: self.client.set_playback_priority(
                        priority=priority,
                        owner=owner,
                        label=label,
                        ttl_seconds=ttl_seconds,
                    )
                )
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError(f"Setting playback priority failed: {error}") from error
            self.async_set_updated_data({**self.data, "hardware_audio": audio})

    async def async_clear_playback_priority(self, *, force: bool = False):
        async with self.lock:
            try:
                audio = await self.hass.async_add_executor_job(
                    lambda: self.client.clear_playback_priority(
                        force=force,
                        admin_token=self.admin_token if force else None,
                    )
                )
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError(f"Clearing playback priority failed: {error}") from error
            self.async_set_updated_data({**self.data, "hardware_audio": audio})

    def _write_and_refresh(self, field, value, *, admin_token=None):
        before = self.client.get_state()
        command_id = uuid4().hex
        self.client.submit_command(command_id, field, value, timeout_ms=1500, admin_token=admin_token)
        receipt = self.client.wait_command(command_id, poll_interval=0.125)
        return before["boot_id"], receipt, self._fetch_snapshot()

    async def async_set(self, field, value):
        async with self.lock:
            try:
                def run():
                    if field in ADMIN_FIELDS:
                        return self._run_admin_sync(lambda tok: self._write_and_refresh(field, value, admin_token=tok))
                    return self._write_and_refresh(field, value)

                boot_id, receipt, snapshot = await self.hass.async_add_executor_job(run)
            except AdminRequiredError as error:
                raise HomeAssistantError(
                    "Admin Mode is locked on this speaker. Add the Admin password in Configure or unlock Admin Mode first."
                ) from error
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError("Speaker change could not be confirmed") from error
            self.async_set_updated_data(snapshot)
            setting = snapshot["settings"].get(field, {})
            if (snapshot["boot_id"] != boot_id or receipt["status"] != "confirmed"
                    or not setting.get("fresh") or setting.get("reported") != value
                    or (field == "output" and confirmed_output(snapshot) != value)):
                raise HomeAssistantError(f"Speaker change was not confirmed ({receipt['status']})")

    async def async_set_airplay_password(self, password):
        snapshot = await self._run_admin_action(
            lambda tok: (self.client.set_airplay_password(password, admin_token=tok), self._fetch_snapshot())[1],
            "AirPlay password update failed",
        )
        self.async_set_updated_data(snapshot)

    async def async_set_bluetooth_pin(self, pin):
        snapshot = await self._run_admin_action(
            lambda tok: (self.client.set_bluetooth_pin(pin, admin_token=tok), self._fetch_snapshot())[1],
            "Bluetooth PIN update failed",
        )
        self.async_set_updated_data(snapshot)

    async def async_set_management_pin(self, pin):
        await self._run_admin_action(
            lambda tok: self.client.set_management_pin(pin, admin_token=tok),
            "Management PIN update failed",
        )

    async def async_set_device_name(self, name):
        async with self.lock:
            try:
                def op():
                    res = self.client.set_device_name(name)
                    snapshot = self._fetch_snapshot()
                    return res, snapshot

                res, snapshot = await self.hass.async_add_executor_job(op)
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError(f"Speaker rename failed: {error}") from error
        updated_name = (res.get("device_name") or name).strip()
        self.async_set_updated_data(snapshot)
        if updated_name:
            self._sync_device_name(updated_name)

    async def async_set_ssh_enabled(self, enabled):
        def op(tok):
            admin = self.client.set_ssh_enabled(enabled, admin_token=tok)
            snapshot = self._fetch_snapshot()
            snapshot["admin"] = admin or snapshot.get("admin", {})
            return snapshot

        snapshot = await self._run_admin_action(op, "SSH setting update failed")
        self.async_set_updated_data(snapshot)

    async def async_unlock_admin(self, password):
        async with self.lock:
            try:
                def op():
                    res = self.client.unlock_admin(password)
                    self._admin_token = res.get("admin_token")
                    return self._fetch_snapshot()

                snapshot = await self.hass.async_add_executor_job(op)
            except AdminRequiredError as error:
                raise HomeAssistantError("Admin password rejected") from error
            except CooldownError as error:
                raise HomeAssistantError("Too many failed admin password attempts; try again shortly") from error
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError(f"Failed to unlock Admin Mode: {error}") from error
            self.async_set_updated_data(snapshot)

    async def async_lock_admin(self):
        async with self.lock:
            try:
                def op():
                    if self._admin_token:
                        try:
                            self.client.lock_admin(admin_token=self._admin_token)
                        except AdminRequiredError:
                            pass
                    self._admin_token = None
                    return self._fetch_snapshot()

                snapshot = await self.hass.async_add_executor_job(op)
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError(f"Failed to lock Admin Mode: {error}") from error
            self.async_set_updated_data(snapshot)

    async def async_set_admin_password(self, new_password, current_password="", disable_ssh=None):
        async with self.lock:
            try:
                def op():
                    res = self.client.set_admin_password(
                        new_password, current_password=current_password, disable_ssh=disable_ssh
                    )
                    self._admin_token = res.get("admin_token")
                    return self._fetch_snapshot()

                snapshot = await self.hass.async_add_executor_job(op)
            except AdminRequiredError as error:
                raise HomeAssistantError("Current admin password was rejected") from error
            except CooldownError as error:
                raise HomeAssistantError("Too many failed admin password attempts; try again shortly") from error
            except (NativeClientError, OSError, ValueError) as error:
                raise HomeAssistantError(f"Failed to update admin password: {error}") from error
            self.async_set_updated_data(snapshot)

    async def async_reboot(self):
        await self._run_admin_action(
            lambda tok: self.client.reboot(admin_token=tok),
            "Speaker reboot failed",
        )

    async def async_software_reset(self):
        await self._run_admin_action(
            lambda tok: self.client.software_reset(admin_token=tok),
            "Speaker software reset failed",
        )

    async def async_reset_network(self):
        await self._run_admin_action(
            lambda tok: self.client.reset_network(admin_token=tok),
            "Speaker setup AP request failed",
        )

    async def async_factory_reset(self):
        await self._run_admin_action(
            lambda tok: self.client.factory_reset(admin_token=tok),
            "Speaker factory reset failed",
        )
