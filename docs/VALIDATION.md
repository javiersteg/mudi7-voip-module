# Beta 2 validation

This release targets the exact GL-E5800 4.10.4 release1 build. The web panel is included in the standalone bundle and the locally generated OTA.

| Check | Result |
| --- | --- |
| Automated tests | 134 tests passed, including 13 new checks for PCM setup, AudioSocket, call history and diagnostic output. |
| Modem setup | A simulated call recovered after a declined diagnostic request, observed a codec change at answer, prepared and started the graph once, and completed TX and RX transfers. Tests also cover repeated refusals, interrupted setup, unsupported codecs and missing timing. |
| Diagnostic reader | Tests cover beta 1 reports, sensitive fields, incomplete sessions and symbolic links. The reader only emits fixed categories, counters and flags. |
| Upgrade rehearsal | A temporary filesystem with simulated service state exercised the beta 1 to beta 2 install transaction. It retained sample account and panel files, refused an active service and rejected an altered bundle. Physical board checks remain untested. |
| Browser workflow | Chrome exercised sign-in, saving line settings, SIP account details, call filtering, diagnostics, mobile layout and sign-out against the real panel served on loopback. |
| Illustrated manual | Five browser captures taken with generated demonstration accounts and sample call records. The SIP password is masked. |
| ARM64 components | Rebuilt the kernel driver and three userspace libraries. Their executable code sections match beta 1. ARM64 emulation loaded the libraries and exercised 8/16 kHz conversion, RX rendering, concealment and the userspace timer. The kernel driver was checked offline. |
| Previous panel qualification | Beta 1 completed HTTPS login with OpenWrt Python and OpenSSL packages under ARM64 emulation. |
| Voice route | The previous community release qualification covered ARM64 Asterisk SIP registration, bidirectional G.711 and AudioSocket echo, and AMI/FastAGI routing with a simulated modem. |
| Build and firmware | The installation and source archives were audited. The local OTA build checked the stock ranges, ext4 consistency and payload and preserved the other vendor archive members. |

## Hardware acceptance

The web workflows use local fixtures and emulation. Installation on a physical Mudi 7, live cellular calls with this release and an OTA boot still require hardware acceptance. Test the installer with SIM 1 before testing a second SIM or upgrading through the local OTA.

The cause of the [Globe PH report](https://github.com/javiersteg/mudi7-voip-module/issues/1) remains unconfirmed. Follow the [outgoing call checks](TROUBLESHOOTING.md#outgoing-calls-on-the-rg650v) to distinguish a call setup failure from a modem audio failure. A passing echo check alone cannot establish carrier compatibility.
