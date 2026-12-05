"""Report connection state from speakerd rather than from the selected input."""

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, SIGNAL_STRENGTH_DECIBELS_MILLIWATT

from .entity import HardwareAudioEntity, SpeakerEntity, SpeakerSetting


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([
        BluetoothStatus(entry.runtime_data, "bluetooth_service", "Bluetooth status"),
        CurrentSource(entry.runtime_data, "source", "Current source"),
        AdminModeStatus(entry.runtime_data, "admin_mode", "Admin mode"),
        WifiNetworkSensor(entry.runtime_data, "wifi_network", "Wi-Fi network"),
        WifiSignalStrengthSensor(entry.runtime_data, "wifi_rssi_dbm", "Wi-Fi signal strength"),
    ])
    async_add_entities(EffectiveEQ(entry.runtime_data, field, name) for field, name in (
        ("eq_bass_effective", "Effective bass"),
        ("eq_mid_effective", "Effective mid"),
        ("eq_treble_effective", "Effective treble"),
    ))


class BluetoothStatus(HardwareAudioEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        if self.audio.get("bluetooth_connected"):
            return "Connected"
        return self.value

    @property
    def extra_state_attributes(self):
        if not self.audio.get("bluetooth_connected"):
            return {}
        return {"connected_device": self.audio.get("bluetooth_peer_name") or None}


class CurrentSource(HardwareAudioEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        source = (self.coordinator.data or {}).get("source", {})
        if source.get("fresh") and source.get("reported") != "unknown":
            return source.get("reported")
        return None

    @property
    def extra_state_attributes(self):
        return {"selected_input": self.audio.get("source")}


class EffectiveEQ(SpeakerSetting, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = "dB"

    @property
    def native_value(self):
        return self.value


class AdminModeStatus(SpeakerEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def _admin(self):
        return (self.coordinator.data or {}).get("admin", {})

    @property
    def available(self):
        return super().available and bool(self._admin)

    @property
    def native_value(self):
        admin = self._admin
        if not admin:
            return None
        if not admin.get("password_set"):
            return "Not configured"
        return "Unlocked" if admin.get("admin_unlocked") else "Locked"

    @property
    def extra_state_attributes(self):
        admin = self._admin
        return {
            key: admin.get(key)
            for key in ("password_set", "ssh_enabled", "ssh_running", "admin_unlocked")
            if key in admin
        }


class WifiNetworkSensor(SpeakerEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def _network(self):
        return (self.coordinator.data or {}).get("network", {})

    @property
    def available(self):
        return super().available and bool(self._network)

    @property
    def native_value(self):
        net = self._network
        if not net:
            return None
        if net.get("mode") in ("ap", "onboarding_ap"):
            return "Setup AP"
        return net.get("ssid") or net.get("mode") or None

    @property
    def extra_state_attributes(self):
        net = self._network
        return {
            key: net.get(key)
            for key in (
                "mode",
                "wlan_ip",
                "ap_ip",
                "mac",
                "device_name",
                "wpa_configured",
                "wifi_rssi_dbm",
                "wifi_signal_pct",
                "wifi_noise_dbm",
                "wifi_link_quality",
            )
            if key in net
        }


def _wifi_signal_quality_label(rssi_dbm: int) -> str:
    if rssi_dbm >= -55:
        return "Excellent"
    if rssi_dbm >= -67:
        return "Good"
    if rssi_dbm >= -75:
        return "Fair"
    return "Weak"


class WifiSignalStrengthSensor(HardwareAudioEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT

    @property
    def native_value(self):
        val = self.value
        return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None

    @property
    def extra_state_attributes(self):
        audio = self.audio
        attrs = {}
        if "wifi_signal_pct" in audio:
            attrs["signal_pct"] = audio["wifi_signal_pct"]
        if "wifi_noise_dbm" in audio:
            attrs["noise_dbm"] = audio["wifi_noise_dbm"]
        if "wifi_link_quality" in audio:
            attrs["link_quality"] = audio["wifi_link_quality"]
        if (rssi := self.native_value) is not None:
            attrs["quality"] = _wifi_signal_quality_label(rssi)
        return attrs
