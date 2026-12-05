"""Configuration and write-only security text inputs for Lithe speakers."""

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .entity import SpeakerEntity
from .lithe_native_ha.client import _validate_device_name


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    async_add_entities([
        SpeakerNameText(coordinator, "device_name", "Speaker name"),
        WriteOnlySecretText(
            coordinator,
            "airplay_password",
            "AirPlay password",
            min_len=4,
            max_len=64,
            status_field="airplay_password_set",
            setter_name="async_set_airplay_password",
        ),
        WriteOnlySecretText(
            coordinator,
            "bluetooth_pin",
            "Bluetooth PIN",
            min_len=4,
            max_len=16,
            status_field="bluetooth_pin_set",
            setter_name="async_set_bluetooth_pin",
        ),
        ManagementPinText(coordinator, "management_pin", "Management PIN"),
    ])


class SpeakerNameText(SpeakerEntity, TextEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = TextMode.TEXT
    _attr_native_min = 1
    _attr_native_max = 48

    @property
    def _network(self):
        return (self.coordinator.data or {}).get("network", {})

    @property
    def available(self):
        return super().available and bool(self._network)

    @property
    def native_value(self):
        name = (self._network.get("device_name") or "").strip()
        return name or None

    @property
    def extra_state_attributes(self):
        return {"applies_to": ["airplay", "bluetooth", "cast", "wifi"]}

    async def async_set_value(self, value):
        try:
            clean = _validate_device_name(value)
        except ValueError as error:
            raise HomeAssistantError(str(error)) from error
        await self.coordinator.async_set_device_name(clean)


class WriteOnlySecretText(SpeakerEntity, TextEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = TextMode.PASSWORD
    _attr_native_min = 0

    def __init__(self, coordinator, field, name, *, min_len, max_len, status_field, setter_name):
        super().__init__(coordinator, field, name)
        self._min_len = min_len
        self._attr_native_max = max_len
        self.status_field = status_field
        self.setter_name = setter_name

    @property
    def _settings(self):
        return (self.coordinator.data or {}).get("settings", {})

    @property
    def available(self):
        return super().available and self.status_field in self._settings

    @property
    def native_value(self):
        return ""

    @property
    def extra_state_attributes(self):
        return {"configured": bool(self._settings.get(self.status_field, {}).get("reported"))}

    async def async_set_value(self, value):
        if len(value) < self._min_len:
            raise HomeAssistantError(f"{self._attr_name} must be {self._min_len} to {self._attr_native_max} characters")
        await getattr(self.coordinator, self.setter_name)(value)


class ManagementPinText(SpeakerEntity, TextEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = TextMode.PASSWORD
    _attr_native_min = 0
    _attr_native_max = 8

    @property
    def _admin(self):
        return (self.coordinator.data or {}).get("admin", {})

    @property
    def available(self):
        return super().available and bool(self._admin.get("password_set"))

    @property
    def native_value(self):
        return ""

    @property
    def extra_state_attributes(self):
        return {"admin_required": True}

    async def async_set_value(self, value):
        if len(value) != 8 or not value.isdigit():
            raise HomeAssistantError("Management PIN must be 8 digits")
        await self.coordinator.async_set_management_pin(value)
