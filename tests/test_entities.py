"""Run with Home Assistant installed; no live speaker or HA service is used."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from homeassistant.components.media_player import MediaPlayerEntityFeature as F
from homeassistant.const import EntityCategory
from homeassistant.core import State
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from custom_components.lithe_speaker import ADMIN_FIELDS, SpeakerCoordinator
from custom_components.lithe_speaker import select as select_module
from custom_components.lithe_speaker.button import AdminLockButton, SpeakerActionButton, async_setup_entry as async_setup_buttons
from custom_components.lithe_speaker.config_flow import SpeakerConfigFlow, SpeakerOptionsFlow
from custom_components.lithe_speaker.lithe_native_ha.client import AdminRequiredError, UnauthorizedError
from custom_components.lithe_speaker.media_player import LitheSpeaker
from custom_components.lithe_speaker.number import (
    HardwareVolume,
    LoudnessAdjustment,
    SourceVolume,
    Tone,
    async_setup_entry as async_setup_numbers,
)
from custom_components.lithe_speaker.select import SpeakerSelect, async_setup_entry as async_setup_selects
from custom_components.lithe_speaker.sensor import (
    AdminModeStatus,
    BluetoothStatus,
    CurrentSource,
    EffectiveEQ,
    WifiNetworkSensor,
    WifiSignalStrengthSensor,
)
from custom_components.lithe_speaker.switch import (
    HardwareAudioSwitch,
    SSHSwitch,
    SpeakerSwitch,
    async_setup_entry as async_setup_switches,
)
from custom_components.lithe_speaker.text import SpeakerNameText, WriteOnlySecretText, async_setup_entry as async_setup_texts


def coordinator(device_id, runtime="a" * 64):
    setting = lambda value: {"reported": value, "fresh": True, "provenance": "daemon_test"}
    return SimpleNamespace(
        device_id=device_id, name=device_id, last_update_success=True,
        entry=SimpleNamespace(
            data={"url": "https://192.0.2.55:8443"},
            options={"playback_entity_id": f"media_player.ma_{device_id}"},
        ),
        runtime_fingerprint=runtime, async_verify_runtime=AsyncMock(return_value=runtime),
        async_update_hardware_audio=AsyncMock(), async_set=AsyncMock(),
        async_reboot=AsyncMock(), async_software_reset=AsyncMock(),
        async_reset_network=AsyncMock(), async_factory_reset=AsyncMock(),
        async_lock_admin=AsyncMock(),
        async_set_ssh_enabled=AsyncMock(), async_set_airplay_password=AsyncMock(),
        async_set_bluetooth_pin=AsyncMock(), async_set_management_pin=AsyncMock(),
        data={"hardware_connected": True,
              "api_version": 1,
              "hardware_audio": {"volume": 25, "left_volume": 25, "right_volume": 25,
                                 "channels_linked": True, "output_mode": 1, "muted": False, "source": "wifi"},
              "settings": {"aux_available": setting(False), "airplay_available": setting(True),
                           "cast_available": setting(True),
                           "bluetooth_available": setting(True), "preset_index": setting(0),
                           "loudness": setting(False), "night_mode": setting(False),
                           "loudness_bass": setting(3), "bass": setting(0),
                           "airplay_auth_enabled": setting(True), "bluetooth_pin_enabled": setting(False),
                           "airplay_password_set": setting(True), "bluetooth_pin_set": setting(False)},
              "admin": {"password_set": True, "ssh_enabled": True, "ssh_running": True, "admin_unlocked": True},
              "network": {"mode": "station", "ssid": "HomeWiFi", "wlan_ip": "192.0.2.55",
                          "ap_ip": "", "mac": "cc:90:93:2c:69:64", "device_name": "Living Room",
                          "wpa_configured": True},
              "source": {"fresh": False, "reported": "unknown"}},
    )


class SpeakerEntitiesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = SimpleNamespace(data={}, services=SimpleNamespace(async_call=AsyncMock()),
                                    states=SimpleNamespace(get=lambda entity_id: State(entity_id, "idle", {
                                        "supported_features": int(F.PLAY_MEDIA | F.GROUPING | F.PLAY | F.PAUSE | F.STOP)})))
        self.one = self.add_speaker("one")
        self.two = self.add_speaker("two")

    def add_speaker(self, device_id, runtime="a" * 64):
        speaker = LitheSpeaker(coordinator(device_id, runtime))
        speaker.hass = self.hass
        speaker.entity_id = f"media_player.{device_id}"
        speaker._speakers()[speaker.entity_id] = speaker
        return speaker

    async def test_independent_master_disabled_and_mute_uses_reported_state(self):
        self.assertEqual(self.one.volume_level, .25)
        self.one.coordinator.data["hardware_audio"].update(channels_linked=False, left_volume=0, right_volume=50, muted=True)
        self.assertIsNone(self.one.volume_level)
        self.assertTrue(self.one.is_volume_muted)
        self.assertFalse(self.one.supported_features & F.VOLUME_SET)
        with self.assertRaises(HomeAssistantError):
            await self.one.async_set_volume_level(.5)
        self.one.coordinator.async_update_hardware_audio.assert_not_called()

    async def test_aux_disables_wireless_selection_and_playback(self):
        self.one.coordinator.data["settings"]["aux_available"]["reported"] = True
        self.assertEqual(self.one.source_list, ["AUX"])
        self.assertFalse(self.one.supported_features & F.PLAY_MEDIA)
        self.assertFalse(self.one.supported_features & F.GROUPING)
        with self.assertRaises(HomeAssistantError):
            await self.one.async_select_source("AirPlay")
        with self.assertRaises(HomeAssistantError):
            await self.one.async_play_media("music", "https://example.invalid/test.wav")
        with self.assertRaises(HomeAssistantError):
            await self.one.async_media_play()
        with self.assertRaises(HomeAssistantError):
            await self.one.async_media_seek(10)
        self.hass.services.async_call.assert_not_called()

    async def test_group_uses_only_matching_native_rooms_and_distinct_senders(self):
        with self.assertRaises(HomeAssistantError):
            await self.one.async_join_players(["media_player.stock_room"])
        self.two.coordinator.async_verify_runtime.return_value = "b" * 64
        with self.assertRaises(HomeAssistantError):
            await self.one.async_join_players([self.two.entity_id])
        self.hass.services.async_call.assert_not_called()
        self.two.coordinator.async_verify_runtime.return_value = "a" * 64
        await self.one.async_join_players([self.two.entity_id])
        self.hass.services.async_call.assert_awaited_once_with("media_player", "join",
            {"entity_id": "media_player.ma_one", "group_members": ["media_player.ma_two"]}, blocking=True)

    async def test_unqualified_software_does_not_advertise_grouping(self):
        self.two.coordinator.runtime_fingerprint = ""
        self.assertFalse(self.one.supported_features & F.GROUPING)

    async def test_offline_and_duplicate_routes_cannot_enable_grouping(self):
        self.two.coordinator.last_update_success = False
        self.assertFalse(self.one.supported_features & F.GROUPING)
        with self.assertRaises(HomeAssistantError):
            await self.one.async_join_players([self.two.entity_id])
        self.two.coordinator.last_update_success = True
        self.two.playback_entity = self.one.playback_entity
        self.assertFalse(self.one.supported_features & F.GROUPING)
        self.hass.services.async_call.assert_not_called()

    async def test_group_members_follow_leader_order_and_exclude_external_groups(self):
        members = [self.two.playback_entity, self.one.playback_entity]
        self.hass.states.get = lambda entity_id: State(entity_id, "idle", {
            "supported_features": int(F.GROUPING), "group_members": members,
        })
        self.assertEqual(self.one.group_members, [self.two.entity_id, self.one.entity_id])
        members.append("media_player.stock_room")
        self.assertEqual(self.one.group_members, [])

    async def test_failed_capabilities_read_is_retried_after_same_boot(self):
        fetch = Mock(side_effect=[OSError("transient"), {"runtime_fingerprint": "a" * 64}])
        room = SimpleNamespace(
            client=SimpleNamespace(get_capabilities=fetch, get_state=lambda: {"boot_id": "boot-1"},
                                   get_hardware_audio=lambda: {}),
            _capabilities_boot=None, runtime_fingerprint="",
        )
        SpeakerCoordinator._fetch_snapshot(room)
        self.assertIsNone(room._capabilities_boot)
        SpeakerCoordinator._fetch_snapshot(room)
        self.assertEqual(room._capabilities_boot, "boot-1")
        self.assertEqual(room.runtime_fingerprint, "a" * 64)

    async def test_expired_pairing_requests_reauth(self):
        room = SimpleNamespace(
            lock=asyncio.Lock(), _fetch_snapshot=Mock(),
            hass=SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=UnauthorizedError("expired"))),
        )
        with self.assertRaises(ConfigEntryAuthFailed):
            await SpeakerCoordinator._async_update_data(room)

    async def test_reauth_keeps_existing_room_and_playback_mapping(self):
        flow = SpeakerConfigFlow()
        entry = SimpleNamespace(data={"url": "https://192.0.2.1:8443", "device_id": "one", "fingerprint": "a" * 64},
                                options={"playback_entity_id": "media_player.one"})
        flow._get_reauth_entry = Mock(return_value=entry)
        flow.hass = SimpleNamespace(async_add_executor_job=AsyncMock(return_value=SimpleNamespace(token="renewed")))
        flow.async_update_reload_and_abort = Mock()
        with patch("custom_components.lithe_speaker.config_flow.NativeClient"):
            await flow.async_step_reauth_confirm({"pin": "48296571"})
        flow.async_update_reload_and_abort.assert_called_once_with(entry, data_updates={"token": "renewed"})

    async def test_playback_link_can_be_cleared(self):
        flow = SpeakerOptionsFlow()
        flow.async_show_form = Mock()
        flow.async_create_entry = Mock()
        entry = SimpleNamespace(options={"playback_entity_id": "media_player.ma_one"})
        with patch.object(SpeakerOptionsFlow, "config_entry", new_callable=PropertyMock, return_value=entry):
            await flow.async_step_init()
        schema = flow.async_show_form.call_args.kwargs["data_schema"]
        self.assertEqual(schema({}), {})
        await flow.async_step_init({})
        flow.async_create_entry.assert_called_once_with(title="", data={"playback_entity_id": ""})

    async def test_active_bluetooth_and_aux_do_not_show_stale_music_assistant_media(self):
        self.hass.states.get = lambda entity_id: State(entity_id, "idle", {"media_title": "Old title"})
        self.one.coordinator.data["hardware_audio"]["source"] = "aux"
        self.one.coordinator.data["source"] = {"fresh": True, "reported": "aux",
                                              "policy": {"active": {"session": {"source": "aux"}}}}
        self.assertEqual(self.one.state, "playing")
        self.assertIsNone(self.one.media_title)

    async def test_hardware_input_removed_and_stereo_link_tracks_output_mode(self):
        self.assertFalse(hasattr(select_module, "HardwareInput"))
        added_selects = []
        entry = SimpleNamespace(runtime_data=self.one.coordinator)
        await async_setup_selects(self.hass, entry, added_selects.extend)
        self.assertEqual([e.field for e in added_selects], ["preset_index", "output", "announcement_output"])
        link = HardwareAudioSwitch(self.one.coordinator, "channels_linked", "Link left and right")
        self.assertTrue(link.available)
        self.one.coordinator.data["hardware_audio"]["output_mode"] = 2
        self.assertFalse(link.available)

    async def test_source_sensor_does_not_call_selected_input_actual_playback(self):
        source = CurrentSource(self.one.coordinator, "source", "Current source")
        self.assertIsNone(source.native_value)
        self.one.coordinator.data["source"] = {"fresh": True, "reported": "airplay"}
        self.assertEqual(source.native_value, "airplay")

    async def test_conflicting_output_is_unknown_and_announcement_is_independent(self):
        room = self.one.coordinator
        options = {0: "Mono", 1: "Stereo"}
        playback = SpeakerSelect(room, "output", "Output", options)
        announcement = SpeakerSelect(room, "announcement_output", "Announcement", options)
        room.data["settings"]["output"] = {"fresh": True, "reported": 0, "desired": 1}
        room.data["settings"]["announcement_output"] = {"fresh": True, "reported": 1}
        self.assertIsNone(playback.current_option)
        self.assertEqual(announcement.current_option, "Stereo")
        room.data["hardware_audio"]["output_mode"] = 0
        self.assertEqual(playback.current_option, "Mono")
        room.data["settings"]["output"]["fresh"] = False
        self.assertIsNone(playback.current_option)

    async def test_preset_locks_base_tone_but_not_loudness_profile(self):
        self.one.coordinator.data["settings"]["preset_index"]["reported"] = 1
        tone = Tone(self.one.coordinator, "bass", "Bass")
        offset = LoudnessAdjustment(self.one.coordinator, "loudness_bass", "Loudness bass adjustment")
        self.assertFalse(tone.available)
        self.assertTrue(offset.available)

    async def test_entity_categories_and_device_info_follow_ha_speaker_conventions(self):
        room = self.one.coordinator
        loudness = SpeakerSwitch(room, "loudness", "Loudness")
        night = SpeakerSwitch(room, "night_mode", "Night mode")
        cast_sw = SpeakerSwitch(room, "cast_available", "Google Cast", entity_category=EntityCategory.CONFIG)
        muted = HardwareAudioSwitch(room, "muted", "Mute")
        tone = Tone(room, "bass", "Bass")
        hw_vol = HardwareVolume(room, "volume", "Master volume")
        src_vol = SourceVolume(room, "volume_aes67_mic", "AES67 microphone volume")
        mode = SpeakerSelect(room, "output", "Output", {0: "Mono", 1: "Stereo"})
        bt_status = BluetoothStatus(room, "bluetooth_service", "Bluetooth status")
        eff_eq = EffectiveEQ(room, "eq_bass_effective", "Effective bass")
        current = CurrentSource(room, "source", "Current source")

        self.assertIsNone(self.one.entity_category)
        self.assertIsNone(loudness.entity_category)
        self.assertIsNone(night.entity_category)
        for cfg in (cast_sw, muted, tone, hw_vol, src_vol, mode):
            self.assertEqual(cfg.entity_category, EntityCategory.CONFIG)
        for diag in (bt_status, eff_eq, current):
            self.assertEqual(diag.entity_category, EntityCategory.DIAGNOSTIC)

        info = self.one.device_info
        self.assertEqual(info["manufacturer"], "Lithe Audio")
        self.assertEqual(info["model"], "Wi-Fi Ceiling Speaker V2")
        self.assertEqual(info["hw_version"], "V2 (LS9)")
        self.assertTrue(info["sw_version"].startswith("v2-" + ("a" * 12)))
        self.assertEqual(info["configuration_url"], "https://192.0.2.55:8443")

    async def test_sound_mode_artwork_and_transport_delegation(self):
        self.hass.states.get = lambda entity_id: State(entity_id, "playing", {
            "supported_features": int(
                F.PLAY_MEDIA | F.PLAY | F.PAUSE | F.STOP | F.NEXT_TRACK | F.PREVIOUS_TRACK
                | F.SHUFFLE_SET | F.REPEAT_SET | F.GROUPING
            ),
            "media_album_name": "Test Album",
            "media_content_type": "music",
            "media_content_id": "track-1",
            "entity_picture": "/api/media_player_proxy/ma_one?token=abc",
            "shuffle": True,
            "repeat": "all",
        })
        self.assertTrue(self.one.supported_features & F.SELECT_SOUND_MODE)
        self.assertTrue(self.one.supported_features & F.NEXT_TRACK)
        self.assertTrue(self.one.supported_features & F.SHUFFLE_SET)
        self.assertEqual(self.one.sound_mode, "Normal")
        self.assertEqual(self.one.media_album_name, "Test Album")
        self.assertEqual(self.one.entity_picture, "/api/media_player_proxy/ma_one?token=abc")
        self.assertTrue(self.one.shuffle)
        self.assertEqual(self.one.repeat, "all")

        await self.one.async_select_sound_mode("Jazz")
        self.one.coordinator.async_set.assert_awaited_once_with("preset_index", 2)
        await self.one.async_media_next_track()
        await self.one.async_set_shuffle(False)
        await self.one.async_set_repeat("one")
        calls = [c.args[:2] for c in self.hass.services.async_call.await_args_list]
        self.assertEqual(calls, [
            ("media_player", "media_next_track"),
            ("media_player", "shuffle_set"),
            ("media_player", "repeat_set"),
        ])

    async def test_cast_source_status_and_aux_exclusivity(self):
        room = self.one.coordinator
        cast_sw = SpeakerSwitch(room, "cast_available", "Google Cast", entity_category=EntityCategory.CONFIG)
        self.assertTrue(cast_sw.available)
        self.hass.states.get = lambda entity_id: State(entity_id, "playing", {
            "media_title": "AirPlay Track",
            "entity_picture": "/api/media_player_proxy/ma_one",
        })
        room.data["source"] = {"fresh": True, "reported": "cast", "policy": {"active": {"session": {"source": "cast"}}}}
        self.assertEqual(self.one.source, "Google Cast")
        self.assertEqual(self.one.state, "playing")
        self.assertIsNone(self.one.media_title)
        self.assertIsNone(self.one.entity_picture)
        room.data["settings"]["aux_available"]["reported"] = True
        self.assertFalse(cast_sw.available)

    async def test_entity_declutter_defaults_and_aux_security_toggles(self):
        entry = SimpleNamespace(runtime_data=self.one.coordinator)
        numbers, switches, buttons = [], [], []
        await async_setup_numbers(self.hass, entry, numbers.extend)
        await async_setup_switches(self.hass, entry, switches.extend)
        await async_setup_buttons(self.hass, entry, buttons.extend)

        disabled_numbers = {e.field for e in numbers if not e.entity_registry_enabled_default}
        enabled_numbers = {e.field for e in numbers if e.entity_registry_enabled_default}
        self.assertEqual(
            disabled_numbers,
            {"volume", "loudness_bass", "loudness_mid", "loudness_treble", "volume_aes67_mic"},
        )
        self.assertEqual(
            enabled_numbers,
            {"bass", "mid", "treble", "balance", "left_volume", "right_volume", "volume_automation"},
        )

        disabled_switches = {e.field for e in switches if not e.entity_registry_enabled_default}
        self.assertEqual(disabled_switches, {"muted"})
        eff_eq = EffectiveEQ(self.one.coordinator, "eq_bass_effective", "Effective bass")
        self.assertFalse(eff_eq.entity_registry_enabled_default)

        disabled_buttons = {e.field for e in buttons if not e.entity_registry_enabled_default}
        self.assertEqual(disabled_buttons, {"network_reset", "factory_reset"})

        self.one.coordinator.data["settings"]["aux_available"]["reported"] = True
        by_field = {e.field: e for e in switches}
        self.assertTrue(by_field["airplay_auth_enabled"].available)
        self.assertTrue(by_field["bluetooth_pin_enabled"].available)

    async def test_buttons_texts_ssh_and_diagnostic_sensors(self):
        room = self.one.coordinator
        room.async_set_device_name = AsyncMock()
        entry = SimpleNamespace(runtime_data=room)
        buttons, texts = [], []
        await async_setup_buttons(self.hass, entry, buttons.extend)
        await async_setup_texts(self.hass, entry, texts.extend)
        by_btn = {b.field: b for b in buttons}
        await by_btn["reboot"].async_press()
        room.async_reboot.assert_awaited_once()
        await by_btn["software_reset"].async_press()
        room.async_software_reset.assert_awaited_once()
        await by_btn["network_reset"].async_press()
        room.async_reset_network.assert_awaited_once()
        await by_btn["factory_reset"].async_press()
        room.async_factory_reset.assert_awaited_once()
        self.assertTrue(by_btn["admin_lock"].available)
        await by_btn["admin_lock"].async_press()
        room.async_lock_admin.assert_awaited_once()

        room.data["admin"]["admin_unlocked"] = False
        self.assertFalse(by_btn["admin_lock"].available)

        by_txt = {t.field: t for t in texts}
        self.assertEqual(by_txt["device_name"].native_value, "Living Room")
        self.assertTrue(by_txt["device_name"].available)
        with self.assertRaises(HomeAssistantError):
            await by_txt["device_name"].async_set_value("   ")
        await by_txt["device_name"].async_set_value("  Kitchen Ceiling  ")
        room.async_set_device_name.assert_awaited_once_with("Kitchen Ceiling")

        self.assertEqual(by_txt["airplay_password"].native_value, "")
        self.assertEqual(by_txt["bluetooth_pin"].native_value, "")
        self.assertEqual(by_txt["airplay_password"].state, "")
        self.assertEqual(by_txt["bluetooth_pin"].state, "")
        self.assertTrue(by_txt["airplay_password"].extra_state_attributes["configured"])
        self.assertFalse(by_txt["bluetooth_pin"].extra_state_attributes["configured"])
        with self.assertRaises(HomeAssistantError):
            await by_txt["airplay_password"].async_set_value("12")
        with self.assertRaises(HomeAssistantError):
            await by_txt["bluetooth_pin"].async_set_value("12")
        await by_txt["airplay_password"].async_set_value("Kitchen2026")
        room.async_set_airplay_password.assert_awaited_once_with("Kitchen2026")
        await by_txt["bluetooth_pin"].async_set_value("4829")
        room.async_set_bluetooth_pin.assert_awaited_once_with("4829")
        self.assertTrue(by_txt["management_pin"].available)
        self.assertEqual(by_txt["management_pin"].state, "")
        with self.assertRaises(HomeAssistantError):
            await by_txt["management_pin"].async_set_value("1234")
        await by_txt["management_pin"].async_set_value("87654321")
        room.async_set_management_pin.assert_awaited_once_with("87654321")
        room.data["admin"]["password_set"] = False
        self.assertFalse(by_txt["management_pin"].available)
        room.data["admin"]["password_set"] = True

        ssh_sw = SSHSwitch(room, "ssh_enabled", "SSH access")
        self.assertTrue(ssh_sw.available)
        self.assertTrue(ssh_sw.is_on)
        await ssh_sw.async_turn_off()
        room.async_set_ssh_enabled.assert_awaited_once_with(False)

        admin_sensor = AdminModeStatus(room, "admin_mode", "Admin mode")
        self.assertEqual(admin_sensor.native_value, "Locked")
        room.data["admin"]["admin_unlocked"] = True
        self.assertEqual(admin_sensor.native_value, "Unlocked")
        room.data["admin"]["password_set"] = False
        self.assertEqual(admin_sensor.native_value, "Not configured")

        wifi_sensor = WifiNetworkSensor(room, "wifi_network", "Wi-Fi network")
        self.assertEqual(wifi_sensor.native_value, "HomeWiFi")
        self.assertEqual(wifi_sensor.extra_state_attributes["wifi_rssi_dbm"], -58)
        rssi_sensor = WifiSignalStrengthSensor(room, "wifi_rssi_dbm", "Wi-Fi signal strength")
        self.assertEqual(rssi_sensor.native_value, -58)
        self.assertEqual(rssi_sensor.extra_state_attributes["signal_pct"], 80)
        self.assertEqual(rssi_sensor.extra_state_attributes["quality"], "Good")
        room.data["network"]["mode"] = "onboarding_ap"
        self.assertEqual(wifi_sensor.native_value, "Setup AP")
        room.data["hardware_audio"].update({
            "wifi_rssi_dbm": -58,
            "wifi_signal_pct": 80,
            "wifi_noise_dbm": -90,
            "wifi_link_quality": 4,
        })
        room.data["network"].update({
            "wifi_rssi_dbm": -58,
            "wifi_signal_pct": 80,
            "wifi_noise_dbm": -90,
            "wifi_link_quality": 4,
        })

    async def test_coordinator_admin_auto_unlock_retry_and_locked_error(self):
        calls = []

        def submit(cmd_id, field, value, timeout_ms=1500, admin_token=None):
            calls.append(admin_token)
            if admin_token != "fresh-admin-tok":
                raise AdminRequiredError("admin mode required")
            return {"command": {"id": cmd_id, "status": "confirmed"}}

        snap = {
            "boot_id": "boot-1",
            "revision": 2,
            "hardware_connected": True,
            "settings": {"airplay_auth_enabled": {"reported": True, "fresh": True}},
            "hardware_audio": {},
            "admin": {"password_set": True, "ssh_enabled": True, "admin_unlocked": True},
            "network": {},
        }
        client = SimpleNamespace(
            get_state=lambda: snap,
            get_capabilities=lambda: {"runtime_fingerprint": "a" * 64},
            get_hardware_audio=lambda: {},
            get_admin_status=lambda admin_token=None: snap["admin"],
            get_network_status=lambda: {},
            submit_command=submit,
            wait_command=lambda cmd_id, poll_interval=0.125: {"status": "confirmed"},
            unlock_admin=Mock(return_value={"admin_token": "fresh-admin-tok"}),
        )

        async def run_in_exec(func):
            return func()

        coord = SimpleNamespace(
            client=client,
            _admin_password="AdminPass99",
            _admin_token="stale-tok",
            _capabilities_boot="boot-1",
            runtime_fingerprint="a" * 64,
            lock=asyncio.Lock(),
            hass=SimpleNamespace(async_add_executor_job=run_in_exec),
            async_set_updated_data=Mock(),
        )
        coord._fetch_snapshot = lambda: SpeakerCoordinator._fetch_snapshot(coord)
        coord._write_and_refresh = lambda f, v, admin_token=None: SpeakerCoordinator._write_and_refresh(
            coord, f, v, admin_token=admin_token
        )
        coord._run_admin_sync = lambda fn: SpeakerCoordinator._run_admin_sync(coord, fn)

        self.assertIn("airplay_auth_enabled", ADMIN_FIELDS)
        await SpeakerCoordinator.async_set(coord, "airplay_auth_enabled", True)
        self.assertEqual(calls, ["stale-tok", "fresh-admin-tok"])
        client.unlock_admin.assert_called_once_with("AdminPass99")
        self.assertEqual(coord._admin_token, "fresh-admin-tok")

        coord._admin_password = ""
        coord._admin_token = None
        with self.assertRaises(HomeAssistantError):
            await SpeakerCoordinator.async_set(coord, "airplay_auth_enabled", True)

    async def test_options_flow_validates_and_clears_admin_password(self):
        flow = SpeakerOptionsFlow()
        flow.hass = SimpleNamespace()
        flow.async_show_form = Mock()
        flow.async_create_entry = Mock()
        entry = SimpleNamespace(options={"playback_entity_id": "media_player.ma_one", "admin_password": "OldPassword1"})
        ma_entry = SimpleNamespace(platform="music_assistant")
        with patch("custom_components.lithe_speaker.config_flow.er.async_get",
                   return_value=SimpleNamespace(async_get=lambda eid: ma_entry if eid == "media_player.ma_one" else None)):
            with patch.object(SpeakerOptionsFlow, "config_entry", new_callable=PropertyMock, return_value=entry):
                await flow.async_step_init({"playback_entity_id": "media_player.ma_one", "admin_password": "123"})
                self.assertEqual(flow.async_show_form.call_args.kwargs["errors"], {"base": "invalid_admin_password"})

                await flow.async_step_init({"playback_entity_id": "media_player.ma_one", "admin_password": "NewPassword1"})
                flow.async_create_entry.assert_called_with(
                    title="",
                    data={"playback_entity_id": "media_player.ma_one", "admin_password": "NewPassword1"},
                )

                await flow.async_step_init({"playback_entity_id": "media_player.ma_one"})
                flow.async_create_entry.assert_called_with(
                    title="",
                    data={"playback_entity_id": "media_player.ma_one"},
                )

    async def test_zeroconf_identity_changed_starts_reauth_with_new_cert(self):
        flow = SpeakerConfigFlow()
        entry = SimpleNamespace(
            unique_id="lithe-43",
            data={"url": "https://192.0.2.43:8443", "device_id": "lithe-43", "fingerprint": "a" * 64},
            async_start_reauth=Mock(),
        )
        flow.hass = SimpleNamespace()
        flow.context = {}
        flow.async_set_unique_id = AsyncMock()
        flow._async_current_entries = Mock(return_value=[entry])
        flow.async_abort = Mock(return_value={"type": "abort", "reason": "identity_changed"})
        discovery = SimpleNamespace(
            ip_addresses=[],
            port=8443,
            properties={"id": "lithe-43", "fp": "b" * 64},
        )
        from ipaddress import IPv4Address
        discovery.ip_addresses = [IPv4Address("192.0.2.44")]
        with patch("custom_components.lithe_speaker.config_flow.NativeClient"):
            await flow.async_step_zeroconf(discovery)
        entry.async_start_reauth.assert_called_once_with(
            flow.hass,
            data={"url": "https://192.0.2.44:8443", "fingerprint": "b" * 64},
        )
        flow._get_reauth_entry = Mock(return_value=entry)
        flow.hass = SimpleNamespace(async_add_executor_job=AsyncMock(return_value=SimpleNamespace(token="new-tok")))
        flow.async_update_reload_and_abort = Mock()
        with patch("custom_components.lithe_speaker.config_flow.NativeClient"):
            await flow.async_step_reauth({"url": "https://192.0.2.44:8443", "fingerprint": "b" * 64})
            await flow.async_step_reauth_confirm({"pin": "12345678"})
        flow.async_update_reload_and_abort.assert_called_once_with(
            entry,
            data_updates={"token": "new-tok", "url": "https://192.0.2.44:8443", "fingerprint": "b" * 64},
        )

    async def test_priority_lock_services_run_concurrently_and_tolerate_partial_failure(self):
        from custom_components.lithe_speaker import _register_services

        registered = {}
        good = coordinator("good")
        good.async_set_playback_priority = AsyncMock()
        good.async_clear_playback_priority = AsyncMock()
        bad = coordinator("bad")
        bad.async_set_playback_priority = AsyncMock(side_effect=HomeAssistantError("timeout"))
        bad.async_clear_playback_priority = AsyncMock(side_effect=HomeAssistantError("timeout"))

        entries = {
            "e_bad": SimpleNamespace(entry_id="e_bad", domain="lithe_speaker", runtime_data=bad),
            "e_good": SimpleNamespace(entry_id="e_good", domain="lithe_speaker", runtime_data=good),
        }
        devices = {
            "dev_bad": SimpleNamespace(id="dev_bad", config_entries={"e_bad"}),
            "dev_good": SimpleNamespace(id="dev_good", config_entries={"e_good"}),
        }
        hass = SimpleNamespace(
            data={},
            config_entries=SimpleNamespace(async_get_entry=lambda eid: entries.get(eid)),
            services=SimpleNamespace(
                async_register=lambda domain, name, fn, schema=None: registered.__setitem__(name, fn),
            ),
        )
        with patch("custom_components.lithe_speaker.dr.async_get", return_value=SimpleNamespace(async_get=lambda did: devices.get(did))):
            _register_services(hass)
            await registered["set_priority_lock"](
                SimpleNamespace(data={"device_id": ["dev_bad", "dev_good"], "priority": "high", "owner": "HA", "label": "Adhan", "ttl_seconds": 420})
            )
            good.async_set_playback_priority.assert_awaited_once_with(
                priority="high", owner="HA", label="Adhan", ttl_seconds=420,
            )
            await registered["clear_priority_lock"](SimpleNamespace(data={"device_id": ["dev_bad", "dev_good"], "force": False}))
            good.async_clear_playback_priority.assert_awaited_once_with(force=False)

            with self.assertRaises(HomeAssistantError):
                await registered["set_priority_lock"](SimpleNamespace(data={"device_id": ["dev_bad"]}))
