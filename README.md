**English** · [Deutsch](README.de.md)

# Nuki+

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz/docs/faq/custom_repositories)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A secure and reliable community integration for Nuki devices in Home Assistant.
Smart Locks and Opener, local push via the Nuki Bridge, optionally the Nuki Web API.

> **If Home Assistant says the door was opened, it was opened.
> And it never opens twice or late.**

> [!NOTE]
> Free, unofficial hobby project – not affiliated with, endorsed or supported by Nuki Home Solutions GmbH.
> Nuki name and logo © Nuki Home Solutions GmbH, see [Legal notice](#legal-notice).

**Formerly nuki_ng** – same integration, same entity IDs, nothing to do.

## Why Nuki+?

Compared with the **Core** integration built into Home Assistant and with **kvj**, the project Nuki+ is based on:

| Security | Core | kvj | **Nuki+** |
|---|:-:|:-:|:-:|
| Encrypted token | ☑️ ¹ | ❌ | ✅ |
| Push only from bridge | ❌ | ❌ | ✅ |
| Push data validated | ❌ | ❌ | ✅ |
| Secret webhook ID | ❌ | ❌ | ✅ |
| Blocks "open all" | ➖ | ❌ | ✅ |
| Admin-only maintenance | ➖ | ❌ | ✅ |

| Reliability | Core | kvj | **Nuki+** |
|---|:-:|:-:|:-:|
| Checks action result | ❌ | ❌ | ✅ |
| Retries on bridge failure | ❌ | ❌ | ✅ |
| Never opens twice/late | ➖ ³ | ➖ ³ | ✅ |
| Result for scripts | ❌ | ❌ | ✅ |
| Handles busy bridge | ❌ | ❌ | ✅ |
| Survives bridge reboot | ❌ | ❌ | ✅ |
| Ignores stale states | ❌ | ❌ | ✅ |
| Keeps other callbacks | ✅ | ❌ | ✅ |
| Fully async | ❌ | ❌ | ✅ |

| Features | Core | kvj | **Nuki+** |
|---|:-:|:-:|:-:|
| Web API / hybrid | ❌ | ✅ | ✅ |
| Doorbell event | ❌ | ❌ | ✅ |
| Bridge health sensors | ❌ | ❌ | ✅ |
| Reboot / FW update | ❌ | ✅ | ✅ |
| RSSI, keypad battery | ❌ | ✅ | ✅ |
| Re-authentication | ✅ | ❌ | ✅ |
| Diagnostics download | ❌ | ❌ | ✅ |
| DHCP discovery | ✅ | ❌ | ✅ ² |

✅ yes · ☑️ partly · ❌ no · ➖ not applicable

<sub>¹ optional, off by default · ² also via the Nuki server; a known bridge gets its new IP address · ³ no retries at all<br>
Core = Home Assistant 2026.11 (pynuki 1.6.3), kvj = kvj/hass_nuki_ng 0.5.5, checked against their source code.</sub>

**Switching from kvj is painless:** same domain, same entity IDs.

> [!TIP]
> **Thank you, Konstantin!** Nuki+ started as [kvj/hass_nuki_ng](https://github.com/kvj/hass_nuki_ng) by Konstantin ([kvj](https://github.com/kvj)).
> His work laid the foundation – bridge callbacks, Web API support and the entity model – and has served many Nuki users well since 2021. Thank you for that great work!
> This project is an improved, independently maintained continuation of it (since 0.7.0), published under the same MIT license.
> The original copyright and license notice are kept in [LICENSE](LICENSE).

## What makes the difference

### 🔒 Security

- **Encrypted token** (Bridge API 1.13): the token never travels over the network, every request is only valid for 60 s. Older firmware falls back to the hashed token. The plain token must be chosen explicitly.
- **Hardened push:** secret random webhook ID, only the bridge IP is accepted, only known and valid fields are used.
- **No opening by accident:** "open" is refused for the whole bridge or several devices. Continuous mode (opens the building door for everyone) and authorization switches are off by default.
- **No secrets** in logs, attributes or diagnostics.

### 🚪 Reliable door actions

- **Verified:** only a confirmed success from the bridge counts. Failures are reported, not swallowed.
- **Safe retries:** after a bridge reboot, lock/unlock are repeated – but only after checking that the command didn't already work.
- **Never twice, never late:** "open" is only repeated if it certainly didn't reach the door, and never after 35 s. A lost answer is reported as `unknown` instead of buzzing again minutes later.

### 🛡️ Stability

- One bridge request at a time – the bridge can't handle more.
- Short outages don't make entities unavailable.
- Outdated states after a bridge reboot can't overwrite newer ones.
- Unknown values show as *unknown* instead of breaking entities.

## Installation

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=kewe87&repository=hass_nuki_ng&category=integration)

1. In HACS, search for **Nuki+** (by kewe87) and install it
2. Restart Home Assistant

If it does not show up yet: HACS → ⋮ → *Custom repositories*, add `https://github.com/kewe87/hass_nuki_ng` with type *Integration*, then install **Nuki+**.

**Coming from kvj:** remove the old repository from HACS (keep the integration), install this one, restart.

Requires Home Assistant 2024.12 or newer.

## Setup

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=nuki_ng)

Search for **Nuki+** (not *Nuki* – that's the built-in one). The bridge is found automatically.

- **Bridge token:** Nuki app → *Manage my devices* → *Bridge* → enable HTTP API, set a token.
- **Web API token** (optional): [web.nuki.io](https://web.nuki.io/) → *API* → *Generate API token*.

Bridge only, Web API only (Smart Lock 3.0 Pro and newer) or both.

### Options

- **Callback URL** – automatic by default. Must be HTTP, the bridge can't do HTTPS.
- **Polling interval** – 30 s. States normally arrive by push.
- **Retries** – 3, see *Reliable door actions*.
- **Authentication** – automatic: encrypted token (firmware ≥ 2.14.0 / 1.22.1), else hashed. *Plain* sends the token unencrypted.
- **Check for firmware updates** – on. Reads the public release notes of the Nuki help center twice a day; no device data is sent.
- **Diagnostics** (collapsed section, each part can be switched off):
  - *Watch the bridge log* – on. Counts Bluetooth drops, data errors and restarts.
  - *Log level for problems* – Warning, Info or Debug.
  - *Logbook entries* – on. Every command and every Bluetooth problem in the logbook.
  - *Repair notice* – on. Shown while the bridge is clearly unstable.

## Supported devices

- **Nuki Smart Lock**, every generation, through a Nuki Bridge with the HTTP API switched on
- **Nuki Smart Lock 3.0 Pro and newer** also without a bridge, through the Nuki Web API
- **Nuki Opener** through a Nuki Bridge
- **Keypad** and **Door Sensor** are no devices of their own: their battery and door state show up on the lock they belong to

Hardware bridges and the software bridge of a Smart Lock can both be used, as long as they offer the HTTP API.

## Actions

### Lock entity

- `lock.lock` – Smart Lock: lock · Opener: ring to open off
- `lock.unlock` – Smart Lock: unlock · Opener: ring to open on
- `lock.open` – Smart Lock: unlatch · Opener: buzz the door

### `nuki_ng.execute_action`

Runs a bridge action on **one** lock or opener and returns the result.

Actions: `unlock`, `lock`, `open`, `lock_n_go`, `lock_n_go_open`, `activate_rto`, `deactivate_rto`, `electric_strike_actuation`, `activate_continuous_mode`, `deactivate_continuous_mode`

```yaml
- action: nuki_ng.execute_action
  target:
    entity_id: lock.nuki_front_door_lock
  data:
    action: electric_strike_actuation
  response_variable: result
  continue_on_error: true
- if: >
    {{ not result.success and
       result.results[0].outcome == 'unknown' }}
  then:
    - action: notify.notify
      data:
        message: Door may have opened.
```

Result per device:

- `success` – true / false
- `outcome` – `success`, `not_executed` or `unknown`
- `attempts` – number of tries
- `verified` – false for the Web API (only accepted)
- `error` – error text or null

### `nuki_ng.checkup`

Checks the bridge and all devices and returns a report (`status`: `ok`, `warning` or `problem`). With `notify: true` it also shows up as a notification – the same as the *Check-up* button. See [Diagnostics](#diagnostics).

### Bridge maintenance (admin only)

`nuki_ng.bridge_reboot`, `nuki_ng.bridge_fwupdate`, `nuki_ng.bridge_delete_callback`

## Entities

Device names follow the Nuki app, entity names the language of Home Assistant (English and German included). Entity IDs never change with the language.

**Per lock / opener**
- Lock with *open* / *opening* state
- Doorbell event and ring action (Opener)
- Door sensor: open, state, security state
- Battery, battery critical, charging, keypad battery
- State, RSSI, firmware
- Firmware update in *Settings → Updates*, with release notes. Nuki installs updates by itself (automatic updates at night) or through the Nuki app, the bridge API cannot start them.
- Bluetooth drops (24 h), duration of the last command
- Continuous mode (Opener, **off by default**)

**Bridge**
- Connected, callback set, callback reachable
- Health (`ok` / `warning` / `problem`), data errors (24 h)
- Last restart, failed actions
- Check-up, reboot and firmware update buttons

**Web API**
- Activity log, last unlock user
- Auto lock, button, ring suppression
- Authorizations (**off by default**)

### Tip: open button with confirmation

```yaml
type: button
entity: lock.nuki_front_door_lock
name: Open
tap_action:
  action: perform-action
  perform_action: lock.open
  target:
    entity_id: lock.nuki_front_door_lock
  confirmation:
    text: Open the door?
```

## Diagnostics

Commands slow, doors not opening, bridge restarting? Press **Check-up** on the *Nuki Bridge* device. After a few seconds a notification lists what is fine and what is not, each with a hint.

Checked: bridge reachable and how fast, clock, token, push updates, signal per device, Bluetooth drops, data errors (often the power supply), restarts, commands with retries, batteries.

Problems also go to the Home Assistant log (level adjustable) and, if switched on, to the logbook. 📖 **[Troubleshooting guide](docs/troubleshooting.md)** – every check explained, typical causes, sensors for graphs and automations.

## Good to know

- *Callback reachable* means Home Assistant serves the URL. Whether the bridge gets through (firewall, VLAN) shows in `last_push` after the next change.
- Avoid very short polling intervals – every request blocks the bridge.
- A lock or opener paired later shows up by itself; one that is unpaired disappears after 30 minutes.

## Known limitations

- **Max. 3 callbacks per bridge.** Nuki+ needs one free slot for push updates and only touches its own; if all three are used, a repair notice says so.
- **Callbacks work over HTTP only.** The bridge cannot call HTTPS URLs, so Home Assistant has to be reachable over plain HTTP in the local network.
- **Opening is refused for several devices at once.** `open`, `lock_n_go_open` and `electric_strike_actuation` only run for a single lock or opener, never for several devices or the whole bridge.
- **Web API actions are only accepted, not verified.** Without a bridge the Nuki server only confirms that it took the command; whether the lock really moved shows with the next state update.
- **Firmware updates cannot be started.** Locks and openers update themselves (automatic updates) or through the Nuki app; the update entity only shows what is new.
- **No targeting by area, floor or label** for the Nuki+ actions: pick the devices or entities directly.

## Use cases

- **Doorbell to the phone:** the Opener's doorbell event triggers an automation that sends a push with the camera picture.
- **Lock at night:** lock all doors at 23:00 and get told if one of them did not confirm (use the result of `nuki_ng.execute_action`).
- **Open for a delivery:** buzz the building door from a dashboard button with confirmation, see the tip above.
- **Watch the bridge:** a notification when *Health* turns to `problem`, for example when the power supply starts to fail.

```yaml
triggers:
  - trigger: state
    entity_id: event.nuki_front_door_doorbell
actions:
  - action: notify.notify
    data:
      message: Someone rang the doorbell.
```

## Removal

1. *Settings → Devices & services → Nuki+*, *⋮ → Delete* on every entry. Nuki+ removes its own callback from the bridge; other callbacks stay.
2. In HACS, open **Nuki+** and choose *⋮ → Remove*, then restart Home Assistant.
3. Optional: switch off the HTTP API of the bridge in the Nuki app if nothing else uses it.

## Like Nuki+?

Then I'd be happy about a ⭐ on [GitHub](https://github.com/kewe87/hass_nuki_ng). It helps others find the project. Bugs and ideas are welcome as [issues](https://github.com/kewe87/hass_nuki_ng/issues).

## Changelog

[CHANGELOG.md](CHANGELOG.md) · [Releases](https://github.com/kewe87/hass_nuki_ng/releases)

## License

MIT – see [LICENSE](LICENSE).
Original work © 2021 Konstantin ([kvj/hass_nuki_ng](https://github.com/kvj/hass_nuki_ng)), changes © 2026 kewe87.

## Legal notice

Nuki+ is a free hobby project, made by Nuki fans for Nuki fans: Nuki builds great smart locks, and this project wants to make them feel at home in Home Assistant too.

It is **not** an official Nuki product and is not affiliated with, endorsed or supported by Nuki Home Solutions GmbH.
The name *Nuki* and the Nuki logo are trademarks of Nuki Home Solutions GmbH; all rights (including copyright in the logo) remain with Nuki. They are used solely to show which devices this integration works with.
If you represent Nuki and would like the logo removed, please open an [issue](https://github.com/kewe87/hass_nuki_ng/issues) – it will be removed right away.

Provided "as is", without warranty.
