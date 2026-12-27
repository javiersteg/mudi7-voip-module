# Mudi 7 VoIP

Make and receive cellular calls through a GL.iNet Mudi 7 (GL-E5800) from a SIP softphone. The router runs Asterisk on the LAN and bridges audio to and from the Quectel RG650V modem. Each enabled SIM has its own SIP account. The modem carries one cellular voice session at a time.

![The community VoIP overview showing service status, SIM lines and registrations](docs/screenshots/overview.png)

## Community preview

The community package targets **GL-E5800 stock firmware 4.10.4 release1**. The router's HTTPS panel manages SIM settings, softphone accounts, recent calls, diagnostics and the voice service. Use SIM 1 for the first test. SIM 2 is an explicit opt-in.

**Beta 2** retries a declined modem diagnostic request during audio setup and shows the failure stage in the call log. After a failed call, run `mudi7-voip pcm-report` over SSH to get a summary without phone numbers or raw traces. [Diagnose an outgoing call](docs/TROUBLESHOOTING.md#outgoing-calls-on-the-rg650v).

- [Download the community release](https://github.com/javiersteg/mudi7-voip-module/releases/tag/v0.2.0-beta.2)
- [Installation and first call](docs/INSTALL.md)
- [Illustrated web panel manual](docs/WEB-PANEL.md)
- [Build the native components, installation bundle or firmware image](docs/BUILD.md)
- [Voice architecture](docs/ARCHITECTURE.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Distribution inventory](docs/INVENTORY.md)
- [Validation report](docs/VALIDATION.md)

## License

Mudi 7 VoIP is licensed under the [GNU Affero General Public License v3.0](LICENSE). See [third-party notices](docs/LICENSING.md) for inherited MIT code, the GPL-2.0-only Linux module and Asterisk.
