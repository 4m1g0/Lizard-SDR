# APRS and APRS-IS

The APRS app decodes AFSK 1200 packets off the air. Optionally it also links with [APRS-IS](https://www.aprs-is.net), the Internet side of
APRS, as the Android version does. Everything below is **off until you switch it on**, and in demo mode nothing is ever connected.

## Switching it on

Press **APRS-IS: off** on the map of the APRS page.

- **Show the stations others receive**: set "My position" first. No callsign needed. The others are grey on the map and marked `IS`;
  a station your receiver also hears is shown as yours. It is connected while the page is open.
- **Send what I receive** (receive-only gate): answer that you have an amateur licence, write your callsign with an SSID (for example
  `-10`) and its APRS-IS passcode. The app checks the passcode but does not work it out for you. It sends while the APRS receiver is
  running (the app stops a minute after its last page closes). The app never transmits by radio.
- **Also publish where this receiver is**: a separate switch.

The settings are kept in `~/.config/websdr/aprsis.json` (readable only by you). The passcode is never sent back to the browser.

## What is sent

| When | What the server gets |
| --- | --- |
| Showing the others | `user <callsign or N0CALL> pass -1 vers LizardSDR <version> filter r/<lat>/<lon>/<km>`, position rounded to 0.1° |
| Sending | The login with your passcode, and each packet heard: `SRC>DST,PATH,qAO,<callsign>:<information, byte for byte>` |
| Publishing your position | `<callsign>>APZASD,TCPIP*:!...R...&LizardSDR receive-only gate`, rounded to 0.01°, every 20 to 30 minutes |

What is sent becomes public (for example on aprs.fi) and stays for years.

Never sent: demo signals and anything not received by a radio; packets with `TCPIP`, `TCPXX`, `NOGATE`, `RFONLY` or a `qA` construct in
their path; third-party packets that were on the Internet (of the others only the inner packet goes); general queries (`?`); frames that
are not APRS (PID other than F0); lines over 512 bytes; the same packet again within 30 s. Nothing is queued while there is no verified
link.

The server is `rotate.aprs2.net:14580`. A lost link is tried again after 5 s, doubling up to 5 minutes.
