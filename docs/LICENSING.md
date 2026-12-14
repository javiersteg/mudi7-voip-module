# Licensing and source

- The community application, scripts, configuration and manuals are available under the [GNU Affero General Public License version 3](../LICENSE) (`AGPL-3.0-only`).
- Portions of the gateway and PCM arithmetic originate in code under the [MIT License](../LICENSES/MIT.txt), copyright 2026 Mudi Gateway contributors. The original permission notice applies to those portions.
- The standalone Linux audio DMA module in `runtime/pcm/kernel/` is [GPL-2.0-only](../LICENSES/GPL-2.0-only.txt), as indicated by its SPDX headers. The compilation recipe, kernel header preparation and corresponding module source are in the same tag as the downloadable build.
- [Asterisk](https://docs.asterisk.org/About-the-Project/License-Information/) runs as a separate process and communicates through AMI, FastAGI and AudioSocket. The Dockerfile fetches it from Alpine so the upstream package's license terms and source remain available through [Alpine's package recipes](https://gitlab.alpinelinux.org/alpine/aports/-/tree/3.24-stable/main/asterisk).

The installation bundle includes `SOURCE.txt` with the corresponding Git tag. Stack components supplied by GL.iNet and Quectel come from the user's stock installation or local input firmware and retain their original terms.
