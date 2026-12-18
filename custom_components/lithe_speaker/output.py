"""Only report confirmed playback routing, independent of announcement preferences."""


def confirmed_output(snapshot):
    setting = snapshot.get("settings", {}).get("output", {})
    provenance = setting.get("provenance", "")
    if not setting.get("fresh") or "simulat" in provenance:
        return None
    if not snapshot.get("hardware_connected") and not provenance.startswith("daemon_"):
        return None
    mode = setting.get("reported")
    if type(mode) is not int or mode not in (0, 1, 2, 3):
        return None
    # Announcements can temporarily override the saved music profile. The
    # coordinator also reads state and hardware separately during transitions.
    amplifier = (snapshot.get("hardware_audio") or {}).get("output_mode")
    if amplifier is not None and (type(amplifier) is not int or amplifier != mode):
        return None
    return mode
