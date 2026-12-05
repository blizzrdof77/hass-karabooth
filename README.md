# KaraBooth for Home Assistant

KaraBooth appears in **Settings → Devices & services** as its own integration, with one device for each paired KaraBooth host. Connect over MQTT or authenticated HTTP to monitor playback, control Live Queue, and put the room QR code and singer screen on a dashboard.

## Requirements

- Home Assistant Core 2026.11.3 or later.
- KaraBooth Desktop must be running for live data and controls. [KaraBooth downloads](https://release.thepropervolume.com/booth/)

## Connect from KaraBooth Desktop

If KaraBooth has **Preferences → Home Assistant**, enable MQTT there and connect KaraBooth to the broker configured in Home Assistant's built-in MQTT integration. Keep MQTT discovery enabled in Home Assistant. Open **Settings → Devices & services → Discovered**, select the entry named for your KaraBooth installation, and confirm. MQTT setup uses the broker connection, so leave the Bridge URL and Bridge token blank. If you installed the KaraBooth extension while Home Assistant's MQTT integration was already running, reload MQTT to register KaraBooth's discovery topic.

To enable Live Queue control, enable it in KaraBooth's Home Assistant preferences and copy the installation's control key. Enter it when confirming discovery or under the KaraBooth integration's **Configure** options. Leave the key blank to pair for monitoring. The desktop control key authenticates commands over MQTT. The separate Bridge URL and Bridge token are for the companion's HTTPS API and optional Singer Screen camera.

## Run the bridge on the KaraBooth computer

The standalone Python companion provides the HTTPS API, Singer Screen snapshots, and an MQTT alternative for versions of KaraBooth without Home Assistant preferences. It requires Python 3.14.2 or later and KaraBooth Desktop 0.10.31 or later with **Preferences → Local API and CLI** enabled. Run `karabooth-cli` and the bridge as the same OS user that runs KaraBooth. [Desktop CLI guide](https://github.com/thepropervolume/proper-karaoke-booth/blob/main/docs/local-control-api.md)

From this repository, create a pairing configuration in an owner-controlled directory on the KaraBooth computer.

On Linux or macOS:

```sh
mkdir -p "$HOME/.config/karabooth"
python3 bridge/karabooth_bridge.py init --config "$HOME/.config/karabooth/ha-bridge.json"
```

On Windows in PowerShell:

```powershell
$bridgeFolder = Join-Path $env:LOCALAPPDATA 'KaraBooth-HA'
New-Item -ItemType Directory -Path $bridgeFolder -Force | Out-Null
$bridgeConfig = Join-Path $bridgeFolder 'ha-bridge.json'
py -3.14 bridge/karabooth_bridge.py init --config $bridgeConfig
```

Keep the `serve` command for your chosen connection running while Home Assistant uses KaraBooth. If `karabooth-cli` is missing from PATH, add `--cli /path/to/karabooth-cli` to the serve command. On Windows, use the path to the installed `karabooth-cli.exe`. Use `--profile-dir /path/to/profile` for a separately launched KaraBooth profile.

The `init` command displays the bridge token used for HTTP pairing. The pairing file holds that token and the device ID used for either connection. Keep this file between restarts to preserve your Home Assistant entities, and keep its contents out of source control, shared logs, and dashboards. KaraBooth's own rotating CLI credentials stay on the desktop host.

### Connect over MQTT

1. Set up Home Assistant's built-in **MQTT** integration and connect it to your MQTT 5 broker. Give the KaraBooth bridge its own broker username. For Live Queue control, enforce the topic permissions below. For discovery and status only, use read-only mode. [Home Assistant MQTT setup](https://www.home-assistant.io/integrations/mqtt/)
2. On the KaraBooth computer, install the optional MQTT package in the Python environment that runs the bridge, then start it. Replace the config path with the file created above and use the broker hostname on its TLS certificate.

   ```sh
   python -m pip install -r bridge/requirements-mqtt.txt
   python bridge/karabooth_bridge.py serve --config /path/to/ha-bridge.json --mqtt-broker mqtt.example.net --mqtt-user karabooth_bridge
   ```

   On Windows, use `py -3.14` in place of `python` to match the bridge commands above.

3. Enter the broker password when the bridge prompts. The default port is 8883. Use `--mqtt-port` for another port and `--mqtt-ca` with a trusted CA file for a private certificate authority. To run unattended, use `python bridge/karabooth_bridge.py mqtt-password --file /private/karabooth-mqtt-password` to create a protected password file, then add `--mqtt-password-file /private/karabooth-mqtt-password` to `serve`.
4. With the bridge online, open **Settings → Devices & services** and select the discovered **KaraBooth** under **Discovered**. Confirm to pair without entering a device ID or bridge token. If discovery is unavailable, use **Add integration → KaraBooth → MQTT** and enter the bridge device ID. The MQTT option offers to set up Home Assistant's built-in MQTT integration if it hasn't been configured yet. To add the optional Singer Screen camera to an MQTT connection, reconfigure the entry and enter its **Bridge URL** and **Bridge token** together.

MQTT state and availability are retained. State refresh requests and Live Queue commands and replies are sent without retention. Keep both machines' clocks synchronized for Live Queue commands. The bridge omits song titles, artists, and singer names from MQTT by default. Add `--mqtt-share-playback-details` if you want those details stored temporarily by your broker. MQTT carries show state and Live Queue commands, while Singer Screen stills use the authenticated bridge URL and the QR image is generated in Home Assistant.

#### Read-only MQTT

Add `--mqtt-read-only` to the bridge serve command to discover KaraBooth and monitor its status. Home Assistant can refresh the status. The Live Queue switch and action buttons will show as unavailable. The bridge also omits the room link and code in this mode, so the MQTT connection won't populate the Live Queue QR camera.

Use read-only mode on a trusted broker when per-topic permissions are unavailable. Other clients on an unrestricted broker may read or replace published status. Leave song, artist, and singer sharing off when other broker users should not see those details.

#### Broker topic permissions

Apply these permissions for the exact device ID printed by the bridge. The paths below are relative to `karabooth/v1/<device-id>/`.

| Topic suffix | Bridge account | Home Assistant account |
| --- | --- | --- |
| `availability` | Write | Read |
| `status` | Write | Read |
| `request/status` | Read | Write |
| `room/command` | Read | Write |
| `room/reply` | Write | Read |

Give only the bridge and Home Assistant these permissions. Read-only mode needs only the first three topic permissions. Verify enforcement on your broker before using Live Queue controls. The Home Assistant Mosquitto app has a reported issue with ACL enforcement on 7.1.3. Use read-only mode, a broker with enforced ACLs, or the authenticated HTTP connection below. For a same-host or tunneled broker, `--mqtt-plain --mqtt-broker 127.0.0.1 --mqtt-port 1883` explicitly uses unencrypted local MQTT. [Mosquitto permissions](https://mosquitto.org/man/mosquitto-conf-5.html) · [Mosquitto app ACL issue](https://github.com/home-assistant/app-mosquitto/issues/5)

### Connect over HTTP

Start the bridge with `python3 bridge/karabooth_bridge.py serve --config "$HOME/.config/karabooth/ha-bridge.json"` on Linux or macOS, or `py -3.14 bridge/karabooth_bridge.py serve --config $bridgeConfig` on Windows. In the KaraBooth setup flow, choose **HTTPS** and enter **Bridge URL** and **Bridge token**. The flow also accepts literal HTTP loopback as shown below.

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

#### Find the HTTPS bridge automatically

On the KaraBooth computer, install `bridge/requirements-discovery.txt` in the bridge's Python environment. Add `--bridge-url https://booth.example.net:48320 --discover --register-with-booth` to the private HTTPS listener command. Use the hostname on the TLS certificate and the actual listener port. The discovery announcement stays on the selected LAN interface and carries an authenticated URL hint. The bridge token stays private.

In Home Assistant, select the discovered **KaraBooth**, verify the displayed URL, and enter the bridge token to authorize the connection. The bridge and Home Assistant must share a network that supports mDNS. For a VPN, different subnet, or local loopback, use the manual connection if discovery is unavailable.

#### Retrieve the bridge URL and token

Start the bridge with `--register-with-booth` to make its connection details available to the logged-in desktop owner. For TLS, also provide `--bridge-url`. If you launch KaraBooth with a custom profile, pass the same `--profile-dir` to the bridge and the CLI.

```sh
python bridge/karabooth_bridge.py pairing --config /path/to/ha-bridge.json
python bridge/karabooth_bridge.py pairing --config /path/to/ha-bridge.json --show-token
```

On Windows, use `py -3.14` in place of `python`. The first command gives the saved bridge URL and ID. The second also displays the dedicated Home Assistant token. Keep that output private.

Start the bridge with `--register-with-booth` again whenever you change its listen address, port, or HTTPS hostname so the saved URL follows the change.

KaraBooth Desktop **0.10.31** uses the companion `pairing` commands above. Its installed `karabooth-cli.exe` returns `Unknown command` for `home-assistant status`. The desktop command and authenticated loopback API are tracked in [KaraBooth PR #33](https://github.com/thepropervolume/proper-karaoke-booth/pull/33).

### Enable the optional Singer Screen camera

In KaraBooth, open **Live Queue → LAN Singer Screens**, then start **Singer-Screen Sharing** on your trusted network. Add `--screen-url http://192.168.1.20:4051/stream` to your bridge serve command, using the displayed private address and your configured port. The bridge reads a still from this visual mirror on demand. Use the bridge URL and token for the camera with either connection method. The QR camera needs only an active room link. [KaraBooth Singer-Screen Sharing](https://github.com/thepropervolume/proper-karaoke-booth/blob/main/docs/singer-screen-sharing.md)

## Install and pair in Home Assistant

<!-- ha-marketplace:exclude-start -->
### Install from Home Assistant Marketplace

Open the [KaraBooth listing on your Home Assistant instance](https://my.home-assistant.io/redirect/marketplace_repository/?owner=thepropervolume&repository=ha-karabooth&category=integration), or open **Settings → Marketplace → Add from link** and enter `https://github.com/thepropervolume/ha-karabooth`. Connect GitHub when prompted. Select **KaraBooth**, choose **Install**, and follow the setup flow. [Home Assistant Marketplace](https://www.home-assistant.io/integrations/marketplace/#custom-repositories)

### Manual install

1. Download or clone this repository.
2. Copy `custom_components/karabooth/` into your Home Assistant configuration directory as `custom_components/karabooth/`. Keep the host bridge on the KaraBooth computer.
3. Restart Home Assistant.
4. Open **Settings → Devices & services → Add integration → KaraBooth**, select your connection method, and enter the details above.
<!-- ha-marketplace:exclude-end -->

Use **Reconfigure** on a KaraBooth integration entry to change connection methods while keeping the same bridge device ID and entities.

## Device and dashboard entities

| Entity type | What it shows or does |
| --- | --- |
| Media player | Shows idle, playing, or paused. In the integration's options, enable **Show song title and artist on the media player** to display track details. With MQTT, enable the bridge's detail-sharing flag too. |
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

The validation workflow runs the tests and hassfest. It also runs HACS repository validation when the repository is public. Marketplace catalog discovery needs a public repository with a description, topics, issues enabled, branding, passing checks, and a GitHub release whose version matches the integration manifest. Then submit the repository to `hacs/default`. [Catalog submission guide](https://contributors.home-assistant.io/marketplace/guides/catalog/)

The integration uses Home Assistant's [config flow](https://contributors.home-assistant.io/core/integrations/config-flow/) and [data coordinator](https://contributors.home-assistant.io/core/integrations/fetching-data/) patterns. The [Home Assistant Integration Blueprint](https://github.com/jpawlowski/ha-integration-blueprint) was a reference for the project layout.

Original source code is licensed under the [Mozilla Public License 2.0](LICENSE). The KaraBooth name and icon are The Proper Volume branding.
