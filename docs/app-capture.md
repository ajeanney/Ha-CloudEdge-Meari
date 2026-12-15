# Recording the official app

When a camera works in the official app (CloudEdge, CloudHome, Arenti, ...)
but not in this integration, the fastest fix is to see exactly what the app
sends to that camera. This guide shows how to record it in 10–20 minutes.

> **Keep agent docs in sync:** when
> [`tools/app_capture.sh`](../tools/app_capture.sh) changes its commands,
> defaults or output files, update this page in the same change.

## What gets recorded, and privacy

The recording holds every packet the app sends and receives while it runs:
the camera's video connection (UDP), and, when it can be decoded, the app's
HTTPS calls to the Meari cloud. CloudEdge 6.4+ pins its API hosts
(`*.cloudedge360.com`, and some calls to `*.mearicloud.com`) to its own
certificate, so by default those calls pass through untouched and stay
encrypted; the rest (such as image storage) is decoded.

It also contains your **account session token**, your cameras' identifiers
and keys, and your public IP address. So:

- **Never attach it to a public GitHub issue.** Ask the maintainer in the
  issue where to send it privately.
- Log in to the app **before** you start recording, so your password is not
  in the recording.
- When the maintainer is done, log out of the app on every device (or change
  your password) to revoke the token.

## Before you start

- **Disable the camera in Home Assistant** (Settings → Devices → the camera
  → Disable) so the integration does not compete with the app for the camera.
  Re-enable it afterwards.
- Charge or plug in the camera.
- Logging in to the app on a new device may log your phone out. Log back in
  afterwards.

## Pick a way to record

| Option | You need | HTTPS decoded | Effort |
|---|---|---|---|
| [A. Phone app, no computer](#a-phone-app-no-computer) | An Android phone with the official app | No | Lowest |
| [B. Capture script](#b-capture-script) | A computer + a rooted Android: redroid (Linux), the Android Studio emulator (any OS), or a rooted phone | Yes on redroid | Medium |

Option A is enough for most camera connection problems, because the camera
traffic is UDP and is recorded in full. Use option B when the maintainer asks
for the decoded cloud calls too.

## A. Phone app, no computer

1. Install [PCAPdroid](https://play.google.com/store/apps/details?id=com.emanuelef.remote_capture)
   (also on F-Droid) on the Android phone that has the official app.
2. In PCAPdroid: set the target app to the official app, and set the
   traffic dump to **PCAP file**.
3. Tap **Ready**, accept the VPN prompt, and choose where to save the file.
4. Open the official app, open the camera's live view, and keep it playing
   for about 30 seconds.
5. Stop the capture in PCAPdroid, then send the `.pcap` file privately.

iPhone users: use option B with an emulator.

## B. Capture script

[`tools/app_capture.sh`](../tools/app_capture.sh) works with any **rooted**
Android that `adb` can reach. It records every packet on the device with its
own `tcpdump`, and, if [mitmproxy](https://mitmproxy.org) is installed on the
computer, decodes the app's HTTPS through `adb reverse`.

Install on the computer: `adb` (Android platform-tools), `bash`, and
optionally `mitmproxy` + `openssl` (HTTPS decoding), `scrcpy` (to see and
control the device), and `unzip` (`.xapk`/`.apkm` bundles). Run `mitmdump` once so it
creates its certificate in `~/.mitmproxy/`.

### 1. Get a rooted Android

Pick one:

- **Linux: redroid (recommended).** Android 14 in Docker, with Intel's ARM
  translator (libhoudini) so current Meari apps run on an x86 PC. Needs
  Docker and a kernel with `binder`.
  Ubuntu and Debian usually need
  `sudo apt install linux-modules-extra-$(uname -r) && sudo modprobe binder_linux devices=binder,hwbinder,vndbinder`.

  ```bash
  ./tools/app_capture.sh redroid-up      # first run downloads ~1 GB
  ```

  libhoudini is proprietary Intel software that Intel does not distribute.
  `redroid-up` downloads it, checksum-pinned, from the third-party mirror the
  community tool [redroid-script](https://github.com/ayasa520/redroid-script)
  uses, and runs it inside the container. Skip redroid if that is not
  acceptable to you.

  Apps and logins persist across `redroid-down` / `redroid-up`.
- **Windows, macOS or Linux: Android Studio emulator.** In the Device
  Manager, create a device with a system image of API 30 or newer (arm64 on
  Apple silicon Macs, x86_64 elsewhere), labelled **Google APIs** (not
  **Google Play**, which cannot be rooted).
  Start it, then run `adb root` once. On Windows, run the script from Git Bash
  or WSL. HTTPS stays encrypted because the emulator's system certificate
  store is read-only; the camera traffic is still recorded.
- **A rooted phone** (Magisk): plug it in by USB and allow USB debugging. It
  needs `tcpdump`. HTTPS stays encrypted unless the mitmproxy certificate is
  already in the system store.

redroid is the tested path. The emulator and rooted phones use the same
commands but have not been tested yet; please report what happens.

If several devices are connected, set `ANDROID_SERIAL` to the one to use
(`adb devices` lists them).

### 2. Install the official app

The simplest source is your own phone. Plug it in by USB, then:

```bash
./tools/app_capture.sh pull-apk com.cloudedge.smarteye   # copies it to tools/apks/
./tools/app_capture.sh install tools/apks/com.cloudedge.smarteye
```

`install` also accepts a single `.apk`, or an `.xapk`/`.apks`/`.apkm` bundle
downloaded from an APK mirror. Keep downloads in `tools/apks/` too (gitignored),
named with the version, e.g. `tools/apks/cloudedge-6.4.0.apkm`.

On x86 emulators, recent app versions close as soon as they start; see
[App closes at once](#troubleshooting). On x86 devices with an ARM translator
(such as redroid), `install` also copies the app's arm64 native libraries into
its lib folder when the APK keeps them packed inside: React Native apps such as
DEKCO otherwise crash at start (`couldn't find DSO to load`). Reinstalling the
app with `install` redoes this.

| App | Package |
|---|---|
| CloudEdge | `com.cloudedge.smarteye` |
| CloudHome / CloudPlus | `com.langshixing.cloudhome` |
| Arenti | `com.arenti.smartlife` |
| ANRAN | `com.anran.arcloud` |

For other apps, the package is the `id=` part of the app's Google Play URL.

### 3. Log in, then record

```bash
./tools/app_capture.sh screen        # opens a window to use the device
```

Log in to the app in that window. Then:

```bash
./tools/app_capture.sh start com.cloudedge.smarteye LAN-HD   # restarts the app; the label is optional
# In the app: open the camera's live view and keep it playing for ~30 s.
# If the maintainer asked, also try the action that fails (wake, SD/HD, ...).
./tools/app_capture.sh stop
```

`stop` writes `tools/captures/<UTC time>[_label].tar.gz`. **Send that file privately.**
When you are done, run `./tools/app_capture.sh redroid-down --purge` if you
used redroid and want to delete it.

### Output

| File | Contents |
|---|---|
| `full.pcap` | Every packet on the device: camera UDP (PPCS, KCP, TURN), MQTT, DNS, HTTPS |
| `flows.mitm` | Decoded HTTPS calls (not the pinned hosts); open with `mitmweb --rfile flows.mitm` |
| `sslkeylog.txt` | TLS keys for the proxied HTTPS |
| `info.env` | App version and Android version |
| `mitm.log` | mitmproxy log |

### Settings

Environment variables: `ANDROID_SERIAL` (device to use), `APK_DIR` (default
`tools/apks/`, gitignored), `CAPTURE_DIR`
(default `tools/captures/`, gitignored), `MITM_PORT` (default `18080`),
`MITM_PASSTHROUGH` (regex of hosts tunnelled without decoding, default
`cloudedge360\.com|mearicloud\.com`; older apps without pinning decode more
with it narrowed),
`REDROID_IMAGE`, `REDROID_NAME`, `REDROID_ADB` (default `127.0.0.1:5555`),
`HOUDINI_URL`/`HOUDINI_SHA256`, `HOUDINI_HACK_URL`/`HOUDINI_HACK_SHA256` and
`HOUDINI_IMAGE` (the local image built from them; `docker rmi` it after
changing any of these).

### Troubleshooting

- **`no root shell`**: on an emulator run `adb root`; Google Play images
  cannot be rooted.
- **`no tcpdump`**: the device's Android build does not include it. Use redroid,
  an emulator, or option A.
- **The app shows no network after `start`**: the device still points at the
  proxy from an interrupted session. Run `./tools/app_capture.sh stop`, or
  `adb shell settings put global http_proxy :0`.
- **App closes at once** (only its icon shows): on x86 Android other than
  `redroid-up` (such as the Android Studio emulator), current Meari apps
  (CloudEdge 6.3.7 and later) crash under Google's ARM translator: their
  packer and native video player do not run there. `install` warns about it.
  Use `redroid-up`, which runs them with Intel's translator, an ARM device
  (a rooted phone), or [option A](#a-phone-app-no-computer). Older app
  versions are no way out: the cloud refuses them after login.

## For agents: making a recording

An agent runs the tooling; the user drives the app, because navigating an app
through `adb` is unreliable. Recording is a network capture, so **ask the user
first** ([AGENTS.md](../AGENTS.md) permissions).

1. **Check what exists.** `ls tools/captures/`: a recording may already answer
   the question (`info.env` gives the app and version; folder labels say the
   camera and network).
2. **Prepare the device yourself.** `./tools/app_capture.sh redroid-up` (Linux),
   then `adb -s 127.0.0.1:5555 shell pm list packages | grep -E 'cloudedge|cloudhome|arenti|anran'`
   to see which app is installed. Install only an APK the user gives you; do
   not download one without asking.
3. **Give the user exact steps**, and run `start`/`stop` yourself when they say
   they are ready. Adapt this template (app name, camera, the action to test):

   > 1. In Home Assistant, disable the camera (Settings → Devices → the camera → Disable).
   > 2. In a terminal, run `./tools/app_capture.sh screen`: a window shows the Android device.
   >    Open **CloudEdge**, log in if asked, and tell me when you see your camera list.
   > 3. *(I start the recording; the app restarts.)* Wait for the camera list again.
   > 4. Tap **Garden**. When the video plays, leave it for 30 seconds, then tap **HD**
   >    and wait 15 more seconds. Tell me when done.
   > 5. *(I stop the recording.)* Re-enable the camera in Home Assistant.

   Use `start <package> <camera>-<LAN|WAN>-<what>` so the folder name says what
   was recorded. To check the screen at any point, run
   `adb -s 127.0.0.1:5555 exec-out screencap -p > shot.png` and read the image.
   Never type the user's password into the device.

## Reading a recording

Each recording is a folder in `tools/captures/` (or extract a received
`.tar.gz` with `tar -xzf <file> -C tools/captures`). Everything below runs in a
terminal with `tshark`/`capinfos` (Wireshark) and `mitmdump` (mitmproxy):

```bash
cd tools/captures/<recording>
cat info.env                                   # app, version, Android
capinfos -cdu full.pcap                        # packets, size, duration
tshark -r full.pcap -q -z conv,udp             # UDP peers: camera, relay, discovery
tshark -r full.pcap -q -z conv,tcp             # TCP peers: signaling, MQTT, proxy
tshark -r full.pcap -Y tls.handshake.extensions_server_name -T fields \
    -e ip.dst -e tcp.dstport -e tls.handshake.extensions_server_name | sort | uniq -c   # host names
mitmdump -nr flows.mitm --flow-detail 3        # decoded HTTPS requests and bodies
tshark -r full.pcap -Y 'udp.port==9100' -T fields \
    -e frame.time_relative -e ip.src -e udp.payload   # raw relay bytes, in order
```

How to recognise the peers in the conversation lists:

| Peer | What it is |
|---|---|
| `172.17.0.x` (redroid) or the phone's IP | the device itself |
| `127.0.0.1:18080` | the app's HTTPS through mitmproxy; decoded in `flows.mitm`, except pinned hosts (only their name, via the host-name command) |
| UDP port `9253` | root discovery: returns the MsgSvr endpoints |
| TCP to the endpoint discovery returned | MsgSvr signaling: SDP, coturn credentials, wake |
| UDP port `9100` | TURN relay: media when the device is not on the camera's LAN |
| UDP to the camera's LAN or public address | direct P2P media; the largest UDP conversation is the video |
| UDP port `32100` | PPCS roots (legacy cameras) |
| TCP to `mqtt-*` (host-name command) | MQTT over TLS: motion events |
| `8.8.8.8:443` | Android's encrypted DNS: there is no plain DNS, so use the host-name command |

The layers inside those packets are described in [protocol.md](protocol.md).
Recordings hold the account token, camera keys and the user's IP addresses:
quote only the bytes you need, and never paste tokens, keys or
`sslkeylog.txt` content into issues, commits or docs.

### Legacy PPCS cameras

The camera transport in `full.pcap` is the same one this integration
implements. For legacy PPCS cameras, the packets are encrypted with the key
after `:` in the device's `p2pInit` string, from the device list. Apps that
pin their API host (CloudEdge 6.4+) keep the device list out of `flows.mitm`;
fetch it with the user's account instead. `decrypt_ppcs_packet` in
[`p2p_streamer/ppcs.py`](../custom_components/cloudplus/p2p_streamer/ppcs.py)
decodes them. Compare the app's first channel-0 `0xD0` payload with
`build_vvp_packet` output.

### Reading the relay leg

The media plane is UDP to the TURN relay on `:9100`. When diffing it against
this integration:

- **TURN ChannelData hides under `data.data`.** Wireshark's STUN/TURN
  dissector recognises ChannelData on `:9100` and strips the 4-byte header
  (`<channel:2><length:2>`), so `-e data.data` returns only the inner KCP, which
  starts with `0c000000` (conv `0x0000000c`) and *looks* like raw unframed KCP.
  It is not. Use `-e udp.payload` (or `-V` → "TURN ChannelData Message /
  Channel Number") for the true wire bytes. Example app media packet:
  `udp.payload = 6c02 002d 0c00…` → channel `0x6C02`, length 45 = 44-byte KCP
  **plus 1 trailing NUL**, the Meari quirk `TurnClient.send_to_peer`
  reproduces. The app and the integration both use ChannelData here.
- **Record the integration's side** with `python debug.py stream … --capture`
  (a host-side `.pcap`), then diff it against the app's `full.pcap`. The app's
  recording is taken inside the Android device, the integration's on the host.
- **When a wire reading contradicts a known-good baseline, re-check the
  dissector before changing code**, and always baseline the *unmodified*
  integration against the live camera first.
