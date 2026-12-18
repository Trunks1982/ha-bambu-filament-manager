<p align="center"><img src="custom_components/bambu_filament_manager/brand/icon.png" width="110" alt="Bambu Filament Manager logo"></p>

# Bambu Filament Manager

[![Open your Home Assistant instance and open this repository in the Marketplace / HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Trunks1982&repository=ha-bambu-filament-manager&category=integration)
[![Open your Home Assistant instance and start setting up the Bambu Filament Manager.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=bambu_filament_manager)

[![Validate](https://github.com/Trunks1982/ha-bambu-filament-manager/actions/workflows/validate.yml/badge.svg)](https://github.com/Trunks1982/ha-bambu-filament-manager/actions/workflows/validate.yml)
[![Release](https://img.shields.io/github/v/release/Trunks1982/ha-bambu-filament-manager)](https://github.com/Trunks1982/ha-bambu-filament-manager/releases)

Spool inventory for Bambu Lab printers in Home Assistant – with an AMS card that looks like Bambu Studio, NFC stickers, live usage tracking and notifications.

One setup dialog for printer and filament – the printer connection runs through the [Bambu Lab integration (ha-bambulab)](https://github.com/greghesp/ha-bambulab) in the background. No helpers, scripts or automations needed.


<p align="center">
  <img src="docs/card.png" width="24%" alt="AMS card while printing">
  <img src="docs/slot-dialog.png" width="24%" alt="Choose a spool for a slot">
  <img src="docs/new-spool.png" width="24%" alt="New spool with scale and color">
  <img src="docs/card-dark-spools.png" width="24%" alt="Dark theme with spool list">
</p>
<p align="center">
  <img src="docs/drying.png" width="32%" alt="AMS drying with temperature">
  <img src="docs/card-picker.png" width="26%" alt="Live preview in the card picker">
</p>

## Features
- **AMS card like the original**: spools in their real colors with the remaining amount, active slot, humidity/temperature, external spool, AMS HT. Printer picture, cover image of the print, progress, layer, remaining time, temperatures, optional camera.
- **Spool inventory**: name, vendor, Bambu filament profile (catalog), color, nozzle temperatures, empty spool weight, remaining grams. Weighing: enter what the scale shows, the empty spool is subtracted.
- **Load into a slot** with one tap – profile, color and temperatures are sent to the AMS (LAN developer mode, see below).
- **NFC**: scan a sticker with the HA app → a message shows the spool (material, temperature, rest) with **slot buttons** in AMS order – tap “A2” and the spool is loaded, the same message confirms it.
  - HA app on Android: Android allows only 3 buttons, so each page shows 2 slots + “more ▸”; paging updates the same message without a new sound. iPhone: all slots at once.
  - Telegram: one button per slot with the full spool name and its rest; the slot the spool is already in is marked “✓”.
  - Tapping the message opens the card with the spool selected. Unknown sticker → the card offers to create a new spool with it.
- **Bed temperature per spool**: suggested from the Bambu Studio profiles for your printer model and build plate (e.g. Generic ASA on the P2S: 90 °C), or your own value (e.g. 110 °C for ASA). Bambu's slot command has no bed temperature, so at print start the Filament Manager checks the bed target: too cold → warning with a “set bed to 110 °C” button, or – optional – raises it automatically (LAN developer mode).
- **AMS drying** (AMS 2 Pro up to 65 °C, AMS HT up to 85 °C): temperature, duration and spool rotation, with the recommendation of the loaded spools and a warning for PLA. While drying the card shows the remaining time and a stop button (LAN developer mode).
- **AMS humidity warning**: if the humidity stays above your limit for 10 minutes you get a message with a “dry now” button (safe temperature for what is loaded).
- **Costs**: price per spool → cost per print in the usage message, plus monthly usage and cost (sensors and card).
- **Shopping list**: almost empty spools are put on a to-do list of your choice (e.g. the HA shopping list) – once.
- **Print history / print again**: the card shows the last print (picture, date, duration, grams) and the history below it. “Print again” uses the sliced file that the Bambu Lab integration keeps in its file cache – all slicer settings stay as they were. Every filament of the file is matched to a loaded slot (profile, material, color – changeable), the card warns if a spool has not enough left, a different material is refused. Options: bed leveling, flow calibration, timelapse. Also as actions `bambu_filament_manager.print_history` and `bambu_filament_manager.reprint` (e.g. `file: prints/cache/…gcode.3mf`, `slots: ["A2"]`). Needs LAN developer mode and the file cache of ha-bambulab (on by default).
- **Small USB stick is enough**: optional cleanup of the printer's USB stick (option “Clean USB stick after … days”, daily and after each print, or action `bambu_filament_manager.clean_usb` with `dry_run`). Deletes camera recordings and timelapses older than that, and old print files only if Home Assistant already keeps the same file – the 5 newest always stay, unknown files are never touched. “Print again” copies a file back to the stick when needed.
- **Export / import** of all spools as a JSON file (card or actions) for backups or moving.
- **Live usage**: while printing, the grams are subtracted proportionally to the print progress. Cancelled prints only count the printed part. Survives restarts without double counting.
- **Warnings**: “not enough filament for this print” at print start, “almost empty” after the print.
- **Notifications** to any notification service set up in your HA (mobile app, Telegram, WhatsApp integrations, …), selectable in the options: usage after each print, “not enough filament”, “almost empty”, unknown NFC sticker. The scan message can go to its own targets (e.g. phone), everything else e.g. to Telegram. Phones and Telegram get buttons, all other services plain text.
- **Original Bambu spools (RFID)** are added automatically; the AMS reports their rest.
- Sensors per spool and per slot, events, and actions (`bambu_filament_manager.add_spool`, `assign_spool`, `weigh_spool`, …) for your own automations.


> [!IMPORTANT]
> **Everything is only available in local LAN mode with developer mode enabled.**
> Current Bambu firmware only accepts commands from Home Assistant in developer mode. Without it (and always via the Bambu Cloud) the Filament Manager can **read** everything – slots, colors, progress, usage, warnings – but it cannot **send** color, filament profile and temperatures to the AMS. Spools are then only linked to the slot, and you set color/profile on the printer or in Bambu Handy. The card shows a note when this applies.

## Installation
1. Click the first button above (**Open in Marketplace / HACS**) → *Download* → restart Home Assistant.
   Or by hand: Marketplace (or HACS) → ⋮ → Custom repositories → add `Trunks1982/ha-bambu-filament-manager` (type *Integration*) → download → restart.
2. Click the second button (**Add integration**) – or Settings → Devices & services → Add integration → **Bambu Filament Manager**.
3. Choose how the printer is connected – **local (LAN)** with IP address, serial number and access code, or **Bambu Cloud** with your Bambu account (email, password, code from the Bambu email). The printer connection itself is set up in the background in the [Bambu Lab integration (ha-bambulab)](https://github.com/greghesp/ha-bambulab), so it keeps getting their updates for new printers and firmware. If ha-bambulab is not installed yet, the dialog links to it.
   Already have a printer in ha-bambulab? Then it is found automatically – nothing to enter.
4. More printers: integration → *Configure* → *Add printer*.

Filament usage per print needs the 3MF to be readable by ha-bambulab (on printers without SD card: USB stick and “store sent files on external storage” in Bambu Studio).

Add the card in the dashboard: *Add card → By card → Community cards →* **“Bambu Filament”** (with live preview) or `type: custom:bambu-filament-card`. It is loaded automatically – no resource needed.

**Options** (integration → *Configure*):
- *Settings*: notification targets, scan message targets, which messages (incl. bed temperature warning), raise the bed automatically, “almost empty” threshold, shopping list, AMS humidity limit, default empty spool weight and filament amount, add original Bambu spools automatically, NFC stickers to ignore.
- *Add printer – local (LAN)* or *Add printer – Bambu Cloud*.

```yaml
type: custom:bambu-filament-card
printer: <device id>   # optional, first printer by default
show_camera: false
show_spools: true
```
<br><br>
"A coffee for next long night in front of the computer would be great" but of course no one has to.
<br>[![Paypal](https://user-images.githubusercontent.com/41958506/212499642-b2fd097a-0938-4bfc-b37b-74df64592c58.png)](https://www.paypal.com/donate/?hosted_button_id=H94LZRQW9PFQ4)
