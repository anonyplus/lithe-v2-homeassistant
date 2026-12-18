"""The speaker's EQ presets and output mode."""

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory

from .entity import SpeakerSetting
from .output import confirmed_output
from .lithe_native_ha.ha_adapter import EQ_PRESETS, OUTPUT_MODES


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    async_add_entities([
        SpeakerSelect(coordinator, "preset_index", "EQ preset", EQ_PRESETS),
        SpeakerSelect(coordinator, "output", "Output", OUTPUT_MODES),
        SpeakerSelect(coordinator, "announcement_output", "Announcement output",
                      {0: "Mono", 1: "Stereo linked", 2: "Left", 3: "Right"}),
    ])


class SpeakerSelect(SpeakerSetting, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, field, name, options):
        super().__init__(coordinator, field, name)
        self.options_by_value = options
        self._attr_options = list(options.values())

    @property
    def current_option(self):
        if self.field == "output":
            if not self.available:
                return None
            return self.options_by_value.get(confirmed_output(self.coordinator.data))
        return self.options_by_value.get(self.value)

    async def async_select_option(self, option):
        value = next(value for value, name in self.options_by_value.items() if name == option)
        await self.coordinator.async_set(self.field, value)
