# Troubleshooting

Test SIP registration, local PCM and cellular voice separately. Keep the router and softphone on the same trusted LAN during the first test.

| What you see | Check |
| --- | --- |
| Installer reports an unsupported kernel | Compare the installed stock version and the exact base SHA in [Build](BUILD.md). Use the matching application build for that firmware. |
| Panel refuses TLS or opens at a different address | Run `mudi7-voip panel-init` from SSH and compare the printed LAN address and certificate fingerprint. Test from the router's trusted LAN. |
| Panel password is unavailable | Run `mudi7-voip panel-init --reset-password` over SSH. Store the generated password privately. |
| Settings report that the gateway is busy | End voice calls on both lines and wait for Asterisk to finish starting before saving again. |
| The panel starts but the voice service does not | Select **Run checks** in **Diagnostics** and review the service log. The panel and voice service run independently. |
| `opkg` cannot resolve a dependency | Check time, DNS and reachability of the configured GL.iNet feeds. Compare the feed and kernel version to the stock build. Keep package signature checks enabled. |
| Asterisk image missing | Finish `mudi7-voip build-asterisk`, or import the locally built ARM64 image described in [Build](BUILD.md). |
| SIP account stays unregistered | Check the router LAN address, SIP/UDP port 5060, account name, generated password and whether the client is on a guest network. Disable SIP push integration while testing on LAN. |
| `600` works and `601` fails | Check AudioSocket and the `mudi7-voip` service log. The AudioSocket listener should be bound to `127.0.0.1:9092`. |
| `600` and `601` work, cellular call fails | Check the SIM is unlocked and voice-enabled, carrier registration and IMS/VoLTE where required. Start with SIM 1, then verify the carrier allows voice with that device and plan. |
| Incoming call rings without reaching the SIP client | Verify the correct SIP account is registered and the application can receive calls with the screen locked. Redial while the app is in the foreground to isolate background registration. |
| A SIM 2 call interrupts data | Use a separate LAN or upstream path for administration during the test. The modem has a single cellular voice session. Return data to the primary SIM through the stock router UI. |
| Diagnostic catalogue or callback error | Confirm the stock release and the installed regional modem firmware. Collect the error category and version for the issue report. |
| DMA cleanup was ambiguous | End the call, stop the service if reachable and perform an ordinary router reboot. Wait for radio registration and run `mudi7-voip preflight` again. Keep the module's normal unload and reference checks in place. |

## Local diagnostics

```sh
mudi7-voip preflight
mudi7-voip status
logread -e mudi7-voip
logread -e mudi7-voip-panel
logread -e 'Call controller ready'
docker exec mudi7-voip-asterisk asterisk -rx 'pjsip show registrations'
docker exec mudi7-voip-asterisk asterisk -rx 'pjsip show contacts'
```

Preflight checks the stock identities, module files, Ethernet or Wi-Fi LAN address and call-status response. `pjsip show contacts` shows softphones registered to the router. For audio issues, note whether `600` and `601` worked, SIM slot, call direction, which end heard the problem, and whether hanging up released the other leg.

Runtime audio statistics are under `/tmp/mudi7-voip/sessions/`. Share only redacted excerpts after reviewing caller IDs, UUIDs, addresses and any copied console output. Keep `/etc/mudi7-voip` and your router backups private.

## Testing a carrier or softphone

A voice-enabled subscription and a compatible modem/carrier combination are required independently of SIP registration. For a new carrier, note the GL-E5800 regional model, firmware version, network registration and whether the SIM can make a voice call in a supported handset. Call and echo results from both directions are more useful than a general compatibility claim.
