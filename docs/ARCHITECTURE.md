# Voice architecture

Asterisk terminates SIP on the Mudi's LAN. Linphone or another compatible client sends G.711 RTP to Asterisk. The modem attaches the selected SIM to the carrier's voice network. The router bridges these two call legs.

```text
SIP client <-- SIP/UDP and G.711 RTP --> Asterisk
                                           |
                                AMI + FastAGI control
                                           |
                           Call controller -- stock ubus --> modem voice signaling
                                           |
                     Asterisk AudioSocket <-- loopback PCM
                                           |
                         RX playout + TX/RX PCM rate conversion
                                           |
                      owned DMA buffer and per-call DSP media graph
                                           |
                                 RG650V cellular voice
```

## Signaling and ownership

Outgoing calls are routed to the SIM selected by the authenticated SIP account. Incoming calls originate a local Asterisk channel and ring the contacts registered on the corresponding account. The first client to answer takes the call. The controller checks the live Asterisk channel independently through AMI, authorizes a single per-call AudioSocket UUID and serializes modem signaling. It uses the stock `ubus` AT service with an explicit subscription for call state, dial, answer and hangup.

The controller distinguishes ringing, active, held and disconnected handset states. When the status of a call is ambiguous, it verifies ownership again before hanging up. A change to the data subscription leaves each SIM's telephone number with its carrier and line.

## Media and cleanup

Asterisk's AudioSocket endpoint exchanges 20 ms frames of signed 16-bit mono PCM. The media worker derives the native 8 or 16 kHz rate and clock references from validated modem setup metadata. It allocates a fresh owned audio DMA buffer and uses dedicated read and write slots. The helper kernel module validates the audio heap and controls sharing of that allocation for the life of the graph. The modem continues to handle carrier media.

The worker checks ownership and completion of each DMA slot. Cleanup closes the graph, unmaps the buffer and releases its DMA sharing before returning the pages to the system. An ambiguous cleanup blocks further calls until an ordinary restart. The service keeps short call summaries and aggregate timing counters in RAM, with the credentials in private files on the router.

## Browser administration

The administration service listens on the router's LAN IPv4 interface using HTTPS. It authenticates a per-router panel password, keeps session state in RAM and checks the origin and a session token on writes. It exposes the actions used by the five panel screens. Accounts and secrets are generated on the router and read through an authenticated, explicit request. The Asterisk control channel remains on loopback.

Settings use a revision check and are staged privately before being applied. The web service reserves an idle boundary in the call controller before restarting a running voice service. A failed configuration commit restores the previous settings. Read-only refreshes depend on a visible browser session, with a short cache for SIP registration counts.
