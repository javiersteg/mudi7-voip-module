# Build the installation archive and OTA locally

Use a Linux build host with Python 3.12 or newer, ARM64 GCC and GNU binutils, `make`, `kmod`, LLVM/Clang, `curl`, `patch` and `e2fsprogs`. Kernel header preparation also uses `flex`, `bison`, `bc` and ELF development headers. Put kernel work in a path free of spaces and colons. The router runtime uses Python 3.11.

## Obtain the stock base

Download the GL-E5800 4.10.4 `release1` ZIP from [GL.iNet's firmware server](https://fw.gl-inet.com/firmware/e5800/release/e5800-4.10.4_release1-1109-1124-1795508127.zip). Verify the file's SHA-256 before building.

```text
72ff7c4a509d2b874841e48b43f151bcc714a320f845e810e6e4948ef01b4ef6  e5800-4.10.4_release1-1109-1124-1795508127.zip
```

The base contains firmware for both RG650V regional variants supported by this preview. The loader identifies the installed kernel and the modem's own audio catalogue. Choose the stock image designated for your GL-E5800 by the manufacturer.

## Compile the driver and native helpers

Use a prepared GL-E5800 kernel build with `Module.symvers` when available. Run from the repository root with LLVM 18.1.3 and the ARM64 cross compiler on `PATH`. `--llvm` accepts Kbuild's `LLVM` selector.

```sh
STOCK=/path/to/e5800-4.10.4_release1-1109-1124-1795508127.zip
KERNEL_BUILD=/path/to/prepared-e5800-kernel
mkdir -p build
python3 tools/build_native.py --stock-firmware "$STOCK" \
  --kernel-build "$KERNEL_BUILD" --output build/native
```

### Header-only reconstruction

The published driver was rebuilt with ARM64 headers prepared from [Android common commit 8713724](https://android.googlesource.com/kernel/common/+/8713724d30812e48201522f58806de9f4fb64178/), the three incremental Linux stable patches below and the stock config recovered locally from the downloaded firmware. The pinned Android archive has some of the stable changes already. The script handles the expected partial patch results and prepares headers only. Use this environment to reproduce the standalone module and use the stock kernel on the router.

```sh
WORK=$(mktemp -d /tmp/mudi7-headers.XXXXXX)
mkdir "$WORK/patches"
curl -fL 'https://android.googlesource.com/kernel/common/+archive/8713724d30812e48201522f58806de9f4fb64178.tar.gz' \
  -o "$WORK/android-common.tar.gz"
for patch in patch-5.15.167-168.xz patch-5.15.168-169.xz patch-5.15.169-170.xz; do
  curl -fL "https://cdn.kernel.org/pub/linux/kernel/v5.x/incr/$patch" -o "$WORK/patches/$patch"
done
python3 tools/prepare_headers.py --stock-firmware "$STOCK" \
  --android-archive "$WORK/android-common.tar.gz" --patches "$WORK/patches" \
  --output "$WORK/headers"
python3 tools/build_native.py --stock-firmware "$STOCK" \
  --kernel-build "$WORK/headers/build" --reconstructed-headers --output build/native
```

The header-only build emits `modpost` warnings because it lacks the full kernel symbol table. The build tool checks module architecture, version magic and the exact import set. The router checks the running stock kernel identity before loading the module. Use a regular module load and keep all stock signature and module checks enabled.

## Package and build firmware

```sh
python3 tools/package.py --native build/native \
  --output build/mudi7-voip-v0.2.0-beta.2-e5800-4.10.4.tar.gz
python3 tools/build_ota.py --base "$STOCK" --native build/native \
  --output build/gl-e5800-4.10.4-mudi7-voip-v0.2.0-beta.2.ota.zip
```

The archive contains the community VoIP runtime, web panel, illustrated manuals, scripts and rebuilt native components. The local OTA builder reconstructs the vendor ext4 system image, checks the original updater ranges, adds the same payload and runs `e2fsck`. The resulting updater verifies the rebuilt system. Boot, baseband and all other vendor ZIP members retain their original bytes.

Use a separate test router for a first OTA flash. The standalone bundle is the preferred installation path for this preview. Only use the vendor's ordinary local upgrade workflow and stop if it rejects the image. After a successful boot, follow [installation and first call](INSTALL.md) from dependency setup onward. Keep the stock OTA available for recovery.

To build the Asterisk image on a separate ARM64-capable Docker host, use `docker buildx build --platform linux/arm64 --load -t mudi7-voip-asterisk:22 asterisk`. Transfer your locally built image with `docker save` and `docker load`, then continue with `mudi7-voip panel-init` on the router.

## Run the offline suite

```sh
PYTHONPATH=runtime:runtime/pcm python3 -m unittest discover -s tests
```

The socket tests require local loopback and Unix socket pairs. They use deterministic call fixtures and work without a modem or live phone calls.

## Verify the browser and reproduce the screenshots

The browser smoke test starts a loopback-only HTTPS fixture with sample calls, SIM settings and credentials. It drives the production UI through sign-in, line settings, SIP account details, call filtering, diagnostics, mobile layout and sign-out. Use Node.js with the `ws` package, OpenSSL and a current Chromium browser. Set `CHROME_BIN` if Chrome has a different executable name.

```sh
node tests/browser_panel.cjs docs/screenshots
```

Run `node tests/browser_panel.cjs` to exercise the same workflow without writing image files. The screenshots display demonstration data and come from the panel itself.
