# hdradio2icecast

Stream over-the-air HD Radio to Icecast, using an RTL-SDR.

Tune an HD Radio (NRSC-5) station with a cheap RTL-SDR USB dongle, and stream it as MP3 to your own Icecast server, with song titles. Everything runs in one Docker container that restarts itself when the signal drops or the dongle gets unplugged.

## What you need

- A **Linux host** (64-bit x86 or ARM, e.g. a Raspberry Pi 4/5 on a 64-bit OS) with Docker and Docker Compose v2. USB passthrough doesn't work in Docker Desktop on macOS or Windows.
- An **RTL-SDR dongle**, e.g. [RTL-SDR Blog V4](https://www.rtl-sdr.com/rtl-sdr-blog-v-4/) or a NooElec NESDR.
- An **FM antenna**. The stock whip works for strong local stations; a proper FM dipole or Yagi helps HD Radio a lot.
- An **Icecast server** to stream to, on the same machine or elsewhere on your network. It isn't included.
- A **station that broadcasts HD Radio** within reach.

## Quick start

The image is published at [`ghcr.io/zacs/hdradio2icecast:latest`](https://github.com/zacs/hdradio2icecast/pkgs/container/hdradio2icecast) for amd64 and arm64.

Save this as `docker-compose.yml`, with your station's frequency and your Icecast details:

```yaml
services:
  hdradio2icecast:
    image: ghcr.io/zacs/hdradio2icecast:latest
    restart: unless-stopped
    privileged: true          # raw USB access to the dongle
    network_mode: host        # lets ICECAST_HOST=localhost reach Icecast on this machine
    volumes:
      - /dev/bus/usb:/dev/bus/usb   # see a re-plugged dongle without a restart
    environment:
      FM_FREQUENCY: "101.1"         # your HD Radio station, in MHz
      ICECAST_HOST: localhost
      ICECAST_MOUNT: /radio
      ICECAST_PASSWORD: change-me   # <source-password> from icecast.xml
```

Start it:

```bash
docker compose up -d
```

Watch it lock on to the station. The first `Synchronized` line usually appears within 10–60 seconds, and audio starts soon after:

```bash
docker compose logs -f
```

Listen at `http://<icecast-host>:<port><mount>`, e.g. `http://localhost:8000/radio`.

After changing settings, run `docker compose up -d` again to apply them.

### Updating

`:latest` is rebuilt on every change to `main`. To update, pull it and recreate the container:

```bash
docker compose pull
```

```bash
docker compose up -d
```

## Configuration

Everything is set with environment variables. Only `FM_FREQUENCY` is required; anything you leave out uses the default below.

[`.env.example`](.env.example) lists every setting with its default. To keep settings in a file instead of in your compose file, copy it to `.env`, edit it, and replace `environment:` with `env_file: .env`, as this repo's [`docker-compose.yml`](docker-compose.yml) does.

### SDR

| Variable | Default | Description |
|---|---|---|
| `FM_FREQUENCY` | **required** | FM frequency in MHz, e.g. `101.1` |
| `HD_PROGRAM` | `0` | HD Radio sub-program: `0` = HD1, `1` = HD2, `2` = HD3, `3` = HD4 |
| `SDR_DEVICE` | `0` | RTL-SDR device index (`0`, `1`, …) or serial number (e.g. `00000001`). With several dongles on one host, give each a unique serial (see [RTL-SDR tips](#rtl-sdr-tips)) and use the serial: indices can change when devices are re-plugged. |
| `SDR_GAIN` | `auto` | RF gain in dB, or `auto` for hardware AGC. Run `rtl_test -t` to see your dongle's supported values. |
| `SDR_PPM` | `0` | Frequency correction in parts-per-million, for the dongle's crystal error. Use [kalibrate-rtl](https://github.com/steve-m/kalibrate-rtl) or trial and error to find it. |

### Icecast

| Variable | Default | Description |
|---|---|---|
| `ICECAST_HOST` | `localhost` | Icecast server hostname or IP. `localhost` reaches an Icecast server on the same machine, because the container uses host networking. |
| `ICECAST_PORT` | `8000` | Icecast server port |
| `ICECAST_MOUNT` | `/radio` | Mount point (include the leading `/`) |
| `ICECAST_PASSWORD` | `hackme` | Source password (`<source-password>` in `icecast.xml`). `hackme` is Icecast's stock default; change it on both sides. It's masked in the logs. |
| `ICECAST_STREAM_NAME` | `Radio Stream` | Stream name shown to listeners |

### Encoding

| Variable | Default | Description |
|---|---|---|
| `MP3_BITRATE` | `128` | MP3 constant bitrate in kbps. HD Radio audio is 44.1 kHz stereo; 128k is a good balance of quality and bandwidth. |

### Supervision

The defaults suit most setups.

| Variable | Default | Description |
|---|---|---|
| `RESTART_DELAY_MIN` | `5` | Initial restart delay in seconds |
| `RESTART_DELAY_MAX` | `120` | Maximum restart delay (backoff cap) in seconds |
| `STABLE_THRESHOLD` | `60` | Stream must run this many seconds to count as stable (resets backoff) |
| `STALL_TIMEOUT` | `30` | Seconds without audio before the pipeline is killed and restarted |
| `STARTUP_GRACE` | `120` | Seconds after each start before stall detection kicks in. HD Radio needs time to lock on; raise this for weak reception. |
| `MAX_OUTAGE` | `300` | If no audio has streamed for this many seconds, across all restart attempts, the supervisor exits so Docker restarts the whole container. Keep it well above `STARTUP_GRACE`. `0` disables. |
| `NRSC5_LOG_LEVEL` | `1` | nrsc5 verbosity: `1` = DEBUG (most detail), `2` = INFO, `3` = WARN |

## How it works

```
RTL-SDR dongle
    │
    ▼
  nrsc5          Decodes HD Radio signal → raw 16-bit stereo PCM (44.1 kHz)
    │  stdout
    ▼
  supervisor.py  Bridges audio bytes, monitors data flow, parses metadata
    │  pipe
    ▼
  ffmpeg         Encodes MP3, streams directly to Icecast via icecast:// protocol
    │
    ▼
  Icecast
```

A small Python supervisor runs [nrsc5](https://github.com/theori-io/nrsc5) and ffmpeg and watches them:

- **Stall detection.** Every chunk of audio passing from nrsc5 to ffmpeg is counted. If none arrives for `STALL_TIMEOUT` seconds (or `STARTUP_GRACE` seconds while first locking on), both processes are killed and restarted. This catches the classic failure where the signal drops but every process stays alive and Icecast shows a "live" stream with no audio.
- **Process monitoring.** If nrsc5 or ffmpeg exits for any reason, the pipeline restarts.
- **Exponential backoff** on rapid failures (5s → 10s → 20s → … → 120s), reset once the stream has been stable.
- **Metadata.** Title and Artist from the station's HD Radio data are pushed to Icecast's admin API, so listeners see the current track.
- **Health check.** The supervisor writes a JSON health file every 5 seconds, and the Docker `HEALTHCHECK` reads it.

### Why HD Radio and not analog FM?

HD Radio gives static-free digital audio. Analog FM (`rtl_fm`) works with any station but picks up noise and interference. If your station broadcasts HD Radio, the difference is dramatic. The trade-off is a longer wait while the signal locks on at startup (typically 10–60 seconds).

| Approach | Pros | Cons |
|---|---|---|
| **nrsc5 + ffmpeg** (this project) | Static-free HD audio, stereo, two processes, native Icecast output | Needs an HD Radio signal, slower startup |
| `rtl_fm` + LAME + `ezstream` | Simpler, works with any FM station | Analog noise, three processes, no metadata |
| GNU Radio (`gr-osmosdr`) | Extremely flexible | Heavyweight, complex to configure in Docker |
| `liquidsoap` | Full-featured streaming | Very large image, overkill for a single stream |

### Recovering from USB disconnects

When an RTL-SDR is unplugged and plugged back in, or its USB hub loses power, the kernel gives it a **new** device node (`/dev/bus/usb/BBB/DDD`), and its device index can change. Recovery works in three layers:

1. **`/dev/bus/usb` bind mount** (in `docker-compose.yml`). A privileged container only gets a copy of `/dev` taken when it starts, so without this mount a re-plugged dongle stays invisible until the container restarts. With it, the new device node shows up straight away.
2. **Device lookup before every start.** The supervisor finds `SDR_DEVICE` again before each pipeline start. While the dongle is missing, it checks every 10 seconds and resumes as soon as it's back.
3. **`MAX_OUTAGE` exit.** If no audio has streamed for `MAX_OUTAGE` seconds for any reason, the supervisor exits with code 1. Docker's restart policy then restarts the container, which also gets a fresh view of the host's devices.

Docker does **not** restart a container just because it's `unhealthy`, so layer 3 is what turns a stuck container into a restarted one.

## RTL-SDR tips

**Serial numbers.** Most dongles ship with serial `00000001`. If you have more than one, program unique serials so `SDR_DEVICE` always picks the right one. Stop anything using the dongles first, then replug each one after writing its serial:

```bash
rtl_eeprom -d0 -s10000001
rtl_eeprom -d1 -s10000002
```

**Gain.** Each dongle supports a fixed set of gain values. List yours with:

```bash
rtl_test -t
```

**PPM correction.** Crystal error varies per dongle. Measure it with [kalibrate-rtl](https://github.com/steve-m/kalibrate-rtl), or tune a strong station and adjust until reception is solid.

## Troubleshooting

**`Configuration error: FM_FREQUENCY is required`**
- You haven't set `FM_FREQUENCY`. Set it, then run `docker compose up -d`.

**`env file … .env not found`**
- Your compose file uses `env_file: .env` (as this repo's does). Copy `.env.example` to `.env` first.

**Container starts but never produces audio:**
- Check `docker compose logs -f` for `Synchronized`. If it never appears, the signal is too weak.
- Try a fixed `SDR_GAIN` such as `40` or `48`, or a better antenna.
- Check that the station really broadcasts HD Radio on that frequency.
- If you see `Synchronized` but the pipeline restarts before audio starts, raise `STARTUP_GRACE`.

**Rapid restart loop (backoff increasing):**
- The pipeline is dying quickly. Check the logs for nrsc5 or ffmpeg errors.
- `Open device failed` → the container can't use the dongle. Check that it's plugged in, that `privileged: true` and the `/dev/bus/usb` volume are in `docker-compose.yml`, and that nothing else on the host (another container, `rtl_tcp`, the `dvb_usb_rtl28xxu` kernel driver) has it open.
- `Connection refused` → Icecast isn't reachable at `ICECAST_HOST`:`ICECAST_PORT`.

**Stream doesn't come back after unplugging the dongle or power-cycling its USB hub:**
- Make sure the `/dev/bus/usb:/dev/bus/usb` volume is in `docker-compose.yml`, then run `docker compose up -d` so the container is recreated with it. A plain `docker restart` doesn't apply compose changes.
- `SDR '…' unavailable: no RTL-SDR devices visible` means the host itself doesn't see the dongle. Check `lsusb` on the host.
- `no RTL-SDR with this serial` while `lsusb` on the host lists the dongle usually means the container can't open it. The `MAX_OUTAGE` exit will restart the container, or you can restart it by hand.

**Stream is live but no song titles:**
- Not every station sends title and artist data.
- Check the logs for `Title:` / `Artist:` lines from nrsc5.
- Metadata updates need the source password to have admin rights on the mount.

## Building from source

To run your own build instead of the published image, tag it with the same name before starting:

```bash
docker build -t ghcr.io/zacs/hdradio2icecast:latest .
```

Running `docker compose pull` later replaces it with the published image again.

## License

MIT. See [LICENSE](LICENSE).
