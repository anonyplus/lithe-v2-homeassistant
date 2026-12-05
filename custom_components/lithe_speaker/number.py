"""EQ and balance from confirmed speaker state."""

from homeassistant.components.number import NumberEntity
from homeassistant.const import EntityCategory

from .entity import HardwareAudioEntity, SpeakerSetting


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(Tone(entry.runtime_data, field, label) for field, label in (
        ("bass", "Bass"), ("mid", "Mid"), ("treble", "Treble"), ("balance", "Balance"),
    ))

    coordinator = entry.runtime_data
    async_add_entities(
        HardwareVolume(coordinator, field, label, enabled_default=(field != "volume"))
        for field, label in (
            ("volume", "Master volume"), ("left_volume", "Left volume"), ("right_volume", "Right volume"),
        )
    )
    async_add_entities(
        SourceVolume(coordinator, field, label, enabled_default=(field == "volume_automation"))
        for field, label in (
            ("volume_aes67_mic", "AES67 microphone volume"),
            ("volume_automation", "Automation and TTS volume"),
        )
    )
    async_add_entities(LoudnessAdjustment(coordinator, field, label) for field, label in (
        ("loudness_bass", "Loudness bass adjustment"),
        ("loudness_mid", "Loudness mid adjustment"),
        ("loudness_treble", "Loudness treble adjustment"),
    ))


class Tone(SpeakerSetting, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = -6
    _attr_native_max_value = 6
    _attr_native_step = 1

    def __init__(self, coordinator, field, name, *, enabled_default=None):
        super().__init__(coordinator, field, name)
        if enabled_default is not None:
            self._attr_entity_registry_enabled_default = enabled_default

    @property
    def available(self):
        if not super().available:
            return False
        if self.field not in ("bass", "mid", "treble"):
            return True
        settings = (self.coordinator.data or {}).get("settings", {})
        return settings.get("preset_index", {}).get("reported") == 0

    @property
    def native_value(self):
        return self.value

    async def async_set_native_value(self, value):
        await self.coordinator.async_set(self.field, int(value))


class LoudnessAdjustment(Tone):
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = "dB"

    @property
    def available(self):
        return SpeakerSetting.available.fget(self)


class SourceVolume(Tone):
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_unit_of_measurement = "%"


class HardwareVolume(HardwareAudioEntity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"

    def __init__(self, coordinator, field, name, *, enabled_default=None):
        super().__init__(coordinator, field, name)
        if enabled_default is not None:
            self._attr_entity_registry_enabled_default = enabled_default

    @property
    def available(self):
        if not super().available:
            return False
        output = self.audio.get("output_mode")
        if self.field == "volume":
            return output not in (1, 4) or self.audio.get("channels_linked", True)
        return output in ((1, 2, 4) if self.field == "left_volume" else (1, 3, 4))

    @property
    def native_value(self):
        return self.value

    async def async_set_native_value(self, value):
        await self.coordinator.async_update_hardware_audio(**{self.field: int(value)})
