# KaraBooth for Home Assistant

KaraBooth appears in **Settings → Devices & services** as its own integration, with one device for each paired KaraBooth host. Use the device to monitor the show, control Live Queue, and put the room QR code and singer screen on a dashboard.

## Requirements

- Home Assistant Core 2026.11.3 or later.
- KaraBooth Desktop 0.10.31 or later with **Preferences → Local API and CLI** enabled. KaraBooth must be running for live data and controls. [KaraBooth downloads](https://release.thepropervolume.com/booth/) · [Desktop CLI guide](https://github.com/thepropervolume/proper-karaoke-booth/blob/main/docs/local-control-api.md)
- Python 3.14.2 or later and `karabooth-cli` on the computer running KaraBooth. Run the bridge as the same OS user that runs KaraBooth.

## Run the bridge on the KaraBooth computer

From this repository, create a pairing configuration and start the bridge. Use an owner-controlled directory for that file.

On Linux or macOS:

```sh
mkdir -p "$HOME/.config/karabooth"
python3 bridge/karabooth_bridge.py init --config "$HOME/.config/karabooth/ha-bridge.json"
python3 bridge/karabooth_bridge.py serve --config "$HOME/.config/karabooth/ha-bridge.json"
```

On Windows in PowerShell:

```powershell
$bridgeFolder = Join-Path $env:LOCALAPPDATA 'KaraBooth-HA'
New-Item -ItemType Directory -Path $bridgeFolder -Force | Out-Null
$bridgeConfig = Join-Path $bridgeFolder 'ha-bridge.json'
py -3.14 bridge/karabooth_bridge.py init --config $bridgeConfig
py -3.14 bridge/karabooth_bridge.py serve --config $bridgeConfig
```

Keep this process running while Home Assistant uses KaraBooth. If `karabooth-cli` is missing from PATH, add `--cli /path/to/karabooth-cli` to the serve command. On Windows, use the path to the installed `karabooth-cli.exe`. Use `--profile-dir /path/to/profile` for a separately launched KaraBooth profile.

The `init` command displays the bridge token to enter in Home Assistant. The pairing file holds that token and the device ID. Keep this file between restarts to preserve your Home Assistant entities, and keep its contents out of source control, shared logs, and dashboards. KaraBooth's own rotating CLI credentials stay on the desktop host.

### Connect from Home Assistant

Choose the route that matches where Home Assistant runs:

| Where Home Assistant runs | Bridge endpoint |
| --- | --- |
| On the KaraBooth host with access to its loopback interface | `http://127.0.0.1:48320` |
| On another computer, including Home Assistant OS | A private HTTPS endpoint for the bridge, using a certificate Home Assistant trusts |
| On another computer where you manage SSH port forwarding | `http://127.0.0.1:48320` in the network namespace where Home Assistant runs |

For a private HTTPS listener, add the following flags to the same serve command. Choose the interface address, firewall scope, and hostname for your network. Use the hostname covered by the certificate in Home Assistant, such as `https://booth.example.net:48320`.

```sh
--listen 192.168.1.20 --port 48320 --certfile /private/fullchain.pem --keyfile /private/privkey.pem
```

For a managed SSH tunnel, run this on the machine and in the network namespace that can provide loopback access to Home Assistant. Keep the bridge on its default listener and keep the tunnel running.

```sh
ssh -NT -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:48320:127.0.0.1:48320 user@booth-host
```

For Home Assistant OS, use the private HTTPS arrangement unless you already manage an SSH tunnel that Home Assistant can reach. A container's loopback belongs to that container. Test the endpoint from Home Assistant's network, and keep the bridge on a trusted LAN or VPN.

### Enable the optional Singer Screen camera

In KaraBooth, open **Live Queue → LAN Singer Screens**, then start **Singer-Screen Sharing** on your trusted network. Add `--screen-url http://192.168.1.20:4051/stream` to your bridge serve command, using the displayed private address and your configured port. The bridge reads a still from this visual mirror on demand. The QR camera needs only an active room link. [KaraBooth Singer-Screen Sharing](https://github.com/thepropervolume/proper-karaoke-booth/blob/main/docs/singer-screen-sharing.md)

## Install and pair in Home Assistant

### Manual install from the private repository

1. Sign in to GitHub with repository access and download or clone this repository.
2. Copy `custom_components/karabooth/` into your Home Assistant configuration directory as `custom_components/karabooth/`. Keep the host bridge on the KaraBooth computer.
3. Restart Home Assistant.
4. Open **Settings → Devices & services → Add integration → KaraBooth**. Fill in **Bridge URL** and **Bridge token**, then finish setup.

### Marketplace install for a public release

Once the repository is public, an administrator can use **Settings → Marketplace → Add from link** with `https://github.com/blizzrdof77/hass-karabooth`. Connect GitHub when prompted, select the integration, and choose **Install** to open its setup flow. Home Assistant's Marketplace replaces the separately installed HACS store starting in 2026.11. [Home Assistant Marketplace](https://www.home-assistant.io/integrations/marketplace/)

## Device and dashboard entities

| Entity type | What it shows or does |
| --- | --- |
| Sensors | Live Queue state and URL, playback state, queued and pending request counts, and the application version. Enable the optional song title, artist, and singer sensors from the entity settings. |
| Binary sensors | Host online and whether queue counts are limited by the desktop API. |
| Switch | Turns Live Queue on or off. The state follows the running app. |
| Buttons | Start or stop Live Queue and refresh information from KaraBooth. |
| Text | **Room code for next start** supplies an optional Live Queue code. **QR destination override** accepts an HTTPS URL and changes only the Home Assistant camera. Clear it to use the active room's link. |
| Cameras | **Live Queue QR code** for an active room and **Singer screen** still images when the shared screen is configured. |

Use the QR camera in a picture entity dashboard card. Limit access to dashboards with singer names, join links, or Live Queue controls to the people who should use them. Lyrics are available through the Singer Screen stills. Song transport controls and separate Queue Display capture require additional desktop API support.

## Development and publication

In a Python 3.14 virtual environment on Linux, including WSL, install the test dependency group and run the suite.

```sh
python -m pip install --group test
python -m pytest
```

The validation workflow runs the tests as well as hassfest and HACS repository checks. Marketplace catalog discovery is a separate step after public release. It needs a public repository with a description, topics, issues enabled, branding, passing checks, and a GitHub release whose version matches the integration manifest. Then submit the repository to `hacs/default`. [Catalog submission guide](https://contributors.home-assistant.io/marketplace/guides/catalog/)

The integration uses Home Assistant's [config flow](https://contributors.home-assistant.io/core/integrations/config-flow/) and [data coordinator](https://contributors.home-assistant.io/core/integrations/fetching-data/) patterns. The [Home Assistant Integration Blueprint](https://github.com/jpawlowski/ha-integration-blueprint) was a reference for the project layout.

Original source code is licensed under the [Mozilla Public License 2.0](LICENSE). The KaraBooth name and icon are The Proper Volume branding.
