# Lithe V2 Home Assistant Integration (`lithe-v2-homeassistant`)

**Custom Home Assistant integration (`lithe_speaker`) for Lithe V2 ceiling speakers running `lithe-v2-open-firmware`.**

> [!WARNING]
> **OPEN FIRMWARE ONLY — NOT COMPATIBLE WITH STOCK FIRMWARE**
>
> This integration communicates exclusively with the authenticated TLS 1.3 API (`:8443`, mDNS `_lithe-speaker._tcp.local.`) provided by **`lithe-v2-open-firmware`**. **It does NOT work with stock Lithe Audio firmware.**

> [!CAUTION]
> **DISCLAIMER & GOOGLE CAST NOTICE**
> - **At Your Own Risk / No Warranty:** Unofficial community integration provided as-is.
> - **Google Cast DOES NOT WORK:** Google Cast is non-functional in `lithe-v2-open-firmware`. Even though the speaker API schema carries legacy compatibility flags such as `cast_available`, do not expect Google Cast playback to function.

---

## Playback and announcement output

The Output selector uses fresh speaker feedback. If the amplifier reports a different mode, the selector temporarily shows an unknown state. A push-to-talk announcement can use its own profile, so check **Announcement output** separately. After speech ends, wait for the next refresh before adjusting music playback.

## Ecosystem & Requirements (Read First!)

- **Required Firmware (Prerequisite):** You **must** flash **`lithe-v2-open-firmware`** (https://github.com/anonyplus/lithe-v2-open-firmware) onto your **Lithe Audio V2 Multi-Room Wi-Fi Ceiling Speakers** first (this integration does not work with stock firmware, V1, or V3 speakers).
- **Recommended Mobile Controller (`lithe-v2-android-app`):** https://github.com/anonyplus/lithe-v2-android-app

**Why using the Android app & Home Assistant integration together is recommended:** This stack was built to **overcome the connection reliability issues** of the 2014 stock software, **allow AirPlay 2 multi-room casting from Android devices**, and deliver the **best multi-room experience** over Wi-Fi. In the future, once USB/wired Ethernet hardware is mapped and soldered on the speaker board, **wired USB/Ethernet over AES67 will unlock the best possible multi-room experience**.

---

## What It Provides

- **Automatic Zero-Conf Discovery & Reauth:** Discovers `_lithe-speaker._tcp.local.` speakers on your LAN, tracks IP address changes automatically, and pins the speaker's ECDSA certificate SHA-256 fingerprint (TOFU).
- **8-Digit PIN Pairing:** Pairs securely via Home Assistant Config Flow (`POST /v1/pairing/begin` + `complete`). Fresh or factory-reset speakers default to Management PIN **`12345678`** until changed via Admin Mode.
- **`media_player` Entity:** Hardware/software master volume control, mute toggle, playback/status state, and input source switching (AirPlay / Bluetooth / AUX when enabled).
- **Switches (`switch.py`):**
  - **Night mode:** Suppresses the speaker's MCU RGB status LEDs cleanly.
  - **Loudness**, **Mute**, **Link left and right**, **AirPlay input**, **Bluetooth input**, **Bluetooth pairing**, **Aux input**, **AirPlay password required**, **Bluetooth PIN required**, and **SSH access** (Admin-gated).
- **DSP, EQ & System Controls:** Numbers (`number.py`), Selects (`select.py`), Buttons (`button.py` — Software Reset, Reboot, etc.), Sensors (`sensor.py`), and Home Assistant Admin services (`set_admin_password`, `unlock_admin`, `lock_admin`).

---

## Installation

### Option 1: HACS (Custom Repository)

1. Ensure your speakers are already flashed with **`lithe-v2-open-firmware`** and reachable on your Home Assistant LAN.
2. In Home Assistant, open **HACS -> Integrations -> Custom repositories**.
3. Add this repository URL with category **Integration**, install **Lithe V2 Speaker**, and restart Home Assistant.
4. Discovered speakers appear under **Settings -> Devices & Services** (or click **Add Integration -> Lithe V2 Speaker**). Enter the speaker's 8-digit Management PIN (`12345678` default if not yet customized).

### Option 2: Manual Installation

1. Copy [`custom_components/lithe_speaker`](custom_components/lithe_speaker) into your Home Assistant `<config>/custom_components/lithe_speaker` directory.
2. Restart Home Assistant and add **Lithe V2 Speaker** from **Settings -> Devices & Services**.
