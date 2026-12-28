# LR-FHSS (`/lora/`)

LR-FHSS is the frequency hopping modulation of LoRaWAN DR8 to DR11 (EU868) and DR5 and DR6 (US915). The chips of the devices (SX126x, LR11xx) send it
but cannot receive it: that is left to gateways and satellites. This receiver works with an RTL-SDR, on the same capture and at the same time as
the LoRa receiver of the page.

Try it without a radio: `websdr --demo --open-app lora`. There is a LoRaWAN uplink every 6 s at 867.9 MHz, DR8 and DR9 in turns, with the demo keys.

## Use

There is nothing to switch on or to tune: the frames are found anywhere in the captured spectrum, whatever LoRa channel is being received, and go to the
list of packets with the LoRa ones. Channel, bandwidth, coding rate, grid, number of headers, hop sequence, device offset and frequency error are found
out from each frame. *Receiver & presets* has a box to stop looking for them, which saves some CPU.

Select a packet to see what it says and its physical layer:

* **Hops of the packet**: where the hop sequence says the signal must be, over the power received, with the errors corrected in each hop.
* **Inside a hop**: click one. Its bits, and the frequency and phase of the signal four times per bit, over the ideal ones. Wrong bits are red. A waterfall
  cannot show this: a bit moves the frequency 122 Hz during 2 ms, and to tell 122 Hz apart it needs 8 ms. Kept for the last 20 frames.
* **Live**: the power around the LoRa channel, 41 lines per second.

The capture must contain the whole channel. For the wide ones of US915, choose one in the list of channels, group *With a wide LR-FHSS channel*.

| Data rate | Coding | Bandwidth | Grid | Headers | Sample rate needed |
|---|---|---|---|---|---|
| EU868 DR8 / DR9 | 1/3, 2/3 | 136.7 kHz | 3.9 kHz | 3 / 2 | 1.024 MS/s |
| EU868 DR10 / DR11 | 1/3, 2/3 | 335.9 kHz | 3.9 kHz | 3 / 2 | 1.024 MS/s |
| US915 DR5 / DR6 | 1/3, 2/3 | 1523.4 kHz | 25.4 kHz | 3 / 2 | 1.92 MS/s |

LoRaWAN frames are analysed with the keys of the page. Any other payload is shown as bytes.

* **Channel** is worked out from the hops. It is one of the LoRa channels being received, or a multiple of 100 kHz, if there is one within 8 kHz (16 kHz with
  the 25.4 kHz grid); otherwise, the centre as measured. The API gives that centre as `center_hz`.
* **Offset** adds two things that cannot be told apart: the device offset, which some devices use to spread over the grid in steps of 488 Hz, and the
  frequency error of both ends. The split shown is the one with the smallest error.
* **SNR** is measured in 488 Hz. The same signal has about 24 dB less in 125 kHz.
* **Wrong bits** are those of the hop that the error correction changed. A hop lost to interference is marked, and the frame can still be complete.

## How it works

A frame is 1 to 4 copies of the header (233 ms each) and then fragments of 102 ms, each at another frequency, in GMSK at 488.28 bit/s. The header says
the length, the coding rate, the grid, the bandwidth and the hop sequence, so one header is enough to follow the rest.

1. The power of every channel, 244 Hz apart, is measured 41 times a second. Only the ones with more power than their surroundings during most of a header
   are looked into. LoRa and other wide signals raise all the neighbours alike, so they do not count.
2. The 32-bit sync word in the middle of every header is searched in those. The search compares each bit with the ones before it, so that the frequency
   need not be exact.
3. A header is decoded (tail-biting convolutional code, CRC-8). Its place in the hop sequence gives the centre of the channel, and a job follows the rest of
   the hops. Several frames can overlap.
4. The bits go with their reliability to a Viterbi decoder. The CRC-16 decides. If it fails, it is tried again without the hops that look worst.

The search and the Viterbi decoder are in C (`websdr/native/lrfhss.c`), compiled the first time, with a numpy version for computers without a compiler
(see `docs/small-computers.md`).

## API

`GET /lora/api/lrfhss/packets[?format=csv]` and `/lora/api/lrfhss/packets/<id>.json`. An assistant can use `lrfhss_listen`, `lrfhss_frames` and
`lrfhss_inspect` (see `docs/mcp.md`). The messages of the websocket are described in `websdr/apps/lora/fhss.py`. The last 300 frames are kept, 60 of them with their picture and 20 with their signal.

## What has been checked

* The coding, against the encoder published by Semtech: 1500 random frames, all identical.
* Reception, with 23 recordings of a real SX1261 (11 DR8 and 12 DR9, strong signals): all of them decoded, with every header and no wrong bits. One of them is in the tests.
* Sensitivity, with synthetic signals, 16 frames per point. The energy per transmitted bit over the noise density at which most frames arrive:
  DR8 16 of 16 at 2 dB and 14 at 1 dB; DR9 16 of 16 at 4 dB and 13 at 3 dB. With 32 weaker DR8 frames (1 dB), looking only where there is power
  receives as many as looking everywhere: 26.
* US915 DR5 and DR6, with synthetic signals only.

On the air with an RTL-SDR only a few DR8 frames have been received (right CRC, all the headers): its sensitivity has not been measured there.

## Limits

* If every header is lost, the frame is lost: the hop sequence is not guessed.
* The frequency is taken as constant during the frame apart from slow drift: the Doppler of a satellite is not followed.
* It takes 0.2 of a core of a desktop PC at 1.024 MS/s and 0.37 at 2.4 MS/s, without signals (see `docs/small-computers.md`).
* The channel is a guess when the device is more than a few kHz off, as from a satellite: then the measured centre is shown.
* Changing the centre or the sample rate of the capture loses the frames being received.
