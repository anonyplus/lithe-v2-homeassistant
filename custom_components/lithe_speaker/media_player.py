"""One speaker entity for native controls and an explicitly linked HA sender."""

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass, MediaPlayerEntity, MediaPlayerEntityFeature, MediaPlayerState,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event

from . import DOMAIN
from .entity import HardwareAudioEntity, enabled_inputs
from .lithe_native_ha.ha_adapter import EQ_PRESETS

INPUT_NAMES = {"wifi": "AirPlay", "cast": "Google Cast", "bluetooth": "Bluetooth", "aux": "AUX"}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([LitheSpeaker(entry.runtime_data)])


class LitheSpeaker(HardwareAudioEntity, MediaPlayerEntity):
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_name = None

    def __init__(self, coordinator):
        super().__init__(coordinator, "source", "Speaker")
        self._attr_translation_key = "speaker"
        self._attr_name = None
        self._attr_unique_id = f"{coordinator.device_id}_media_player"
        self.playback_entity = coordinator.entry.options.get("playback_entity_id", "")
        self._last_group_route = None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._speakers()[self.entity_id] = self
        if self.playback_entity:
            self.async_on_remove(async_track_state_change_event(
                self.hass, [self.playback_entity], self._playback_changed
            ))
        self._notify_group_peers()

    async def async_will_remove_from_hass(self):
        self._speakers().pop(self.entity_id, None)
        self._notify_group_peers()
        await super().async_will_remove_from_hass()

    def _speakers(self):
        return self.hass.data.setdefault(DOMAIN, {}).setdefault("media_entities", {})

    @callback
    def _playback_changed(self, event):
        self.async_write_ha_state()
        self._group_route_updated()

    @callback
    def _handle_coordinator_update(self):
        super()._handle_coordinator_update()
        self._group_route_updated()

    @callback
    def _group_route_updated(self):
        route = (self._group_route_ready(), self.coordinator.runtime_fingerprint)
        if route != self._last_group_route:
            self._last_group_route = route
            self._notify_group_peers()

    @callback
    def _notify_group_peers(self):
        for speaker in tuple(self._speakers().values()):
            if speaker is not self:
                speaker.async_write_ha_state()

    @property
    def playback(self):
        return self.hass.states.get(self.playback_entity) if self.playback_entity else None

    @property
    def master_available(self):
        return self.audio.get("output_mode") not in (1, 4) or self.audio.get("channels_linked", True)

    @property
    def supported_features(self):
        features = MediaPlayerEntityFeature.VOLUME_MUTE | MediaPlayerEntityFeature.SELECT_SOURCE
        if self.master_available:
            features |= MediaPlayerEntityFeature.VOLUME_SET | MediaPlayerEntityFeature.VOLUME_STEP
        settings = (self.coordinator.data or {}).get("settings", {})
        if settings.get("preset_index", {}).get("fresh") is True:
            features |= MediaPlayerEntityFeature.SELECT_SOUND_MODE
        playback = self.playback
        if playback is not None and playback.state != "unavailable":
            actual = MediaPlayerEntityFeature(playback.attributes.get("supported_features", 0))
            allowed = [MediaPlayerEntityFeature.PAUSE, MediaPlayerEntityFeature.STOP]
            if "AirPlay" in self.source_list:
                allowed.extend((
                    MediaPlayerEntityFeature.PLAY_MEDIA, MediaPlayerEntityFeature.PLAY,
                    MediaPlayerEntityFeature.SEEK,
                    MediaPlayerEntityFeature.NEXT_TRACK, MediaPlayerEntityFeature.PREVIOUS_TRACK,
                    MediaPlayerEntityFeature.SHUFFLE_SET, MediaPlayerEntityFeature.REPEAT_SET,
                ))
            for feature in allowed:
                features |= actual & feature
            if len(self._matching_group_routes()) >= 2:
                features |= MediaPlayerEntityFeature.GROUPING
        return features

    def _group_route_ready(self):
        playback = self.playback
        return (self.available and "AirPlay" in self.source_list
                and playback is not None and playback.state not in ("unknown", "unavailable")
                and bool(playback.attributes.get("supported_features", 0) & MediaPlayerEntityFeature.GROUPING))

    def _matching_group_routes(self):
        runtime = self.coordinator.runtime_fingerprint
        if not runtime or not self._group_route_ready():
            return {}
        routes = {}
        for speaker in self._speakers().values():
            if speaker.coordinator.runtime_fingerprint == runtime and speaker._group_route_ready():
                route = speaker.playback_entity
                if route in routes:
                    return {}
                routes[route] = speaker.entity_id
        return routes

    @property
    def state(self):
        source = (self.coordinator.data or {}).get("source", {})
        policy = source.get("policy") or {}
        if source.get("fresh") and policy.get("active"):
            return MediaPlayerState.PLAYING
        playback = self._current_airplay
        if playback is not None and playback.state in {state.value for state in MediaPlayerState}:
            return playback.state
        if source.get("fresh"):
            return MediaPlayerState.IDLE
        return MediaPlayerState.ON

    @property
    def volume_level(self):
        if not self.master_available or "volume" not in self.audio:
            return None
        return self.audio["volume"] / 100

    @property
    def is_volume_muted(self):
        return self.audio.get("muted")

    @property
    def source(self):
        src = (self.coordinator.data or {}).get("source", {})
        if src.get("fresh") and src.get("reported") == "cast":
            return INPUT_NAMES["cast"]
        return INPUT_NAMES.get(self.audio.get("source"))

    @property
    def sound_mode_list(self):
        return list(EQ_PRESETS.values())

    @property
    def sound_mode(self):
        preset = (self.coordinator.data or {}).get("settings", {}).get("preset_index", {})
        if not preset.get("fresh"):
            return None
        return EQ_PRESETS.get(preset.get("reported"))

    @property
    def source_list(self):
        settings = (self.coordinator.data or {}).get("settings", {})
        return [INPUT_NAMES[source] for source in enabled_inputs(settings)]

    @property
    def _current_airplay(self):
        source = (self.coordinator.data or {}).get("source", {})
        if source.get("fresh") and source.get("reported") not in (None, "unknown", "airplay"):
            return None
        if self.audio.get("source") not in (None, "wifi") or "AirPlay" not in self.source_list:
            return None
        return self.playback

    @property
    def media_title(self):
        return self._media_attribute("media_title")

    @property
    def media_artist(self):
        return self._media_attribute("media_artist")

    @property
    def media_album_name(self):
        return self._media_attribute("media_album_name")

    @property
    def media_content_type(self):
        return self._media_attribute("media_content_type")

    @property
    def media_content_id(self):
        return self._media_attribute("media_content_id")

    @property
    def entity_picture(self):
        return self._media_attribute("entity_picture")

    @property
    def shuffle(self):
        return self._media_attribute("shuffle")

    @property
    def repeat(self):
        return self._media_attribute("repeat")

    @property
    def media_duration(self):
        return self._media_attribute("media_duration")

    @property
    def media_position(self):
        return self._media_attribute("media_position")

    @property
    def media_position_updated_at(self):
        return self._media_attribute("media_position_updated_at")

    def _media_attribute(self, field):
        playback = self._current_airplay
        return playback.attributes.get(field) if playback else None

    @property
    def extra_state_attributes(self):
        audio = self.audio or {}
        attrs = {}
        for key in (
            "airplay_active",
            "airplay_client_name",
            "airplay_title",
            "airplay_artist",
            "priority_level",
            "priority_owner",
            "priority_label",
            "priority_expires_at",
        ):
            if key in audio:
                attrs[key] = audio.get(key)
        return attrs

    @property
    def group_members(self):
        if not self.playback:
            return []
        members = self.playback.attributes.get("group_members") or []
        routes = self._matching_group_routes()
        if len(members) < 2 or any(member not in routes for member in members):
            return []
        return [routes[member] for member in members]

    async def async_set_volume_level(self, volume):
        if not self.master_available:
            raise HomeAssistantError("Link left and right before changing Master volume")
        await self.coordinator.async_update_hardware_audio(volume=round(volume * 100))

    async def async_volume_up(self):
        await self.async_set_volume_level(min(1, (self.volume_level or 0) + 0.02))

    async def async_volume_down(self):
        await self.async_set_volume_level(max(0, (self.volume_level or 0) - 0.02))

    async def async_mute_volume(self, mute):
        await self.coordinator.async_update_hardware_audio(muted=mute)

    async def async_select_sound_mode(self, sound_mode):
        idx = next((key for key, label in EQ_PRESETS.items() if label == sound_mode), None)
        if idx is None:
            raise HomeAssistantError(f"Unsupported sound mode {sound_mode!r}")
        await self.coordinator.async_set("preset_index", idx)

    async def async_select_source(self, source):
        if source not in self.source_list:
            if self.source_list == ["AUX"]:
                raise HomeAssistantError("Disable AUX before selecting AirPlay or Bluetooth")
            raise HomeAssistantError("Enable the requested input before selecting it")
        await self.coordinator.async_update_hardware_audio(source={"AirPlay": "wifi", "Bluetooth": "bluetooth", "AUX": "aux"}[source])

    async def _delegate(self, service, **data):
        if not self.playback_entity:
            raise HomeAssistantError("Choose this room's Music Assistant player in the integration options")
        await self.hass.services.async_call("media_player", service,
            {"entity_id": self.playback_entity, **data}, blocking=True)

    def _check_airplay(self):
        if "AirPlay" not in self.source_list:
            raise HomeAssistantError("AirPlay is disabled; disable AUX and enable AirPlay first")

    async def async_play_media(self, media_type, media_id, **kwargs):
        self._check_airplay()
        await self._delegate("play_media", media_content_type=media_type, media_content_id=media_id, **kwargs)

    async def async_media_play(self):
        self._check_airplay()
        await self._delegate("media_play")

    async def async_media_pause(self):
        await self._delegate("media_pause")

    async def async_media_stop(self):
        await self._delegate("media_stop")

    async def async_media_seek(self, position):
        self._check_airplay()
        await self._delegate("media_seek", seek_position=position)

    async def async_media_next_track(self):
        self._check_airplay()
        await self._delegate("media_next_track")

    async def async_media_previous_track(self):
        self._check_airplay()
        await self._delegate("media_previous_track")

    async def async_set_shuffle(self, shuffle):
        self._check_airplay()
        await self._delegate("shuffle_set", shuffle=shuffle)

    async def async_set_repeat(self, repeat):
        self._check_airplay()
        await self._delegate("repeat_set", repeat=repeat)

    async def async_join_players(self, group_members):
        participants = [self]
        for entity_id in group_members:
            member = self._speakers().get(entity_id)
            if member is None or not member.playback_entity:
                raise HomeAssistantError("Only replacement-software speakers can join this group")
            if member not in participants:
                participants.append(member)
        if len(participants) < 2:
            return
        if any(not speaker._group_route_ready() for speaker in participants):
            raise HomeAssistantError("Every room needs AirPlay enabled and an available Music Assistant group route")
        routes = [speaker.playback_entity for speaker in participants]
        if len(set(routes)) != len(routes):
            raise HomeAssistantError("Each room must have its own linked Music Assistant player")
        fingerprints = [await speaker.coordinator.async_verify_runtime() for speaker in participants]
        if not fingerprints or not fingerprints[0] or len(set(fingerprints)) != 1:
            raise HomeAssistantError("Multiroom needs speakers with the same verified audio software")
        await self._delegate("join", group_members=[s.playback_entity for s in participants[1:]])

    async def async_unjoin_player(self):
        await self._delegate("unjoin")
