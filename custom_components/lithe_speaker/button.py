"""System action and admin lock buttons for Lithe speakers."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory

from .entity import SpeakerEntity


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    async_add_entities([
        SpeakerActionButton(
            coordinator,
            "reboot",
            "Reboot",
            "async_reboot",
            device_class=ButtonDeviceClass.RESTART,
        ),
        SpeakerActionButton(
            coordinator,
            "software_reset",
            "Software reset",
            "async_software_reset",
        ),
        SpeakerActionButton(
            coordinator,
            "network_reset",
            "Enter setup AP",
            "async_reset_network",
            enabled_default=False,
        ),
        SpeakerActionButton(
            coordinator,
            "factory_reset",
            "Factory reset",
            "async_factory_reset",
            enabled_default=False,
        ),
        AdminLockButton(coordinator, "admin_lock", "Lock admin mode"),
    ])


class SpeakerActionButton(SpeakerEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, field, name, action_name, *, device_class=None, enabled_default=True):
        super().__init__(coordinator, field, name)
        self.action_name = action_name
        self._attr_device_class = device_class
        self._attr_entity_registry_enabled_default = enabled_default

    async def async_press(self):
        await getattr(self.coordinator, self.action_name)()


class AdminLockButton(SpeakerEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def _admin(self):
        return (self.coordinator.data or {}).get("admin", {})

    @property
    def available(self):
        admin = self._admin
        return super().available and bool(admin.get("password_set")) and bool(admin.get("admin_unlocked"))

    async def async_press(self):
        await self.coordinator.async_lock_admin()
