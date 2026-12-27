# Distribution inventory

| Path | Shipped purpose |
| --- | --- |
| `runtime/call_control.py`, `modem_at.py`, `call_control_client.py` | SIM-specific Asterisk/UBUS call signaling and the local media ownership protocol |
| `runtime/pcm_service.py`, `owned_voice_media.py`, `pcm_framing.py` | Loopback AudioSocket and paced bidirectional PCM |
| `runtime/pcm/` | Regional modem audio selection, bounded callback metadata, GPR graph, timing and native DSP/PCM support |
| `runtime/pcm/kernel/` | Corresponding source and Kbuild file for the GPL audio DMA module |
| `runtime/pcm_rates.py`, `pcm_rx_quality.py` | PCM conversion and RX jitter handling |
| `runtime/call_journal.py`, `cellular_observation.py`, `trace_buffer.py`, `pcm_report.py` | Bounded local evidence and a shareable PCM summary for call troubleshooting |
| `runtime/configure.py`, `runtime/asterisk/`, `asterisk/Dockerfile` | Per-device SIP provisioning, Asterisk config and ARM64 container recipe |
| `runtime/voice_panel.py`, `voice_admin.py`, `runtime/web/` | LAN HTTPS panel, authenticated voice controls and browser UI |
| `router/` | Standalone installer, local management command and separate procd services for voice and the panel |
| `tools/` | Kernel header preparation, ARM64 build, package staging, local OTA generation and release audit |
| `tests/`, `docs/`, `LICENSE`, `LICENSES/`, `VERSION` | Synthetic regressions, manuals, license notices and version |

The installation archive adds four compiled files from this tree: the audio DMA kernel module, a userspace counter reader and the two PCM libraries. Refer to the tagged source for their build inputs. Device credentials, the HTTPS key and route settings are created on the installing router. The included screenshots use demonstration data. GL.iNet firmware, the Quectel baseband, the vendor DIAG library and the Asterisk container are obtained from their respective providers by the installer or builder.
