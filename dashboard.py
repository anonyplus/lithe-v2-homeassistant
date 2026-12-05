"""Build a room dashboard from its registered Lithe Speaker Controls entities."""

import argparse
import json
from pathlib import Path


GROUPS = (
    ("Playback", ("number:volume", "number:left_volume", "number:right_volume",
                  "switch:channels_linked", "switch:muted", "select:output")),
    ("Sound & EQ", ("select:preset_index", "number:bass", "number:mid", "number:treble",
                    "sensor:eq_bass_effective", "sensor:eq_mid_effective", "sensor:eq_treble_effective",
                    "number:balance", "switch:loudness", "switch:night_mode",
                    "number:loudness_bass", "number:loudness_mid", "number:loudness_treble")),
    ("Inputs", ("sensor:source", "switch:airplay_available", "switch:cast_available", "switch:aux_available",
                "switch:bluetooth_available", "switch:bluetooth_pairable", "sensor:bluetooth_service")),
    ("Announcements", ("select:announcement_output",
                       "number:volume_automation", "number:volume_aes67_mic")),
    ("Network & Identity", ("text:device_name", "sensor:wifi_network", "sensor:wifi_rssi_dbm")),
)


def build_dashboard(entries):
    rooms = {}
    for entry in entries:
        if entry.get("platform") != "lithe_speaker" or entry.get("disabled_by") or not entry.get("device_id"):
            continue
        rooms.setdefault(entry["device_id"], []).append(entry)
    views = []
    for device_id, room in sorted(rooms.items()):
        player = next((entry for entry in room if entry["entity_id"].startswith("media_player.")), None)
        if player is None or not player["unique_id"].endswith("_media_player"):
            continue
        identity = player["unique_id"].removesuffix("_media_player")
        fields = {}
        for entry in room:
            if entry["unique_id"].startswith(identity + "_"):
                domain = entry["entity_id"].split(".", 1)[0]
                fields[domain + ":" + entry["unique_id"][len(identity) + 1:]] = entry["entity_id"]
        title = player.get("name") or player.get("original_name") or identity.replace("-", " ").title()
        cards = [
            {"type": "picture", "image": "/local/lithe-audio/logo.png",
             "tap_action": {"action": "none"}, "hold_action": {"action": "none"}},
            {"type": "media-control", "entity": player["entity_id"]},
        ]
        for group, keys in GROUPS:
            keys = [fields[key] for key in keys if key in fields]
            if keys:
                cards.append({"type": "entities", "title": group, "show_header_toggle": False,
                              "entities": keys})
        views.append({"title": title, "path": device_id, "icon": "mdi:speaker", "cards": cards})
    return {"title": "Lithe Audio", "views": views}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("dashboard", type=Path)
    args = parser.parse_args()
    registry = json.loads(args.registry.read_text(encoding="utf-8"))
    dashboard = build_dashboard(registry["data"]["entities"])
    if not dashboard["views"]:
        parser.error("No registered replacement speaker media player found")
    # JSON is valid YAML, so this file works with Home Assistant's YAML loader.
    args.dashboard.write_text(json.dumps(dashboard, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
