<p align="center">
  <img src="custom_components/dahua_rpc_control/brand/logo@2x.png" alt="Lorex RPC Control" width="384">
</p>

# Lorex RPC Control for Home Assistant

Connect a camera directly to Home Assistant over your local network. Each camera gets its own device, settings and login. Frigate and a Lorex cloud account are optional.

## Before you start

- Have the camera’s IPv4 address or hostname and its local web login ready. Check your router’s connected devices if you need the address.
- Sign in to the **camera’s own web page** first. Use the same username and password in Home Assistant. A recorder’s address or cloud account may lead to a different device.
- Home Assistant must be able to reach the camera over HTTP. Use a trusted local network. The integration uses unencrypted HTTP and RTSP. Keep the camera ports private and protect Home Assistant backups.
- The **E871AB** and **E896AB** have been tested on hardware. **E910AB support is experimental** and based on a compatibility report and simulated tests. Other RPC models need readable spotlight status. Features depend on the settings and media tracks the camera exposes.

## Upgrade to 2.27.0

Update in Marketplace or HACS and restart Home Assistant Core. **Keep your existing camera entry.** Each load checks the active profile, image settings and smart rules. For newly supported models the integration also reads the encoding settings and requests a stream description. No video or audio is played. The description request can briefly reserve a speaker on some cameras.

- Previously basic entries with the original all-off defaults automatically gain detected lighting, scene and talk features. Existing camera and light IDs stay the same. Review automations targeting Camera light because On can now select Manual White and Colour. Disable **White light and brightness** to keep spotlight-only behavior.
- Open **Configure → Camera features** to adjust available options. A compatible speaker track enables the warning player. Siren control remains opt-in on the E910AB and has not been verified on that model.
- If controls are missing, close other camera sessions, check account permissions and reload the entry while the camera is idle. Use **Configure → Compatibility report** to share recognized capabilities. Automatic illumination can show unknown on uncalibrated models.
- White brightness requires a single unambiguous NearLight, MiddleLight or FarLight channel. IR dimming supports one channel or two matching levels. Conflicting brightness values are never merged.

## Manual installation

Back up Home Assistant. Download and extract the source archive. Copy only the `custom_components/dahua_rpc_control` directory into Home Assistant’s `config/custom_components/` folder. If upgrading from v1, back up the old folder and replace it completely to avoid stale platform files. Migration from v1 has not been verified. Check that `custom_components/dahua_rpc_control/manifest.json` sits directly under that directory, with only one `custom_components` folder. Restart Home Assistant Core once.

## Connect your first camera

1. Open **Settings → Devices & services → Add integration** and search for **Lorex RPC Control**.
2. Enter the camera address, username and password. Examples include `192.168.1.20` and `porch.local:8080`. Setup reads camera identity, status and available image settings. It sends no light, microphone, warning or siren commands.
3. Check the model and address. Choose a distinct name such as **Front door**. This name appears on the device and helps identify its entities.
4. Choose features and submit. Assign an area if prompted. Open the device and check **Live view** or a sensor to verify the connection. A preview verifies image access only.

For each additional camera, open **Lorex RPC Control** under **Devices & services** and choose **Add entry**. Each camera can use different credentials and settings.

## Choose features

| Setting | What it does |
| --- | --- |
| White light and brightness | Adds a dimmer, fill settings and lighting presets. With this off, Camera light operates the deterrence spotlight only. |
| Scene and image controls | Adds scene selection, Day/Night image, IR settings and Smart delay. Some controls become available only in their matching mode. |
| Lower-resolution stream | Uses the camera’s secondary stream to reduce bandwidth. The default is the main stream. |
| Enhanced Two-Way Talk | Enabled by default when compatible talk support is detected. Keeps the camera speaker free while you watch. Follow the steps below to enable the microphone. |
| Siren and duration | Adds the siren and its duration control. Off by default. Review existing automations that target all sirens before enabling it. |

Setup offers only features detected for this camera. Video, warning playback and rule sensors depend on the model, camera configuration and network access. Setup does not test playback.

## Set up Enhanced Two-Way Talk

Setup checks Home Assistant Labs when the camera options open and checks again at completion if you selected talk. If Two-way audio is already enabled, skip step 1. If the status is unavailable, check manually. Setup never changes the global switch.

1. In Home Assistant, go to **Settings → System → Labs** and enable **Two-way audio**.
2. Open **Live view** in the updated Home Assistant app or a browser using HTTPS. Wait for WebRTC to connect.
3. Select **Start talking** and allow microphone access. Select **Stop talking** when finished.

If the button is missing, check that Home Assistant’s built-in go2rtc provider is available. [Two-way audio help](https://www.home-assistant.io/integrations/camera/#two-way-audio)

The camera option and the system-wide Labs feature are separate. Enabling the camera option alone leaves your microphone off. Existing cameras keep their current settings. To change one, open **Configure** for that camera.

- **Video works but talk is unavailable.** Talk needs WebRTC. HLS only supports viewing. Use Home Assistant’s built-in go2rtc provider or one that can reach Core’s loopback address in the same network namespace.
- **The browser blocks the microphone.** Open Home Assistant over HTTPS and allow microphone access. For local HTTP connections use the Home Assistant app on Android 2026.12.1 or later, or iPhone/iPad 2026.10.3 or later.
- **The camera is silent.** Check the app’s microphone permission, close other talk sessions and stop any warning playback before trying again.

## Change a camera later

Open its integration entry. **Configure → Camera features** changes features and the estimated brightness used for automatic illumination. Saving reloads that camera. **Reconfigure** updates the address or credentials while verifying the camera identity. Use a new entry for a replacement camera.

Existing installations keep their settings. Previous per-entry text files remain fallbacks until you save explicit options. New installations need no text files.

## Share a camera compatibility report

Available from v2.26.4, including basic spotlight entries. Update the integration, restart Core and keep your existing camera entry.

1. Open **Settings → Devices & services → Lorex RPC Control**. Select **Configure** (gear) beside the camera.
2. Choose **Compatibility report**. Optionally enable **Check video and two-way audio tracks** when the camera is idle. An RTSP description request can briefly reserve the speaker on some cameras.
3. Submit and copy just the JSON in **Copy report**. Paste it into a plain text file named `compatibility.json` to share a file. Close the dialog. No automatic upload or options change occurs.

The check uses the existing camera login for local reads. It never starts a stream or tests lights, audio playback or sirens. It lists recognized settings across profiles, brightness channel layouts, rule categories and media formats. It excludes raw responses, addresses, identifiers, credentials, rule names, coordinates, schedules and recordings. Unknown models appear as `other`. Share only the JSON, without screenshots, system diagnostics or logs.

A speaker output suggests a possible control. Siren operation is untested. An advertised audio track cannot confirm working talk. Empty lists indicate no recognized values and `unavailable` indicates missing or unreadable data. This check does not enable extra controls.

## Troubleshooting

| What you see | What to check |
| --- | --- |
| Cannot connect | Check the direct camera address and HTTP port from the Home Assistant network. Remove URL paths. HTTPS-only devices are unsupported. |
| Login rejected | Confirm that the credentials work on the camera's local web page. |
| Already connected | Find the existing entry. A new IP address for the same camera is a reason to use Reconfigure. |
| Different camera | Check whether your router reassigned the address. The existing entry is left unchanged. |
| Preview but no live video | Check RTSP port 554, your client’s video codec support and the secondary stream option. |
| No smart sensors | Enable a supported analytics rule on the camera, then reload its entry. |
