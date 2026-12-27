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

## Outgoing calls on the RG650V

1. Run `mudi7-voip preflight` and note whether it passes. Confirm the exact router firmware build and the modem variant. This preview targets GL-E5800 4.10.4 release1.
2. With the same SIP account, dial **600** for the Asterisk echo, then **601** for the AudioSocket echo. Neither test dials a cellular number. If either fails, fix that step first.
3. If both pass, make one ordinary call to a willing recipient. Note whether their phone rings, whether they answer and how long it takes to disconnect. End the call and allow cleanup to finish. Run the report before another call or reboot.

```sh
mudi7-voip pcm-report
```

**Still on v0.2.0-beta.1?** Download [pcm_report.py](https://github.com/javiersteg/mudi7-voip-module/releases/download/v0.2.0-beta.2/pcm_report.py) and [SHA256SUMS](https://github.com/javiersteg/mudi7-voip-module/releases/download/v0.2.0-beta.2/SHA256SUMS) on your computer. Review the reader and replace the example address with the router's LAN address.

```sh
ROUTER=192.0.2.1
grep -F '  pcm_report.py' SHA256SUMS | sha256sum -c - || exit 1
scp -O pcm_report.py "root@$ROUTER:/tmp/pcm_report.py"
ssh "root@$ROUTER" 'python3 -I -B /tmp/pcm_report.py'
```

Both versions of the reader inspect the newest session in RAM. They do not configure the modem, make a call, upload data or require a service restart. Confirm the report belongs to your attempt. A failure before session creation can leave the previous report as the newest one.

| Report | Interpretation and next step |
| --- | --- |
| `no-session`, `incomplete` or `unavailable` | Check the voice service and preflight. If cleanup is still running, wait and rerun the reader. A missing worker report leaves the audio stage unknown. |
| `call-setup` or `dial-not-acknowledged` | The gateway could not complete its cellular setup checks or confirm dialing. Check SIM selection, outgoing voice service and the number format. Verify the line has cleared before redialing. |
| `await-answer` | The worker did not observe active voice. Check whether the recipient actually answered and whether the SIP client stayed connected. |
| `diag-drain` or `native-timeout-with-drain-error` | The modem declined a diagnostic flush or the flush failed. The old worker stopped requesting data after one error. The updated worker allows two extra refusals before giving up on the two mandatory successful flushes. Dialing is never retried. |
| `missing-codec`, `unsupported-codec`, `missing-timing` or `native-setup` | The modem must report AMR-NB or AMR-WB and valid 20 ms timing. Keep the catalogue and timing checks enabled. Report the profile, codec and timing flags. |
| `prepare`, `start` or `stream` | Check which of `prepared` and `started` were observed and whether TX and RX completions advanced. Completions alone cannot establish what a person heard. |
| `cleanup_confirmed: false` | Follow the ambiguous DMA cleanup instructions above. Leave the safety marker in place. |

On beta.1 a health check can produce `AudioSocket disconnected` by connecting and closing before sending a UUID. Asterisk can also log a channel read failure when a call ends. Compare the order of events with the report. IMS registration and the LTE anchor band alone do not identify the negotiated voice codec.

Review and share only the summary, echo results, firmware build, variant and timings. Missing counters appear as `null`. Keep raw session files, subscriber numbers, SIP traces, `/etc/mudi7-voip` and router backups private.

## Testing a carrier or softphone

A voice-enabled subscription and a compatible modem/carrier combination are required independently of SIP registration. For a new carrier, note the GL-E5800 regional model, firmware version, network registration and whether the SIM can make a voice call in a supported handset. Call and echo results from both directions are more useful than a general compatibility claim.
