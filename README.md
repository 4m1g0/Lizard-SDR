# Lizard SDR (web)

Multi-application web SDR for RTL-SDR dongles, HackRF One / Pro and ADALM-Pluto. A Python server and a browser (which can be on another machine):
the top menu switches between applications and only one of them uses the dongle at a time. Besides FM it
includes LoRa, a spectrum analyzer, ADS-B, APRS and 433 MHz sensor decoding.

![A LoRaWAN packet: its place in the spectrum, its chirps with the value of each symbol, and what it says](docs/img/lora-packet.png)

* **FM**: listen to stations (WFM, NFM and AM) with a spectrum and waterfall like SDR#/SDR++, click or wheel tuning,
  markers and audio streamed to the browser over the network.
* **LoRa**: development tool for LoRa/LoRaWAN: detects chirps and packets, estimates SF and bandwidth, shows the
  demodulated symbols, lists packets with metrics and can record IQ (see the LoRa section).
* **For AI assistants**: an MCP server lets Claude and others tune, wait for frames and measure, to test a device end to end over the air (see below).
* More applications in the future: each one implements `websdr.apps.base.SdrApp` (contract in `docs/websdr-spec.md`).

```bash
python3 -m venv .venv && .venv/bin/pip install -e .      # installs all Python dependencies
.venv/bin/websdr                       # with the dongle connected (needs rtl_tcp): http://localhost:8080/
.venv/bin/websdr --demo                # synthetic signals: try it without a radio
.venv/bin/websdr --host 0.0.0.0        # remote access: generates a token and prints it in the URL
# options: --port 8080  --token T  -d N (dongle index)  --open-app fm|lora|sweep|adsb|aprs|ism|scanner|sat|tx|ais|dmr|sonde|antennas
```

## Testing devices with an AI assistant (MCP)
While Claude Code programs a LoRa node or a 433 MHz sensor, it can flash it and check with Lizard SDR what the device really sends: it tunes the receiver, waits
for a frame that matches what it expects, and gets the payload, CRC, SNR and frequency error, or a hint of why nothing came. Start `websdr` and register it once
(the **🤖** button gives the exact command):

```bash
claude mcp add --scope user websdr -- /path/to/Lizard-SDR/.venv/bin/websdr mcp
```

Tools for LoRa / LoRaWAN / Meshtastic, 433 sensors and unknown OOK / FSK, the spectrum, APRS, AIS, ADS-B, DMR and radiosondes. It cannot transmit, and it does not take a
receiver from another application without permission. Details: `docs/mcp.md`.

## What you need

| Need | What to do |
|---|---|
| Python >= 3.10 | `python3 -m venv .venv && .venv/bin/pip install -e .` installs everything Python needs from PyPI: numpy, scipy, aiohttp and, for the PMR Scanner's Whisper, `ctranslate2` and `tokenizers`. |
| The RTL-SDR tools (`rtl_tcp`, `rtl_sdr`, `rtl_test`) | **The only manual step**, and only with a real dongle: install your distribution's `rtl-sdr` package (e.g. `sudo apt install rtl-sdr`, `sudo dnf install rtl-sdr`) and, on Linux, make sure the kernel DVB driver does not grab the dongle (`rtl-sdr` ships the blacklist/udev rules in most distributions). Not needed for `--demo`. |
| HackRF One / Pro or ADALM-Pluto tools | Only if you use one of those radios: `hackrf` (`hackrf_info`, `hackrf_transfer`; the Pro needs a 2025 or later release) and/or `libiio-utils` (`iio_info`, `iio_attr`, `iio_readdev`). They are found and listed automatically; see `docs/radios.md`. |
| DMR voice | Nothing: the bundled `mbelib` is compiled by itself the first time. If the computer has no C compiler (`gcc`, `clang`, `zig`), one is installed inside the Python environment with pip (`ziglang`, ~100 MB). Without a network the signalling is still decoded. |
| Less CPU (small computers) | Optional: with a C compiler (`gcc`, `clang`, `zig`) already installed, the heaviest loops are compiled by themselves the first time; without one the Python code does the same work. Together with `--max-rate`, see `docs/small-computers.md`. `WEBSDR_NATIVE=0` turns the C off. |

Everything else happens by itself the first time you use it, and always degrades gracefully offline: the Whisper model
(default `small`, ~480 MB, with a progress bar), satellite orbital data (CelesTrak, cached) and the OpenStreetMap map tiles
(the maps fall back to a lat/lon grid without network). Nothing is downloaded at startup; the only automatic install is a one-time `pip install` of `ctranslate2`/`tokenizers` if they are missing when you first enable transcription (`WEBSDR_STT_OFFLINE=1` forbids it; `WEBSDR_OFFLINE=1` forbids the downloads of the voice codecs).

FM uses `rtl_tcp` (with seamless tuning); when you switch application the previous one releases the dongle. With a `--host` other than loopback,
access requires a token (`?token=...`, which is then kept in a cookie).

---

## FM radio: RDS (`/fm/`)
In WFM (channel width ≥ ~125 kHz) RDS is decoded automatically: station name (PS), Radio Text, PI, programme type, TP/TA and time. It is shown on the station card and used to name favourites.
- **USB / LSB** next to WFM / NFM / AM: phase-method single-sideband demodulation (default 2.4 kHz), 100 Hz / 10 Hz steps and a kHz readout with 1 Hz digits.
- **Rewind**: the tab keeps the IQ of the last N minutes of the captured span (default 5, set in *Hardware → Rewind buffer*; memory-mapped sparse file in `~/.cache/websdr/fm/`, deleted on exit; RAM for small sizes) and its spectrogram. Scroll or drag the waterfall back in time (time axis with clock time and `-mm:ss`), click a past signal to tune and hear it as it was (play / pause / ±10 s / loop), press **Go live** to return. Select a time range (drag, *Last 10 s/30 s/1 min*, *Here → now*) and **Save** the raw cu8 + `.json`, the channel IQ (complex float32 / cs16 + `.json`, or a 2-channel WAV) or the demodulated WAV. Details and limits: `docs/fm.md`. Try it: `websdr --demo --open-app fm`.

## Spectrum analyzer (`/sweep/`)
Sweeps the chosen range (up to 24–1766 MHz) by retuning the dongle as fast as possible. It shows the spectrum, a waterfall of sweeps and an activity map, and lists the detected signals (with CSV export and a "Listen in FM" button). Indicative performance: ~4 sweeps/s over 20 MHz, ~20 s per sweep over the full range.

## Scanner (`/scanner/`)
Scans channel lists (PMR446 by default; quick-scan chips for LPD433, CB, marine VHF, airband AM, amateur 2 m / 70 cm, FRS, ... that you switch on with one click and combine, plus your own ranges and channels in NFM / AM / WFM / USB / LSB) or sweeps a range, stops on every transmission, records it as a WAV and transcribes it with a **local** OpenAI Whisper model into a searchable SQLite log (time, frequency, mode, duration, SNR, transcript; CSV/JSON export, retention limits). With several receivers one keeps scanning while the others follow calls. 
- Transcription needs nothing extra: `pip install -e .` brings the two small dependencies (`ctranslate2`, `tokenizers`), a missing one repairs itself, and the Whisper model (default `small`, selectable up to `medium`) downloads itself on first use with a progress bar; everything else is offline. Details, limits and a legal note: `docs/scanner.md`. Listening to and recording radio traffic is regulated: comply with local law.

## Several receivers at once
With several dongles, `websdr` manages a *pool*: each app requests a receiver and the platform allocates them (`--devices 0,1` to choose, `--demo-devices 3` to test without hardware).
- Several apps can run at the same time, each on its own dongle, and be seen together in a **split view** (2 or 4 panes) with mute, solo and left / right ear for each one; the ⋮ menu on each tab chooses the receiver or opens a second copy.
- On a phone the bar shows the current application and an **All** button with every one of them, one at a time on screen; everything done with the wheel on the desktop can be done by touch (on the FM spectrum a sideways drag tunes and a vertical swipe scrolls the page).
- The receivers panel gives each radio a name, its ppm correction and the range of its antenna, which the automatic choice takes into account. A ⚡ switch turns on the **bias tee** of an RTL-SDR, to power an LNA through the cable. An app can be **protected** so that no other takes its receiver. Everything is remembered by serial number. Details and API: `docs/receivers.md`.
- **Several apps on one receiver**: when one tuning covers them all they share it (for example APRS while you listen to the 2 m band) instead of taking it from each other. `--no-share` turns it off.
- **A wider band**: FM joins 2, 3 or 4 free receivers into 4, 6 or 8 MHz of spectrum.
- **Receivers on other computers**: `--remote host:port` or *＋ Remote* in the panel for `rtl_tcp`, and any radio that SoapySDR / SoapyRemote knows.
- **Analyzer:** splits the sweep across the free receivers (≈N× faster) and releases them if another app needs them; if the range fits within the receivers combined it switches to continuous mode (no sweeping); a free receiver can listen to a signal of your choice while the sweep continues.
- Many dongles share the serial number `00000001`: the order may change when you replug them (the panel warns about this).

## Speech recognition
The **🗣️** button sets the language, the model and the usual words with which Whisper writes down what is said, and the disk space for recordings. It is one setting for the scanner and DMR, and everything is done on this computer. Choosing the language instead of detecting it helps a lot with short calls.

## Telegram
The **✈** button sends every transcribed transmission (scanner, DMR) to a Telegram channel of yours: a voice message with its text. Off until you give it a bot and a channel; see `docs/telegram.md`.

## What is sent to the Internet
Nothing of what is received, unless you switch it on: Telegram (above), SondeHub and APRS-IS. Showing the sondes or stations of others sends the area around the receiver, rounded to half
a degree (SondeHub) or a tenth (APRS-IS). Sharing publishes what the radio receives under the name or callsign you write, and the position only with a switch of its own (to 0.01° in APRS-IS,
exact in SondeHub). Demo signals are never sent. Both were tested only against simulated services, and **sharing with SondeHub does not work yet**: it has to admit this application first.

## AIS (`/ais/`), DMR (`/dmr/`), radiosondes (`/sonde/`) and antennas (`/antennas/`)
- **AIS**: ships on a map from the two marine channels at once (`docs/ais.md`).
- **DMR**: calls of both time slots, talkers, text messages and control signalling; voice through the bundled `mbelib`, compiled by itself the first time. Clear calls are recorded on this computer to play them again: 30 minutes by default, and it can be switched off (`docs/dmr.md`).
- **Radiosondes**: position, height and weather data of the balloons on 400-406 MHz. Past flights are kept, and the sondes others receive can be shown from [SondeHub](https://sondehub.org) (`docs/radiosondes.md`).
- **Antennas**: dimensions, impedance, SWR and pattern of the usual designs for a frequency, cable losses, which antenna each receiver has, and a guided **field test** that measures the pattern and gain of real antennas with a known transmitter and compares them (`docs/antennas.md`).

## ADS-B (`/adsb/`), APRS (`/aprs/`) and 433 sensors (`/ism/`)
- **ADS-B** (1090 MHz, 2 MS/s): aircraft on a map with trails, range rings and a polar range plot; squawk 7500/7600/7700 alert. Set your position to decode with a single frame (local CPR).
- **APRS** (144.800 MHz in Europe): AFSK 1200 modem, stations on the map, TNC2 log, messages and weather; you can listen to the modem audio. Optional link with [APRS-IS](https://www.aprs-is.net): the stations of others on the map, and a receive-only gate (`docs/aprs.md`).
- **Transmit** (`/tx/`, HackRF One/Pro): signal generator (CW, tone, FM, sweep) and IQ file player (`.cs8/.bin/.cu8/.cs16/.cf32`, GNSS L1 preset for cable-connected lab tests) behind explicit licence / legislation / conducted-test confirmations, exclusive radio lease, STOP button and a local transmission log with CSV export, plus **IQ capture, library, trim and replay** (capture a 433/868 MHz burst from any receiver, auto-trim it, replay it with a HackRF, resampled to a valid TX rate); tested only against stand-in tools, see `docs/tx.md`.
- **433 sensors**: a pure-Python port of the rtl_433 protocol library (395 protocols: weather stations, TPMS, remotes, meters, alarms…, see `docs/rtl433-port.md`) and a pulse analyzer for unknown signals.
- **LoRa → Chirps**: high-resolution spectrogram of the packet (preamble, sync, header, payload) with the ideal chirp overlaid and a dechirp mode.
The map uses OpenStreetMap tiles when there is internet access (they can be disabled); offline a grid is shown.

## LoRa (`/lora/`)

One LoRa channel (125, 250 or 500 kHz) within the captured spectrum, or every channel of a LoRaWAN plan at once (below)
(RTL-SDR: max. 2.4 MS/s, 8 bits). The channel is mixed,
filtered and decimated to 2×BW, and a detector tries SF7..SF12 by demodulating with an inverse chirp; only the correct SF
gives a stable peak (peak/mean ratio). All clients share the chosen channel.

* Controls: presets (EU868, EU433, US915 sub-band 2, Meshtastic LongFast), frequency, BW, automatic or fixed SF,
  sync word and gain. Clicking or dragging on the spectrum moves the channel.
* **All EU868 channels** (button, or the first group of the preset list; also US915 / AU915 sub-bands, AS923, KR920, IN865,
  EU433): 867.1–868.5 MHz at once, every SF in every channel, like a gateway. A LoRa signal can be 20 dB below the noise, so
  the level is not used: each channel is correlated with the chirp of each SF all the time, a preamble is the same peak in 4
  of 5 consecutive symbols, and each one gets its own demodulator, starting from samples already received. Frames in different
  channels or SFs at the same time are all received. Uplink, downlink (inverted IQ) or both; the views follow the channel
  with activity, or stay on one if you untick *follow the activity*. Limits: 125 kHz channels only (not the 250 kHz SF7 of EU868), the capture needs
  1.92 MS/s, and RX2 (869.525 MHz) does not fit with the lower channels: use the `EU868-RX2` plan (868.1, 868.3, 868.5 and
  869.525 MHz). In simulation it decodes as far below the noise as the single-channel receiver; not measured on the air.
* Views: spectrum and waterfall of the capture, channel waterfall (chirps appear as diagonals), live symbols
  (per-window demodulation, not aligned to the symbol), score bars per SF, CFO and noise, and "Try bandwidths".
* Packets: one list for everything received, LoRa and LR-FHSS, with filters. The selected one shows together what it says (LoRaWAN, Meshtastic or
  bytes) and how it was sent (its chirps and symbols, or its hops and the bits inside each one). API: `GET /lora/api/packets[?format=csv]`,
  `/lora/api/packets/<id>/symbols.json`, `/lora/api/status`.
* Tools: IQ recording to `.cu8` (up to 20 s, download from `/lora/api/capture/<n>.cu8`; read it with `rtl_sdr`-compatible
  tools or GNU Radio), airtime calculator, duty cycle over the last minute and per-channel occupancy.
* **LR-FHSS** (see `docs/lr-fhss.md`): receives the frequency hopping modulation of LoRaWAN DR8–DR11 (EU868) and DR5–DR6 (US915), which LoRa chips
  send but cannot receive, by itself, anywhere in the captured spectrum and at the same time as LoRa: errors of each hop, signal bit by bit, LoRaWAN contents.
  Demo: 867.9 MHz. Checked with recordings of a real SX1261 and a few DR8 frames received with an RTL-SDR.
* Try it without a radio: `websdr --demo --open-app lora` (packets at 868.1 SF7, 868.3 SF9, 868.5 SF12 and, about 10 dB below the noise, 867.7 SF10).
* **Packet analysis and keys** (LoRaWAN / Meshtastic, see `docs/lora-debug.md`): layered packet breakdown (PHY → MAC → payload) with a
  field-highlighted hex view, LoRaWAN MIC check + FRMPayload decryption with your keys (pure-Python AES, keys stay in
  localStorage and server memory), FCnt tracking, MAC commands, regional plans; Meshtastic presets/slots, default-key
  and custom-PSK decryption, protobuf decoding and a mesh view; PHY overrides (inverted IQ, implicit header, LDRO),
  "decode with other settings", auto-try sweep and JSON / hex / cu8 export. Demo: 867.5 MHz (LoRaWAN, demo keys) and
  869.525 MHz (Meshtastic LongFast). Not verified against real over-the-air traffic.

## Satellites (`/sat/`)
Pass prediction for your position (own SGP4, TLEs from CelesTrak cached on disk, usable offline), polar sky plot, ground track and Doppler curve; **Doppler-tracked reception with retuning** and decoders for **SSTV** (ISS amateur slow-scan TV on 145.800 MHz: Robot, Martin, Scottie, PD modes), **NOAA APT** (A/B channels, telemetry, false colour) and **Meteor LRPT** (via `websdr/apps/sat/lrpt/`); a scheduler records and decodes every good pass by itself and a gallery keeps the images. NOAA-15/18/19 were decommissioned in 2025 and may be silent; Meteor-M2-3/-4 move between 137.1 and 137.9 MHz (editable). The position stays in your browser and this server. Verified with synthetic signals only, not on real passes. `websdr --demo --open-app sat` plays a synthetic pass in under a minute. Details and limits: `docs/satellites.md`.

---

## Meteor-M LRPT decoder (library, `websdr/apps/sat/lrpt/`)
Pure numpy/scipy decoder for the Meteor-M weather-satellite images at 137.1 / 137.9 MHz: streaming IQ (144 kS/s - 1 MS/s) →
RRC / carrier / timing recovery (QPSK and OQPSK, ±8 kHz Doppler) → soft Viterbi → ASM sync → Reed-Solomon → VCDU/packets →
8x8 DCT images per channel (APID 64-69) with RGB composites. `LrptDecoder(fs).feed(iq)`, `.images()`, `.status()`,
`.composite(r,g,b)`, `decode_file()`. Runs ≥1.5x realtime on one core. Decodes a real Meteor-M2 soft-symbol recording into a recognisable picture and reproduces
SatDump's images from its CADU frames, but has **not been tried on a live RF pass or recorded IQ**: `docs/lrpt.md` lists what is
and is not verified.

## Remote access

* By default it only listens on `127.0.0.1`. To open it to the network: `--host 0.0.0.0`. In that case a token is
  **mandatory**: if you do not pass `--token`, one is generated at startup and the full URL is printed (`http://<ip>:8080/?token=...`).
  With any `--token`, all routes (page, WebSocket, API) require it, either as a parameter or as a cookie.
* The token travels in clear text over HTTP. Outside a trusted network, put it behind a reverse proxy with TLS
  (nginx, Caddy, Traefik…) that also forwards the WebSocket (`/ws`), or use a tunnel (SSH `-L 8080:localhost:8080`,
  WireGuard, Tailscale). Use HTTPS for the browser when accessing through a public URL.
* Remember that listening to or relaying other people's communications may be illegal; expose the service only to those who should have access.

## License

Lizard SDR is free software under the **GNU General Public License, version 3 or (at your option) any later version**
(see [LICENSE](LICENSE)). Third-party work it is based on, with its own licenses and credits, is listed in
[NOTICE.md](NOTICE.md).

## Legal

Use it with your own equipment or on networks you have permission for. Listening to or decoding other people's
communications, especially encrypted ones, is illegal in many countries; check the local regulations.

## Structure

```
websdr/device.py      dongle (rtl_tcp), synthetic demo device and DeviceManager (one owner at a time)
websdr/dsp.py         IQ conversion and FIR decimation shared by devices and apps
websdr/settings.py    names, corrections and choices of the receivers (~/.config/websdr/receivers.json)
websdr/server.py      web shell: app menu, /api/apps, /api/device, /api/ws, single token
websdr/cli.py         `websdr` command
websdr/apps/          applications: base.py (SdrApp), fm/ (FM), lora/, sweep/, adsb/, aprs/, ism/, sat/, tx/ (transmit; backend in websdr/tx_backend.py)
```
