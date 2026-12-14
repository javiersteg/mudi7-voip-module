# Preview validation

This release targets the exact GL-E5800 4.10.4 release1 build. The check results below apply to the community package at this tag.

| Check | Result |
| --- | --- |
| Offline tests | 114 passing tests for call ownership, signaling, SIP policy, setup, metadata and PCM scheduling |
| Asterisk 22.9.0 ARM64 | Started under emulation with both SIP accounts and loopback AMI. A local SIP client registered using digest authentication. G.711 audio made a round trip through extension `601` and AudioSocket. |
| Outgoing dialplan | An authenticated local SIP call went through the live Asterisk AMI and FastAGI checks and selected the expected SIM using a simulated modem. |
| Native build | Module and three ARM64 libraries built from the tagged source and a fresh header preparation. The module architecture, vermagic, imports, and code/data sections were checked against the qualified stock ABI. |
| ARM64 PCM | Both rate-conversion directions, RX playout and short-loss repair, and the counter reader ran under emulation. |
| EU and NA modem profiles | Both shipped catalogue fingerprints checked against the regional images in the stock ZIP. Fixtures verify modem timing data selection and both SIM route identities. |
| Local OTA build | Stock block ranges, ext4 consistency, installed file hashes and modes, and unchanged vendor archive members verified. |
| Publication | Source index and installation archive checked against explicit inventories and scanned for sensitive contents. |

## Hardware acceptance

The release has not been installed or flashed on a physical test router. Live bidirectional calls on these exact community files, a normal reboot with the service enabled, and an OTA boot still require hardware acceptance. Test the bundle and both call directions on SIM 1 first. Test the second SIM and simultaneous cellular data using your own plan and carrier before relying on them.
