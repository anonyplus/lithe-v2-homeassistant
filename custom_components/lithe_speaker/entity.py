"""Identify each control by speaker identity and the field name in the API."""

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN


def enabled_inputs(settings):
    def enabled(field):
        setting = settings.get(field, {})
        return setting.get("fresh") is True and setting.get("reported") is True

    if enabled("aux_available"):
        return ["aux"]
    return [source for source, field in (("wifi", "airplay_available"), ("bluetooth", "bluetooth_available"))
            if enabled(field)]


class SpeakerEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, field, name):
        super().__init__(coordinator)
        self.field = field
        self._attr_translation_key = field
        self._attr_name = name
        self._attr_unique_id = f"{coordinator.device_id}_{field}"

    @property
    def device_info(self):
        fp = getattr(self.coordinator, "runtime_fingerprint", "") or ""
        data = getattr(self.coordinator, "data", None) or {}
        api_ver = data.get("api_version")
        sw_version = f"v2-{fp[:12]}" if fp else (f"api-v{api_ver}" if api_ver else "v2")
        entry_data = getattr(getattr(self.coordinator, "entry", None), "data", None) or {}
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            name=self.coordinator.name,
            manufacturer="Lithe Audio",
            model="Wi-Fi Ceiling Speaker V2",
            hw_version="V2 (LS9)",
            sw_version=sw_version,
            configuration_url=entry_data.get("url"),
        )

class HardwareAudioEntity(SpeakerEntity):
    @property
    def audio(self):
        return (self.coordinator.data or {}).get("hardware_audio", {})

    @property
    def available(self):
        return super().available and self.field in self.audio

    @property
    def value(self):
        return self.audio.get(self.field)


class SpeakerSetting(SpeakerEntity):
    @property
    def setting(self):
        return (self.coordinator.data or {}).get("settings", {}).get(self.field, {})

    @property
    def available(self):
        return (super().available and bool(self.setting.get("fresh"))
                and (self.setting.get("provenance", "").startswith("daemon_")
                     or bool(self.coordinator.data.get("hardware_connected")))
                and "simulat" not in self.setting.get("provenance", ""))

    @property
    def value(self):
        return self.setting.get("reported") if self.available else None

    @property
    def extra_state_attributes(self):
        return {key: self.setting.get(key) for key in ("desired", "fresh", "provenance")}
