"""Speaker input availability and DSP switches."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory

from .entity import HardwareAudioEntity, SpeakerEntity, SpeakerSetting


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(SpeakerSwitch(entry.runtime_data, field, label) for field, label in (
        ("loudness", "Loudness"), ("night_mode", "Night mode"),
    ))
    async_add_entities(
        SpeakerSwitch(entry.runtime_data, field, label, entity_category=EntityCategory.CONFIG)
        for field, label in (
            ("airplay_available", "AirPlay input"),
            ("cast_available", "Google Cast"),
            ("bluetooth_available", "Bluetooth input"),
            ("aux_available", "Aux input"),
            ("bluetooth_pairable", "Bluetooth pairing"),
            ("airplay_auth_enabled", "AirPlay password required"),
            ("bluetooth_pin_enabled", "Bluetooth PIN required"),
        )
    )
    async_add_entities([
        SSHSwitch(entry.runtime_data, "ssh_enabled", "SSH access"),
    ])

    async_add_entities(
        HardwareAudioSwitch(entry.runtime_data, field, label, enabled_default=(field != "muted"))
        for field, label in (
            ("muted", "Mute"), ("channels_linked", "Link left and right"),
        )
    )


class SpeakerSwitch(SpeakerSetting, SwitchEntity):
    def __init__(self, coordinator, field, name, *, entity_category=None):
        super().__init__(coordinator, field, name)
        if entity_category is not None:
            self._attr_entity_category = entity_category

    @property
    def available(self):
        if not super().available:
            return False
        settings = (self.coordinator.data or {}).get("settings", {})
        aux = settings.get("aux_available", {}).get("reported") is True
        if self.field in ("airplay_available", "cast_available", "bluetooth_available", "bluetooth_pairable") and aux:
            return False
        if self.field == "bluetooth_pairable":
            return settings.get("bluetooth_available", {}).get("reported") is True
        return True

    @property
    def is_on(self):
        return self.value

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_set(self.field, True)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_set(self.field, False)


class HardwareAudioSwitch(HardwareAudioEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, field, name, *, enabled_default=True):
        super().__init__(coordinator, field, name)
        self._attr_entity_registry_enabled_default = enabled_default

    @property
    def available(self):
        return super().available and (self.field != "channels_linked" or self.audio.get("output_mode") == 1)

    @property
    def is_on(self):
        return self.value

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_update_hardware_audio(**{self.field: True})

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_update_hardware_audio(**{self.field: False})


class SSHSwitch(SpeakerEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def _admin(self):
        return (self.coordinator.data or {}).get("admin", {})

    @property
    def available(self):
        return super().available and "ssh_enabled" in self._admin

    @property
    def is_on(self):
        return self._admin.get("ssh_enabled")

    @property
    def extra_state_attributes(self):
        if "ssh_running" not in self._admin:
            return {}
        return {"ssh_running": bool(self._admin.get("ssh_running"))}

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_set_ssh_enabled(True)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_set_ssh_enabled(False)
