# Mudi 7 VoIP

Use a SIP softphone to make and receive cellular calls through a GL.iNet Mudi 7 (GL-E5800). The router runs Asterisk on its LAN and bridges both directions of call audio to the Quectel RG650V modem. Each enabled SIM has its own SIP account. The modem handles one cellular voice session at a time.

## Preview release

Start with the [installation guide](docs/INSTALL.md) and the [latest preview](https://github.com/javiersteg/mudi7-voip-module/releases). The standalone bundle installs over the exact stock **GL-E5800 4.10.4 release1** firmware. It generates SIP and AMI credentials locally and gives each account the LAN access needed to register. Use SIM 1 for the first test. SIM 2 is an explicit opt-in.

| Area | Preview coverage |
| --- | --- |
| Firmware | GL-E5800 4.10.4 release1, exact kernel and modem catalogue checks |
| Audio | ARM64 native PCM rate conversion, receive playout and owned DMA driver |
| Cellular voice | Incoming and outgoing SIP calls, caller ID, hangup and bounded call status |
| Softphones | SIP over UDP and G.711 PCMA/PCMU on the trusted LAN |
| Regional profiles | RG650V-EU and RG650V-NA catalogue fixtures verified offline |
| Installation | Archive for stock firmware and a local OTA builder |

The preview has offline tests for SIP, AudioSocket, call control and the regional PCM profiles. See [validation](docs/VALIDATION.md) for the hardware acceptance status.

## Manuals

- [Install and configure the router and a softphone](docs/INSTALL.md)
- [Build the native components, installation bundle or firmware image](docs/BUILD.md)
- [Understand the voice path and SIM ownership](docs/ARCHITECTURE.md)
- [Troubleshoot registration, signaling and audio](docs/TROUBLESHOOTING.md)
- [Source and distribution inventory](docs/INVENTORY.md)

## License

Mudi 7 VoIP is licensed under the [GNU Affero General Public License v3.0](LICENSE). See [third-party notices](docs/LICENSING.md) for the inherited MIT code, the GPL-2.0-only Linux module and Asterisk.
