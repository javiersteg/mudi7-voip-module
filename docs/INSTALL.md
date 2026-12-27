# Installation and first call

## Requirements

- GL.iNet Mudi 7, model GL-E5800, running the exact 4.10.4 release1 build in the [build guide](BUILD.md).
- A voice-enabled physical SIM in slot 1, unlocked through the router's SIM settings. Its carrier must allow voice on the modem. Check that the selected line has usable service and, where required, registered IMS/VoLTE.
- Root SSH from the trusted LAN, stable power, access to the configured router package feeds and space for the stock Python packages, Docker and an Asterisk container image.
- A web browser and a SIP softphone on the same trusted LAN. Linphone can register as a third-party SIP client.

Use the standalone installation on stock firmware for the first trial. Export your settings from the vendor panel before installing or upgrading. If you already run a different voice stack, use a separate stock test device or migrate its settings separately.

## Install on stock firmware

Download the installation archive and `SHA256SUMS` from [the release](https://github.com/javiersteg/mudi7-voip-module/releases/tag/v0.2.0-beta.2). Use the file ending in `-e5800-4.10.4.tar.gz` for installation. Replace the documentation address below with your router's LAN IPv4 address.

```sh
ROUTER=192.0.2.1
BUNDLE=mudi7-voip-v0.2.0-beta.2-e5800-4.10.4.tar.gz
grep -F "  $BUNDLE" SHA256SUMS | sha256sum -c - || exit 1
scp -O "$BUNDLE" "root@$ROUTER:/tmp/mudi7-voip-bundle.tar.gz"
ssh "root@$ROUTER"
```

Extract the bundle into a private directory on the router.

```sh
umask 077
work=$(mktemp -d /tmp/mudi7-voip-install.XXXXXX)
tar -xzf /tmp/mudi7-voip-bundle.tar.gz -C "$work"
```

**Already running a community beta?** Keep this SSH session open and go directly to [the upgrade instructions](#upgrade-from-the-previous-community-beta). For a first installation, continue below.

```sh
sh "$work/mudi7-voip/install.sh" &&
mudi7-voip dependencies &&
mudi7-voip build-asterisk &&
mudi7-voip panel-init
```

Open the printed HTTPS panel address. Verify its certificate fingerprint and sign in with the generated panel password. Save the SIM settings under **SIM lines** and select **Start voice** in **Overview**. Once the service is ready, open **Softphones** to get the registrar and credentials. See [the illustrated web panel manual](WEB-PANEL.md).

## Upgrade from the previous community beta

The upgrade supports v0.1.0-beta.1 and v0.2.0-beta.1. Keep the existing Asterisk image and SIP settings. Wait until both lines are idle. If diagnosing a failed beta 1 call, [save the PCM summary](TROUBLESHOOTING.md#outgoing-calls-on-the-rg650v) first. Use the same session in which you extracted the new archive.

```sh
mudi7-voip stop
if [ -x /etc/init.d/mudi7-voip-panel ]; then mudi7-voip panel-stop; fi
sh "$work/mudi7-voip/install.sh" --upgrade &&
mudi7-voip dependencies &&
mudi7-voip panel-init
```

If the installer asks you to wait for shutdown, let both services stop and rerun the upgrade command. After a successful upgrade, open the panel and select **Start voice**. A panel password is generated the first time you initialise the panel. Store it privately and separate from the SIP passwords.

## Test your first calls

1. Register the softphone from **Softphones**. Use `5801` for SIM 1 or the `5802` account for enabled SIM 2.
2. Dial `600` and speak for a few seconds. Asterisk should echo your voice locally.
3. Dial `601` to test the local PCM handoff between Asterisk and the gateway.
4. Call a second phone with the user's consent. Check audio in both directions and hang up at either end.
5. From that phone, call the SIM's number. Check ringing, pickup, audio both ways and hangup.
6. Enable automatic voice startup from **Overview** after the tests pass.

## SSH operation

Run `mudi7-voip setup`, `mudi7-voip preflight` and `mudi7-voip start` in that order to set up a first line over SSH. `mudi7-voip status` shows readiness and `mudi7-voip credentials` prints the per-SIM settings. Keep the output private. The router stores the credentials under `/etc/mudi7-voip` in root-only files.

When idle, stop the voice service before using `mudi7-voip setup --enable-sim2`. Add `--country-code` and `--trunk-prefix` to set the national caller-ID rules. The panel provides the full set of call-direction and audio controls. Use `mudi7-voip enable` to start voice at boot, and `mudi7-voip stop` and `mudi7-voip disable` to take it offline.

SIP uses UDP on port 5060 and RTP uses ports 18000–18031, scoped to the trusted LAN. AMI, FastAGI and AudioSocket use loopback. Keep the router's WAN firewall policy in place and keep the panel and telephony ports off the WAN.

## Local OTA and recovery

The [build guide](BUILD.md) describes the local OTA. After a successful first boot on a test device, follow the commands from `mudi7-voip dependencies` onward. Preserve your stock firmware and a settings backup for the normal vendor recovery procedure. [GL-E5800 user guide](https://docs.gl-inet.com/router/en/4/user_guide/gl-e5800/)
