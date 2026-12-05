"""Pair a discovered speaker and keep its certificate pin in the config entry."""

from ipaddress import IPv4Address

from homeassistant import config_entries
from homeassistant.components import zeroconf
from homeassistant.helpers import selector
from homeassistant.helpers import entity_registry as er
from homeassistant.core import callback
import voluptuous as vol

from .lithe_native_ha.client import NativeClient, NativeClientError


class SpeakerConfigFlow(config_entries.ConfigFlow, domain="lithe_speaker"):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return SpeakerOptionsFlow()

    async def async_step_zeroconf(self, discovery_info: zeroconf.ZeroconfServiceInfo):
        props = discovery_info.properties or {}
        address = next((str(ip) for ip in discovery_info.ip_addresses if isinstance(ip, IPv4Address)), None)
        if not address:
            return self.async_abort(reason="invalid_device")
        endpoint = {
            "url": f"https://{address}:{discovery_info.port}",
            "device_id": props.get("id") or "",
            "fingerprint": (props.get("fp") or "").lower(),
        }
        try:
            NativeClient(**endpoint_for_client(endpoint), allow_lan=True)
        except ValueError:
            return self.async_abort(reason="invalid_device")
        await self.async_set_unique_id(endpoint["device_id"])
        match = next((entry for entry in self._async_current_entries()
                      if entry.unique_id == endpoint["device_id"]), None)
        if match is not None:
            if match.data["fingerprint"].lower() == endpoint["fingerprint"]:
                self._abort_if_unique_id_configured(updates={"url": endpoint["url"]}, reload_on_update=True)
            if hasattr(match, "async_start_reauth"):
                match.async_start_reauth(
                    self.hass,
                    data={"url": endpoint["url"], "fingerprint": endpoint["fingerprint"]},
                )
            return self.async_abort(reason="identity_changed")
        self._discovered = endpoint
        self.context["title_placeholders"] = {"name": endpoint["device_id"]}
        return await self.async_step_pair()

    async def async_step_user(self, user_input=None):
        return await self._pair("user", user_input, None)

    async def async_step_pair(self, user_input=None):
        return await self._pair("pair", user_input, self._discovered)

    async def async_step_reauth(self, entry_data):
        updates = {}
        if isinstance(entry_data, dict):
            for key in ("url", "fingerprint"):
                val = entry_data.get(key)
                if isinstance(val, str) and val.strip():
                    updates[key] = val.strip()
        self._reauth_updates = updates
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        entry = self._get_reauth_entry()
        reauth_updates = getattr(self, "_reauth_updates", {})
        endpoint = {
            "url": reauth_updates.get("url") or entry.data["url"],
            "device_id": entry.data["device_id"],
            "fingerprint": (reauth_updates.get("fingerprint") or entry.data["fingerprint"]).lower(),
        }
        return await self._pair("reauth_confirm", user_input, endpoint, reauth_entry=entry)

    async def _pair(self, step, user_input, discovered, *, reauth_entry=None):
        errors = {}
        if user_input is not None:
            endpoint = discovered or {key: user_input[key].strip() for key in ("url", "device_id", "fingerprint")}
            endpoint = {**endpoint, "fingerprint": endpoint["fingerprint"].lower()}
            try:
                client = NativeClient(**endpoint_for_client(endpoint), allow_lan=True)
                if discovered is None:
                    await self.async_set_unique_id(endpoint["device_id"])
                    self._abort_if_unique_id_configured()
                credential = await self.hass.async_add_executor_job(client.pair, user_input["pin"], "Home Assistant")
            except (NativeClientError, OSError, ValueError, TimeoutError):
                errors["base"] = "pairing_failed"
            else:
                if reauth_entry is not None:
                    data_updates = {"token": credential.token}
                    if endpoint["url"] != reauth_entry.data.get("url"):
                        data_updates["url"] = endpoint["url"]
                    if endpoint["fingerprint"] != (reauth_entry.data.get("fingerprint") or "").lower():
                        data_updates["fingerprint"] = endpoint["fingerprint"]
                    return self.async_update_reload_and_abort(reauth_entry, data_updates=data_updates)
                return self.async_create_entry(
                    title=endpoint["device_id"],
                    data={**endpoint, "token": credential.token},
                )
        schema = {}
        if discovered is None:
            schema.update({vol.Required(field): str for field in ("url", "device_id", "fingerprint")})
        schema[vol.Required("pin")] = selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        )
        return self.async_show_form(step_id=step, data_schema=vol.Schema(schema), errors=errors,
                                    description_placeholders={"name": (discovered or {}).get("device_id", "")})


def endpoint_for_client(endpoint):
    return {"base_url": endpoint["url"], "device_id": endpoint["device_id"],
            "fingerprint": endpoint["fingerprint"]}


class SpeakerOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            entity_id = user_input.get("playback_entity_id") or ""
            admin_password = user_input.get("admin_password") or ""
            registered = er.async_get(self.hass).async_get(entity_id) if entity_id else None
            if entity_id and (registered is None or registered.platform != "music_assistant"):
                errors["base"] = "invalid_playback_entity"
            elif admin_password and (
                len(admin_password) < 6 or len(admin_password) > 64
                or any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in admin_password)
            ):
                errors["base"] = "invalid_admin_password"
            else:
                data = {"playback_entity_id": entity_id}
                if admin_password:
                    data["admin_password"] = admin_password
                return self.async_create_entry(title="", data=data)
        schema = vol.Schema({
            vol.Optional("playback_entity_id"): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="media_player", integration="music_assistant")
            ),
            vol.Optional("admin_password"): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        })
        suggested = user_input if user_input is not None else self.config_entry.options
        return self.async_show_form(step_id="init", data_schema=self.add_suggested_values_to_schema(schema, suggested),
                                    errors=errors)
