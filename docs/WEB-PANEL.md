# Mudi 7 VoIP web panel

Manage the community voice service from your browser. The panel runs on the router's trusted LAN at `https://<router-lan-ip>:9443/`. The screenshots show the running panel with sample accounts and call records.

## Sign in

1. Install the community bundle or boot the locally built OTA and follow [the installation guide](INSTALL.md). Run `mudi7-voip panel-init` over SSH after installing the dependencies and building Asterisk.
2. Open the **Panel address** printed in your terminal from a computer connected to the router's LAN. On first use, verify the self-signed certificate's SHA-256 fingerprint against **Certificate SHA-256** in the terminal before trusting it. `mudi7-voip panel-certificate` prints the fingerprint again.
3. Sign in with the generated **Panel password**. The terminal shows that password once. It is separate from the router admin password and the SIP passwords.

If the browser's certificate viewer cannot show the fingerprint, replace `192.0.2.1` with your router's LAN address and run this check from your computer:

```sh
ROUTER=192.0.2.1
openssl s_client -connect "$ROUTER:9443" -showcerts </dev/null 2>/dev/null \
  | openssl x509 -noout -fingerprint -sha256
```

Compare the result before entering credentials. Keep port 9443 on the trusted LAN. The panel's HTTPS certificate protects browser administration. SIP and RTP for the softphone stay on the LAN using the settings below.

## Overview and first start

![Overview with voice service readiness, two SIM lines, registrations and service controls](screenshots/overview.png)

- **Voice service** shows whether Asterisk and the voice controller are starting, stopped or ready. The PCM indicator reflects the router's compatibility checks. Use both echo tests and a live call to verify audio.
- **Enabled SIMs** and **SIP registrations** show the configured lines and the contact count reported by Asterisk. An unavailable count appears as `—`.
- **Cellular lines** maps each SIM to its SIP account and shows the permitted call directions. A single cellular call can occupy the modem at a time.
- **Current call** shows the line, direction, phase, hold state and whether the media path has started when the controller has an active session.
- **Start voice** starts the configured gateway. Save the line settings first on a new installation. **Stop voice** stops it when the lines are idle and disconnects the softphones. **Enable at boot** and **Disable at boot** control startup after a router reboot.
- **Refresh** fetches a current snapshot. The page also refreshes while visible. Use **Sign out** on a shared device.

## SIM lines

![SIM lines screen showing per-line controls and call handling settings](screenshots/sim-lines.png)

SIM 1 uses SIP account `5801`. Switch **Enable SIM 2 voice** on to provision `5802`. A SIM 2 call can interrupt the SIM 1 mobile data path. For each enabled line, **Incoming calls** rings the registered devices for that account and **Outgoing calls** permits cellular dialing through that SIM. You can disable either direction independently.

| Setting | What it controls |
| --- | --- |
| **Country calling code** | Optional digits for incoming national caller IDs. Enter `61` for Australia, without `+`. |
| **National trunk prefix** | Optional prefix removed from national caller IDs before adding the country code. For example, enter `0` in Australia. |
| **Incoming ring time** | SIP ringing time from 5 to 180 seconds. Carrier-side ringing and no-answer routing can end the attempt earlier. |
| **Maximum call duration** | Call limit in seconds, up to 86,400. Use `0` for unlimited. |
| **Cellular audio received by the softphone** | The receive playout reserve. Robust is the default. Lower latency reduces reserve. |
| **Softphone RTP jitter buffer** | Additional Asterisk buffering for RTP arriving from the softphone. Disabled is the default. |

Select **Save settings** to apply the form. If voice is running, the panel verifies that both lines are idle before restarting the gateway. Softphones reconnect afterward. **Discard changes** restores the form values from the latest router snapshot. If another administrator changes the configuration, refresh the form before trying again.

## Softphones

![SIM 1 account details with the registrar, username, UDP port and masked password](screenshots/softphone-account.png)

1. Go to **Softphones** and select **Account details** for the line to use.
2. Add a third-party SIP account in your softphone. Enter the **Registrar**, **Username and auth ID**, and **SIP password** from the dialog. Choose **UDP** on port **5060** and **G.711 PCMA** or **PCMU**. Turn off STUN and ICE for a client on this LAN.
3. Use **Show** to reveal the SIP password or **Copy** to copy it. Close the dialog once configured. Use the `5802` account to select SIM 2 when enabled.
4. Check the registration count on the page. A different account on the same softphone can register against the same router. The account selects the cellular SIM for each call.

Use the displayed router address when configuring Linphone or another standards-based SIP client. Keep SIP passwords within your own devices.

## Call log

**Call log** shows up to 30 recent records with the time, line, direction, number, outcome and duration. Use the **Line** filter to inspect SIM 1 or SIM 2. Times use the browser's local timezone. The gateway retains call summaries in RAM. The list resets when the voice service restarts.

An answered cellular call can still fail before the first audio frame. When the worker reports a failure, the outcome column gives the stage, such as **No valid native timing observed** or **PCM start failed**. Follow the [PCM troubleshooting steps](TROUBLESHOOTING.md#outgoing-calls-on-the-rg650v) before retrying.

## Diagnostics and audio tests

![Diagnostics screen after completing the four router checks](screenshots/diagnostics.png)

1. Select **Run checks** to verify the kernel and audio files, the ARM64 Asterisk image, the control connection and the local PCM socket.
2. From a registered softphone, dial **600** and listen for your voice echoed by Asterisk.
3. Dial **601** to test the PCM round trip through AudioSocket.
4. Make a normal cellular call, then receive one on the SIM's phone number. Confirm audio in both directions and hang up from each end. Repeat on SIM 2 if enabled.

For call failures, record the test step, SIM, direction and which side heard the issue. [Troubleshooting](TROUBLESHOOTING.md) explains how to distinguish registration, PCM and cellular failures.

## Mobile layout

![Overview at a mobile browser width](screenshots/mobile.png)

The navigation sits above the content on narrow screens. Scroll wider tables horizontally to see every column. The panel follows the browser's light or dark preference.

## Panel maintenance

| Action | SSH command |
| --- | --- |
| Print the HTTPS certificate fingerprint | `mudi7-voip panel-certificate` |
| Reset the panel password and invalidate all open panel sessions | `mudi7-voip panel-init --reset-password` |
| Reissue the certificate after a LAN IPv4 change | `mudi7-voip panel-init` |
| Stop the web panel | `mudi7-voip panel-stop` |
| Start the web panel again | `mudi7-voip panel-start` |
| Control panel startup after a reboot | `mudi7-voip panel-enable` or `mudi7-voip panel-disable` |

The panel signs out after 30 minutes without operator activity or eight hours from sign-in. Stopping the web panel only stops the administration listener. Manage the voice service separately from **Overview** or through the SSH commands in the installation guide.
