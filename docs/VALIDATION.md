# Preview validation

This release targets the exact GL-E5800 4.10.4 release1 build. The web panel is included in the standalone bundle and the locally generated OTA.

| Check | Result |
| --- | --- |
| Automated tests | 121 tests passed, including authorization, origin and CSRF checks, credential handling, settings conflicts and restart rollback. |
| Browser workflow | Chrome exercised sign-in, saving line settings, SIP account details, call filtering, diagnostics, mobile layout and sign-out against the real panel served on loopback. |
| Illustrated manual | Five browser captures taken with generated demonstration accounts and sample call records. The SIP password is masked. |
| Target runtime | ARM64 emulation loaded the OpenWrt Python and OpenSSL packages from the stock firmware environment and completed the panel HTTPS login. The installer explicitly installs the required split Python packages. |
| Voice route | The previous community release qualification covered ARM64 Asterisk SIP registration, bidirectional G.711 and AudioSocket echo, and AMI/FastAGI routing with a simulated modem. |
| Build and firmware | The installation and source archives were audited. The local OTA build checked the stock ranges, ext4 consistency and payload and preserved the other vendor archive members. |

## Hardware acceptance

The web workflows use local fixtures and emulation. Installation on a physical Mudi 7, live cellular calls with this release and an OTA boot still require hardware acceptance. Test the installer with SIM 1 before testing a second SIM or upgrading through the local OTA.
