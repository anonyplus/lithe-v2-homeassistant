"""Home Assistant lithe_v2 entity-identity and coordinator adapter for speakerd v1."""

from __future__ import annotations

import math
import copy
from collections import deque
import threading
from typing import Any
import uuid

from .client import NativeClient, NativeClientError, normalize_mac
from .stream import StateUpdate, StreamProtocolError, WatchOptions, validate_snapshot

DOMAIN = "lithe_v2"

OUTPUT_MODES: dict[int, str] = {
    0: "Mono",
    1: "Stereo",
    2: "Left",
    3: "Right",
}

EQ_PRESETS: dict[int, str] = {
    0: "Normal",
    1: "Acoustic",
    2: "Jazz",
    3: "Pop",
    4: "Hip Hop",
}

MCU_FIELDS: tuple[str, ...] = (
    "treble",
    "mid",
    "bass",
    "preset_index",
    "loudness",
    "night_mode",
    "balance",
    "output",
    "bluetooth_available",
    "aux_available",
)

# All 17 per-speaker unique_id suffixes registered by custom_components/lithe_v2
# (9 speakers * 17 entities = 153 preserved entity registrations; no duplicate
# media_player entity is created because Music Assistant owns playback).
ENTITY_SUFFIXES: dict[str, tuple[str, str]] = {
    "bass": ("number", "mcu_bass"),
    "mid": ("number", "mcu_mid"),
    "treble": ("number", "mcu_treble"),
    "balance": ("number", "mcu_balance"),
    "preset_index": ("select", "mcu_preset_index"),
    "output": ("select", "mcu_output"),
    "bluetooth_available": ("switch", "mcu_bluetooth_available"),
    "loudness": ("switch", "mcu_loudness"),
    "night_mode": ("switch", "mcu_night_mode"),
    "aux_available": ("switch", "mcu_aux_available"),
    "source_id": ("sensor", "source_id"),
    "play_state_id": ("sensor", "play_state_id"),
    "firmware_base": ("sensor", "firmware_base"),
    "mcu_status": ("sensor", "mcu_status"),
    "refresh": ("button", "refresh"),
    "restart": ("button", "restart"),
    "speaker_name": ("text", "speaker_name"),
}


def build_entity_unique_ids(mac: str) -> dict[str, str]:
    """Return the exact 17 MAC-anchored Home Assistant unique_ids for a speaker."""
    norm = normalize_mac(mac)
    return {key: f"{norm}_{suffix}" for key, (_, suffix) in ENTITY_SUFFIXES.items()}


SOFTWARE_FIELDS: tuple[str, ...] = (
    "airplay_available",
    "airplay_auth_enabled",
    "airplay_password_set",
    "bluetooth_pairable",
    "cast_available",
    "spotify_available",
    "aux_exclusive",
)

SOFTWARE_VOLUME_FIELDS: tuple[str, ...] = (
    "volume_automation",
    "volume_aes67_mic",
    "volume_phone_ptt",
)

SOFTWARE_ENTITY_SUFFIXES: dict[str, tuple[str, str]] = {
    "airplay_auth_enabled": ("switch", "airplay_auth_enabled"),
    "airplay_password": ("text", "airplay_password"),
    "bluetooth_pairable": ("switch", "bluetooth_pairable"),
    "cast_available": ("switch", "cast_available"),
    **{field: ("number", field) for field in SOFTWARE_VOLUME_FIELDS},
}


def build_software_entity_unique_ids(mac: str) -> dict[str, str]:
    """Return MAC-anchored Home Assistant unique_ids for daemon-managed software entities."""
    norm = normalize_mac(mac)
    return {key: f"{norm}_{suffix}" for key, (_, suffix) in SOFTWARE_ENTITY_SUFFIXES.items()}


def validate_mcu_setting(field: str, value: int | bool, current_preset_index: int | None = 0) -> int | bool:
    """Validate an HA setting mutation using the exact lithe_v2 entity rules."""
    if field not in MCU_FIELDS:
        raise ValueError(f"Unsupported MCU field {field!r}")
    if field in ("loudness", "night_mode", "bluetooth_available", "aux_available"):
        if not isinstance(value, bool):
            raise ValueError("Use a Boolean switch value")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value != int(value):
        raise ValueError("Use an integer setting value")
    ival = int(value)
    if field in ("bass", "mid", "treble", "balance"):
        if not -6 <= ival <= 6:
            raise ValueError("EQ/balance value must be between -6 and 6")
        if field != "balance" and current_preset_index not in (None, 0):
            raise ValueError("Select the Normal EQ preset before adjusting individual EQ bands")
        return ival
    if field == "output":
        if ival not in OUTPUT_MODES:
            raise ValueError("Unsupported output mode")
        return ival
    if field == "preset_index":
        if ival not in EQ_PRESETS:
            raise ValueError("Unsupported EQ preset")
        return ival
    raise ValueError(f"Unsupported field {field!r}")


class HACoordinatorAdapter:
    """Adapts speakerd /v1/state and /v1/commands to the lithe_v2 coordinator contract.

    Preserves MAC-stable device identifiers and all 17 entity unique_ids while
    exposing desired vs. reported values, freshness, provenance, and simulated
    backend boundaries without creating a duplicate media_player entity.
    """

    def __init__(
        self,
        client: NativeClient,
        mac: str,
        speaker_name: str,
        *,
        firmware_base: str = "simulated-v1.3",
    ) -> None:
        self.client = client
        self.mac = normalize_mac(mac)
        self.speaker_name = speaker_name
        self.firmware_base = firmware_base
        self.entity_unique_ids = build_entity_unique_ids(self.mac)
        self._last_snapshot: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self._epoch = 0
        self._request_serial = 0
        self._generation = 0
        self._boot = ""
        self._revision = 0
        self._retired_boots: deque[str] = deque(maxlen=32)
        self._unavailable_reason = "not_observed"
        self._is_on: bool = True

    @property
    def is_on(self) -> bool:
        with self._lock:
            return self._is_on

    @property
    def available(self) -> bool:
        with self._lock:
            return self._last_snapshot is not None

    @property
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            if self._last_snapshot is not None:
                return copy.deepcopy(self._last_snapshot)
            return {
                "domain": DOMAIN, "mac": self.mac, "name": self.speaker_name,
                "firmware_base": self.firmware_base, "backend": "simulated",
                "hardware_connected": False, "available": False,
                "availability_reason": self._unavailable_reason,
                "connection_generation": self._generation,
                "boot_id": None, "revision": None,
                "is_on": self._is_on, "power_state": "on" if self._is_on else "off",
                "mcu_available": False, "mcu_all_fresh": False,
                "mcu": {}, "mcu_desired": {}, "mcu_fresh": {}, "mcu_provenance": {},
                "source_id": "unknown", "play_state_id": "unknown", "health": {},
                "entity_unique_ids": dict(self.entity_unique_ids),
                "restart_status": "not_supported_in_simulated_backend", "restart_detail": None,
            }

    def _invalidate(self, reason: str) -> None:
        self._last_snapshot = None
        self._unavailable_reason = reason

    def refresh_snapshot(self) -> dict[str, Any]:
        """Fetch GET /v1/state and map to the lithe_v2 coordinator dictionary."""
        with self._lock:
            self._request_serial += 1
            serial, epoch = self._request_serial, self._epoch
        try:
            state = self.client.get_state()
            with self._lock:
                if serial != self._request_serial or epoch != self._epoch:
                    raise StaleStateError("Refresh belongs to an older request/session")
                return self.map_state(state)
        except StaleStateError:
            raise
        except Exception:
            with self._lock:
                if serial == self._request_serial and epoch == self._epoch:
                    self._invalidate("refresh_failed")
            raise

    async def watch_snapshots(self, options: WatchOptions | None = None):
        """Map the async watcher to HA payloads without blocking HA's event loop.

        Only one watch owns the adapter cache. An older iterator/GET cannot
        overwrite a replacement watcher or clear its current state on exit.
        """
        with self._lock:
            self._epoch += 1
            epoch = self._epoch
            self._generation = 0
            self._request_serial += 1
            self._invalidate("connecting")
        updates = self.client.watch_state(options)
        try:
            async for update in updates:
                with self._lock:
                    if epoch != self._epoch:
                        return
                    yield_snapshot = self.apply_watch_update(update)
                yield yield_snapshot
        finally:
            await updates.aclose()
            with self._lock:
                if epoch == self._epoch:
                    self._request_serial += 1
                    if self._unavailable_reason not in ("unauthorized", "identity_mismatch", "client_error"):
                        self._invalidate("stopped")

    def apply_watch_update(self, update: StateUpdate) -> dict[str, Any]:
        with self._lock:
            if type(update.available) is not bool:
                raise StreamProtocolError("Availability must be Boolean")
            if type(update.generation) is not int or update.generation < 1:
                raise StreamProtocolError("Invalid connection generation")
            if update.generation < self._generation:
                raise StaleStateError("Update belongs to a retired connection")
            self._generation = update.generation
            self._request_serial += 1  # retire in-flight GETs from before this update
            if not update.available:
                if update.state is not None:
                    raise StreamProtocolError("Unavailable update must omit state")
                self._invalidate(update.reason)
                return self.snapshot
            return self.map_state(update.state)

    def map_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Convert a /v1/state snapshot into a lithe_v2-compatible coordinator payload."""
        with self._lock:
            try:
                return self._map_state(state)
            except StaleStateError:
                raise
            except Exception:
                self._invalidate("invalid_state")
                raise

    def _map_state(self, state: dict[str, Any]) -> dict[str, Any]:
        validate_snapshot(state)
        boot, revision = state["boot_id"], state["revision"]
        if boot in self._retired_boots or (boot == self._boot and revision < self._revision):
            raise StaleStateError("Snapshot is older than the accepted boot/revision")
        settings = state.get("settings")
        if not isinstance(settings, dict):
            raise NativeClientError("Missing settings map in /v1/state")

        reported_mcu: dict[str, int | bool] = {}
        desired_mcu: dict[str, int | bool] = {}
        fresh_flags: dict[str, bool] = {}
        provenance_map: dict[str, str] = {}

        for field in MCU_FIELDS:
            entry = settings.get(field)
            if not isinstance(entry, dict):
                raise NativeClientError(f"Missing setting {field!r} in /v1/state")
            if type(entry.get("fresh")) is not bool or not isinstance(entry.get("provenance"), str):
                raise NativeClientError("Malformed setting freshness/provenance")
            for key in ("reported", "desired"):
                try:
                    if entry[key] is None and not entry["fresh"]:
                        continue
                    expected_type = bool if field in ("loudness", "night_mode", "bluetooth_available", "aux_available") else int
                    if type(entry[key]) is not expected_type:
                        raise ValueError("Wrong setting type")
                    validate_mcu_setting(field, entry[key], current_preset_index=0)
                except (KeyError, ValueError, TypeError) as error:
                    raise NativeClientError(f"Malformed {field} setting value") from error
            if entry["reported"] is not None:
                reported_mcu[field] = entry["reported"]
            if entry["desired"] is not None:
                desired_mcu[field] = entry["desired"]
            fresh_flags[field] = entry["fresh"]
            provenance_map[field] = entry["provenance"]

        source_obj = state.get("source", {})
        if not isinstance(source_obj, dict) or not isinstance(state.get("health", {}), dict):
            raise NativeClientError("Malformed source/health state")
        reported_source = str(source_obj.get("reported", "unknown"))
        policy = source_obj.get("policy") or {}
        if not isinstance(policy, dict):
            raise NativeClientError("Malformed source policy")
        phase = str(policy.get("phase", "unknown"))

        software_flags: dict[str, bool] = {}
        for field in SOFTWARE_FIELDS:
            entry = settings.get(field)
            if isinstance(entry, dict) and type(entry.get("reported")) is bool:
                software_flags[field] = entry["reported"]

        software_volumes: dict[str, int] = {}
        for field in SOFTWARE_VOLUME_FIELDS:
            entry = settings.get(field)
            if isinstance(entry, dict) and type(entry.get("reported")) is int and 0 <= entry["reported"] <= 100:
                software_volumes[field] = entry["reported"]

        # Keep simulated vs. physical health explicit: mcu_available indicates
        # that the control plane returned all 10 reported fields, while
        # mcu_all_fresh distinguishes confirmed logical simulation from
        # unconfirmed legacy bridge field observations.
        snapshot = {
            "domain": DOMAIN,
            "mac": self.mac,
            "name": self.speaker_name,
            "firmware_base": self.firmware_base,
            "backend": state["backend"],
            "hardware_connected": state["hardware_connected"],
            "available": True,
            "availability_reason": "snapshot",
            "connection_generation": self._generation,
            "boot_id": state.get("boot_id", ""),
            "revision": state.get("revision", 0),
            "source_id": reported_source,
            "play_state_id": phase,
            "mcu_available": len(reported_mcu) == len(MCU_FIELDS),
            "mcu_all_fresh": all(fresh_flags.values()),
            "mcu": reported_mcu,
            "mcu_desired": desired_mcu,
            "mcu_fresh": fresh_flags,
            "mcu_provenance": provenance_map,
            "software": software_flags,
            "software_volumes": software_volumes,
            "health": state.get("health", {}),
            "is_on": self._is_on,
            "power_state": "on" if self._is_on else "off",
            "entity_unique_ids": dict(self.entity_unique_ids),
            "restart_status": "not_supported_in_simulated_backend",
            "restart_detail": None,
        }
        if self._boot and boot != self._boot:
            self._retired_boots.append(self._boot)
        self._boot, self._revision = boot, revision
        self._unavailable_reason = "snapshot"
        self._last_snapshot = copy.deepcopy(snapshot)
        return copy.deepcopy(snapshot)

    def set_mcu(
        self,
        field: str,
        value: int | bool,
        *,
        cmd_id: str | None = None,
        timeout_ms: int = 1000,
        allow_unconfirmed_observation: bool = False,
    ) -> dict[str, Any]:
        """Validate and dispatch one setting command without blind retry, then refresh state.

        In logical simulation mode, commands finish with status == 'confirmed'.
        In P3 bridge rehearsal mode (inner or outer Mailbox 112), commands finish
        with status == 'outcome_unknown' because legacy wire replies lack a
        transaction correlation ID; callers must pass allow_unconfirmed_observation=True
        to accept a matching reported observation when fresh is False.
        """
        # Resolve the current preset/boot before every mutation; an old cached
        # Normal preset must not unlock sliders after a disconnected session.
        before = self.refresh_snapshot()
        current_preset = before["mcu"].get("preset_index")
        if field in ("bass", "mid", "treble") and current_preset is None:
            raise NativeClientError("The current EQ preset is unavailable")
        validated = validate_mcu_setting(field, value, current_preset_index=current_preset)

        req_id = cmd_id or f"ha-{field}-{uuid.uuid4().hex[:12]}"
        receipt = None
        terminal = None
        try:
            receipt = self.client.submit_command(req_id, field, validated, timeout_ms=timeout_ms)
            terminal = self.client.wait_command(req_id)
            updated = self.refresh_snapshot()
        except Exception as error:
            raise CommandOutcomeUnknownError(req_id, receipt, "Command could not be reconciled; it was not retried", terminal) from error

        if updated["boot_id"] != before["boot_id"]:
            raise CommandOutcomeUnknownError(req_id, receipt, "Service restarted during command; outcome is unknown", terminal)
        if not isinstance(terminal, dict) or terminal.get("id") != req_id:
            raise CommandOutcomeUnknownError(req_id, receipt, "Command reply did not match the submitted ID", terminal)

        status = terminal.get("status")
        if status == "confirmed" and updated["mcu"].get(field) == validated:
            return updated
        if (
            allow_unconfirmed_observation
            and status == "outcome_unknown"
            and updated["mcu"].get(field) == validated
            and updated["mcu_provenance"].get(field) == "simulated_legacy_field_observation"
        ):
            return updated
        raise NativeClientError(
            f"Setting {field}={validated!r} finished with status={status!r}, "
            f"reported={updated['mcu'].get(field)!r}, fresh={updated['mcu_fresh'].get(field)!r}"
        )

    def select_source(
        self,
        source_name: str,
        *,
        session_id: str | None = None,
        takeover: bool = True,
        cmd_id: str | None = None,
        timeout_ms: int = 1500,
    ) -> dict[str, Any]:
        """Request explicit source selection (airplay, spotify, announcement, etc.)."""
        src = source_name.lower().strip()
        valid_sources = ("airplay", "spotify", "announcement", "bluetooth", "aux", "cast")
        if src not in valid_sources:
            raise ValueError(f"Unsupported source {source_name!r}; must be one of {valid_sources}")

        before = self.refresh_snapshot()
        req_id = cmd_id or f"ha-src-{uuid.uuid4().hex[:12]}"
        sess_id = session_id or f"sess-{uuid.uuid4().hex[:8]}"

        try:
            self.client.submit_source(
                req_id,
                operation="select",
                source=src,
                session_id=sess_id,
                takeover=takeover,
                timeout_ms=timeout_ms,
            )
            terminal = self.client.wait_source_command(req_id, timeout=timeout_ms / 1000.0 + 1.0)
            updated = self.refresh_snapshot()
        except Exception as error:
            raise CommandOutcomeUnknownError(req_id, None, "Source command could not be reconciled", None) from error

        if updated["boot_id"] != before["boot_id"]:
            raise CommandOutcomeUnknownError(req_id, None, "Service restarted during source selection", terminal)

        if terminal.get("status") not in ("confirmed", "accepted"):
            raise NativeClientError(f"Source select failed: {terminal.get('error', 'unknown error')}")
        return updated

    def release_source(
        self,
        *,
        cmd_id: str | None = None,
        timeout_ms: int = 1500,
    ) -> dict[str, Any]:
        """Release the currently active source lease, returning the speaker to idle."""
        before = self.refresh_snapshot()
        req_id = cmd_id or f"ha-rel-{uuid.uuid4().hex[:12]}"

        try:
            self.client.submit_source(
                req_id,
                operation="release",
                timeout_ms=timeout_ms,
            )
            terminal = self.client.wait_source_command(req_id, timeout=timeout_ms / 1000.0 + 1.0)
            updated = self.refresh_snapshot()
        except Exception as error:
            raise CommandOutcomeUnknownError(req_id, None, "Source release could not be reconciled", None) from error

        if updated["boot_id"] != before["boot_id"]:
            raise CommandOutcomeUnknownError(req_id, None, "Service restarted during source release", terminal)

        if terminal.get("status") not in ("confirmed", "accepted"):
            raise NativeClientError(f"Source release failed: {terminal.get('error', 'unknown error')}")
        return updated

    def turn_off(
        self,
        *,
        cmd_id: str | None = None,
        timeout_ms: int = 1500,
    ) -> dict[str, Any]:
        """Place speaker into audio standby by releasing active audio streams and quiescing output.

        Note: The Lithe hardware lacks an AC mains power relay. 'Standby' represents
        quiescing active streaming/decoding pipelines, not electrical mains shutoff.
        """
        # If an audio stream is active, release it to terminate streaming/decoding
        try:
            self.release_source(cmd_id=cmd_id, timeout_ms=timeout_ms)
        except NativeClientError as err:
            # If the speaker was already idle (no active lease), that is an expected condition for standby
            if "no active source lease" not in str(err).lower():
                raise

        with self._lock:
            self._is_on = False
            if self._last_snapshot is not None:
                self._last_snapshot["is_on"] = False
                self._last_snapshot["power_state"] = "off"
            return self.snapshot

    def turn_on(
        self,
        *,
        timeout_ms: int = 1500,
    ) -> dict[str, Any]:
        """Turn on / wake: exit standby mode and return speaker to ready state."""
        with self._lock:
            self._is_on = True
            if self._last_snapshot is not None:
                self._last_snapshot["is_on"] = True
                self._last_snapshot["power_state"] = "on"
        try:
            return self.refresh_snapshot()
        except Exception:
            return self.snapshot

    def set_output_mode(
        self,
        mode: int | str,
        *,
        cmd_id: str | None = None,
        timeout_ms: int = 1000,
    ) -> dict[str, Any]:
        """Configure master/slave stereo pair routing (Stereo, Stereo Inverted, Mono, Left, Right)."""
        mode_val: int
        if isinstance(mode, str):
            clean = mode.strip().lower()
            reverse_map = {name.lower(): val for val, name in OUTPUT_MODES.items()}
            if clean not in reverse_map:
                raise ValueError(f"Unknown output mode {mode!r}; valid: {list(OUTPUT_MODES.values())}")
            mode_val = reverse_map[clean]
        elif isinstance(mode, int):
            if mode not in OUTPUT_MODES:
                raise ValueError(f"Unknown output mode {mode}; valid: {list(OUTPUT_MODES.keys())}")
            mode_val = mode
        else:
            raise ValueError("Output mode must be an int (0..4) or string")

        return self.set_mcu("output", mode_val, cmd_id=cmd_id, timeout_ms=timeout_ms)

    def set_module_enabled(
        self,
        module: str,
        enabled: bool,
        *,
        cmd_id: str | None = None,
        timeout_ms: int = 1000,
    ) -> dict[str, Any]:
        """Enable or disable advertising/availability for a receiver module (bluetooth, airplay, cast, aux)."""
        clean = module.strip().lower()
        mapping = {
            "bluetooth": "bluetooth_available",
            "bt": "bluetooth_available",
            "aux": "aux_available",
            "aux_exclusive": "aux_exclusive",
            "airplay": "airplay_available",
            "cast": "cast_available",
            "google_cast": "cast_available",
            "spotify": "spotify_available",
        }
        if clean not in mapping:
            raise ValueError(f"Unknown module {module!r}; valid: {list(mapping.keys())}")
        field = mapping[clean]
        if field in MCU_FIELDS:
            return self.set_mcu(field, enabled, cmd_id=cmd_id, timeout_ms=timeout_ms)

        req_id = cmd_id or f"ha-mod-{uuid.uuid4().hex[:12]}"
        self.client.submit_command(req_id, field, 1 if enabled else 0, timeout_ms=timeout_ms)
        terminal = self.client.wait_command(req_id, timeout=timeout_ms / 1000.0 + 1.0)
        if terminal.get("status") not in ("confirmed", "accepted"):
            raise NativeClientError(f"Module setting {field} failed: {terminal.get('error', 'unknown error')}")
        return self.refresh_snapshot()

    def set_aux_exclusive(
        self,
        enabled: bool,
        *,
        cmd_id: str | None = None,
        timeout_ms: int = 1500,
    ) -> dict[str, Any]:
        """Toggle exclusive wired AUX ('Dumb Speaker' mode).

        When enabled, locks audio exclusively to analog line input and disables
        wireless playback. This is two device operations: the MCU availability
        flag and the daemon routing policy. Both must be reported, so a policy
        failure is raised rather than hidden behind a successful MCU write.
        """
        self.set_mcu("aux_available", enabled, cmd_id=cmd_id, timeout_ms=timeout_ms)

        # The policy command gets a state-specific id. Reusing one id for enable
        # and disable makes the daemon treat the second call as a replay of the
        # first, so the opposite intent would be silently dropped.
        suffix = "-excl-on" if enabled else "-excl-off"
        base = cmd_id or f"ha-aux-{uuid.uuid4().hex[:8]}"
        if len(base) + len(suffix) > 64:
            base = base[: 64 - len(suffix)]
        excl_id = f"{base}{suffix}"
        rollback_suffix = "-rb-off" if enabled else "-rb-on"
        rollback_base = base[: 64 - len(rollback_suffix)]
        rollback_id = f"{rollback_base}{rollback_suffix}"
        try:
            self.client.submit_command(excl_id, "aux_exclusive", 1 if enabled else 0, timeout_ms=timeout_ms)
            terminal = self.client.wait_command(excl_id, timeout=timeout_ms / 1000.0 + 1.0)
        except Exception as exc:  # transport, timeout or terminal error
            try:
                self.set_mcu("aux_available", not enabled, cmd_id=rollback_id, timeout_ms=timeout_ms)
            except Exception:
                pass
            raise NativeClientError(
                f"AUX exclusive policy did not apply (aux_available={enabled} rolled back): {exc}"
            ) from exc
        if terminal.get("status") not in ("confirmed", "accepted"):
            try:
                self.set_mcu("aux_available", not enabled, cmd_id=rollback_id, timeout_ms=timeout_ms)
            except Exception:
                pass
            raise NativeClientError(
                "AUX exclusive policy failed: "
                f"{terminal.get('error', 'unknown error')} (aux_available={enabled} rolled back)"
            )
        return self.refresh_snapshot()

    def interrupt_chime(
        self,
        *,
        cmd_id: str | None = None,
        timeout_ms: int = 1500,
    ) -> dict[str, Any]:
        """Interrupt / override any active priority chime or alert, returning speaker to idle or prior audio."""
        return self.release_source(cmd_id=cmd_id, timeout_ms=timeout_ms)


class MultiSpeakerOperationError(NativeClientError):
    """Multi-speaker operation encountered failures across one or more target speakers."""

    def __init__(self, message: str, results: dict[str, Any], errors: dict[str, Exception]) -> None:
        super().__init__(message)
        self.results = results
        self.errors = errors


class MultiSpeakerCoordinator:
    """Manages multi-room speaker targets, group playback, and ceiling pair modes across speakers."""

    def __init__(self, speakers: dict[str, HACoordinatorAdapter] | None = None) -> None:
        self._speakers: dict[str, HACoordinatorAdapter] = dict(speakers or {})
        self._lock = threading.RLock()

    def register_speaker(self, adapter: HACoordinatorAdapter) -> None:
        with self._lock:
            self._speakers[adapter.mac] = adapter

    def unregister_speaker(self, mac: str) -> None:
        norm = normalize_mac(mac)
        with self._lock:
            self._speakers.pop(norm, None)

    @property
    def speakers(self) -> dict[str, HACoordinatorAdapter]:
        with self._lock:
            return dict(self._speakers)

    def _execute_targets(
        self,
        targets: list[tuple[str, Any]],
        call_fn: Any,
    ) -> dict[str, dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        errors: dict[str, Exception] = {}
        for mac, arg in targets:
            spk = self._speakers.get(mac)
            if spk is None:
                continue
            try:
                if arg is not None:
                    results[mac] = call_fn(spk, arg)
                else:
                    results[mac] = call_fn(spk)
            except Exception as exc:
                errors[mac] = exc
                results[mac] = {
                    "status": "error",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                }
        if errors and len(errors) == len(targets):
            first_mac = next(iter(errors))
            first_exc = errors[first_mac]
            raise MultiSpeakerOperationError(
                f"Multi-speaker operation failed across all {len(targets)} speaker(s); first error on {first_mac}: {first_exc}",
                results=results,
                errors=errors,
            ) from first_exc
        return results

    def select_targets_source(
        self,
        source_name: str,
        target_macs: list[str] | None = None,
        *,
        takeover: bool = True,
        timeout_ms: int = 1500,
    ) -> dict[str, dict[str, Any]]:
        """Select a source (AirPlay, Spotify, etc.) across selected speakers (or all if None)."""
        with self._lock:
            targets = [
                (normalize_mac(m), None)
                for m in (target_macs or list(self._speakers.keys()))
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk: spk.select_source(source_name, takeover=takeover, timeout_ms=timeout_ms),
        )

    def release_targets(
        self,
        target_macs: list[str] | None = None,
        *,
        timeout_ms: int = 1500,
    ) -> dict[str, dict[str, Any]]:
        """Release active sources on selected speakers, returning them to idle."""
        with self._lock:
            targets = [
                (normalize_mac(m), None)
                for m in (target_macs or list(self._speakers.keys()))
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk: spk.release_source(timeout_ms=timeout_ms),
        )

    def configure_stereo_pairs(
        self,
        modes: dict[str, int | str],
        *,
        timeout_ms: int = 1000,
    ) -> dict[str, dict[str, Any]]:
        """Configure master/slave stereo mode per speaker (e.g. Stereo Inverted for reversed ceiling pairs)."""
        with self._lock:
            targets = [
                (normalize_mac(m), mode)
                for m, mode in modes.items()
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk, mode: spk.set_output_mode(mode, timeout_ms=timeout_ms),
        )

    def turn_off_targets(
        self,
        target_macs: list[str] | None = None,
        *,
        timeout_ms: int = 1500,
    ) -> dict[str, dict[str, Any]]:
        """Turn off / standby across selected speakers (or all if None)."""
        with self._lock:
            targets = [
                (normalize_mac(m), None)
                for m in (target_macs or list(self._speakers.keys()))
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk: spk.turn_off(timeout_ms=timeout_ms),
        )

    def turn_on_targets(
        self,
        target_macs: list[str] | None = None,
        *,
        timeout_ms: int = 1500,
    ) -> dict[str, dict[str, Any]]:
        """Turn on / wake across selected speakers (or all if None)."""
        with self._lock:
            targets = [
                (normalize_mac(m), None)
                for m in (target_macs or list(self._speakers.keys()))
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk: spk.turn_on(timeout_ms=timeout_ms),
        )

    def set_module_enabled_targets(
        self,
        module: str,
        enabled: bool,
        target_macs: list[str] | None = None,
        *,
        timeout_ms: int = 1000,
    ) -> dict[str, dict[str, Any]]:
        """Enable or disable advertising/availability for a receiver module across selected speakers."""
        with self._lock:
            targets = [
                (normalize_mac(m), None)
                for m in (target_macs or list(self._speakers.keys()))
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk: spk.set_module_enabled(module, enabled, timeout_ms=timeout_ms),
        )

    def set_aux_exclusive_targets(
        self,
        enabled: bool,
        target_macs: list[str] | None = None,
        *,
        timeout_ms: int = 1500,
    ) -> dict[str, dict[str, Any]]:
        """Toggle exclusive wired AUX ('Dumb Speaker') mode across selected speakers."""
        with self._lock:
            targets = [
                (normalize_mac(m), None)
                for m in (target_macs or list(self._speakers.keys()))
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk: spk.set_aux_exclusive(enabled, timeout_ms=timeout_ms),
        )

    def interrupt_targets(
        self,
        target_macs: list[str] | None = None,
        *,
        timeout_ms: int = 1500,
    ) -> dict[str, dict[str, Any]]:
        """Interrupt / override active chime or audio stream across selected speakers."""
        with self._lock:
            targets = [
                (normalize_mac(m), None)
                for m in (target_macs or list(self._speakers.keys()))
                if normalize_mac(m) in self._speakers
            ]
        return self._execute_targets(
            targets,
            lambda spk: spk.interrupt_chime(timeout_ms=timeout_ms),
        )


class StaleStateError(NativeClientError):
    """A retired request/connection attempted to replace current HA state."""


class CommandOutcomeUnknownError(NativeClientError):
    """Mutation may have run; preserve its ID/receipt and never retry blindly."""

    def __init__(self, command_id: str, receipt: dict | None, message: str, terminal_result: dict | None = None) -> None:
        super().__init__(message)
        self.command_id = command_id
        self.receipt = copy.deepcopy(receipt)
        self.terminal_result = copy.deepcopy(terminal_result)
