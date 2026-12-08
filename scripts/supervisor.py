#!/usr/bin/env python3
"""
hdradio2icecast supervisor

Manages the nrsc5 → ffmpeg → Icecast streaming pipeline with:
  - Data-flow monitoring (detects signal loss / stalled pipeline)
  - Automatic restart with exponential backoff
  - HD Radio metadata extraction → Icecast metadata updates
  - Health status reporting for Docker HEALTHCHECK
"""

import base64
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

log = logging.getLogger("radio")

HEALTH_FILE = "/tmp/radio_health"


# ─── Configuration ────────────────────────────────────────────────────────────


class ConfigError(Exception):
    """A setting is missing or invalid."""


def _env(name: str, default: str | None = None) -> str:
    """Read a setting. Blank counts as unset; no default means required."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if default is None:
        raise ConfigError(f"{name} is required – set it in .env (see .env.example)")
    return default


def _env_int(name: str, default: int) -> int:
    value = _env(name, str(default))
    try:
        return int(value)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {value!r}") from None


class Config:
    """All configuration is read from environment variables."""

    def __init__(self):
        # SDR
        self.sdr_device = _env("SDR_DEVICE", "0")
        self.fm_frequency = _env("FM_FREQUENCY")
        try:
            float(self.fm_frequency)
        except ValueError:
            raise ConfigError(
                f"FM_FREQUENCY must be in MHz, e.g. 101.1 – got {self.fm_frequency!r}"
            ) from None
        self.sdr_gain = _env("SDR_GAIN", "auto")
        self.sdr_ppm = _env("SDR_PPM", "0")
        self.hd_program = str(_env_int("HD_PROGRAM", 0))

        # Icecast
        self.icecast_host = _env("ICECAST_HOST", "localhost")
        self.icecast_port = _env("ICECAST_PORT", "8000")
        self.icecast_mount = _env("ICECAST_MOUNT", "/radio")
        self.icecast_password = _env("ICECAST_PASSWORD", "hackme")
        self.icecast_stream_name = _env("ICECAST_STREAM_NAME", "Radio Stream")

        # Encoding
        self.mp3_bitrate = _env("MP3_BITRATE", "128")

        # Supervision
        self.restart_delay_min = _env_int("RESTART_DELAY_MIN", 5)
        self.restart_delay_max = _env_int("RESTART_DELAY_MAX", 120)
        self.stable_threshold = _env_int("STABLE_THRESHOLD", 60)
        self.stall_timeout = _env_int("STALL_TIMEOUT", 30)
        self.startup_grace = _env_int("STARTUP_GRACE", 120)
        # If no audio has flowed for this long (across every restart attempt),
        # exit so Docker's restart policy rebuilds the container. 0 = never.
        self.max_outage = _env_int("MAX_OUTAGE", 300)

        # nrsc5 verbosity (1=DEBUG, 2=INFO, 3=WARN)
        self.nrsc5_log_level = _env("NRSC5_LOG_LEVEL", "1")


# ─── Device Resolution ────────────────────────────────────────────────────────


MAX_DEVICES = 8

# How often to look for the SDR again while it is missing (e.g. unplugged,
# or its USB hub is powered off).
DEVICE_POLL_INTERVAL = 10


class DeviceUnavailable(Exception):
    """The configured SDR isn't visible right now (unplugged, hub off, ...)."""


def resolve_device_index(sdr_device: str) -> int:
    """Resolve SDR_DEVICE to a numeric device index.

    Accepts a device index of one or two digits (used directly) or a
    serial-number string such as 00000001 (searched via rtl_eeprom across
    device indices 0–7). Raises DeviceUnavailable, with the reason, if the
    dongle can't be found.

    Called before every pipeline start rather than once at boot: device
    indices are assigned in USB enumeration order, so they can change when
    dongles are unplugged/replugged or a hub is power-cycled.
    """
    # Serials are usually 8 digits (factory default 00000001), so only a
    # short number is an index.
    if sdr_device.isdigit() and len(sdr_device) <= 2:
        return int(sdr_device)

    seen: list[str] = []
    for idx in range(MAX_DEVICES):
        try:
            result = subprocess.run(
                ["rtl_eeprom", f"-d{idx}"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            continue
        except FileNotFoundError:
            raise DeviceUnavailable("rtl_eeprom not found – cannot resolve serial numbers")

        combined = result.stderr + result.stdout
        if "No supported devices found" in combined:
            raise DeviceUnavailable("no RTL-SDR devices visible on the USB bus")

        for line in combined.splitlines():
            if "Serial number:" in line:
                serial = line.split("Serial number:")[1].strip()
                if serial == sdr_device:
                    log.info("Serial '%s' → device index %d", sdr_device, idx)
                    return idx
                seen.append(serial)

        # rtl_eeprom reports how many dongles exist; stop once we've tried them all.
        m = re.search(r"Found (\d+) device", combined)
        if m and idx + 1 >= int(m.group(1)):
            break

    raise DeviceUnavailable(
        f"no RTL-SDR with this serial (readable serials: {', '.join(seen) or 'none'})"
    )


# ─── Icecast Metadata ─────────────────────────────────────────────────────────


def update_icecast_metadata(config: Config, title: str, artist: str | None = None):
    """Push now-playing metadata to Icecast via its admin API."""
    song = f"{artist} - {title}" if artist else title
    params = urlencode(
        {"mount": config.icecast_mount, "mode": "updinfo", "song": song}
    )
    url = (
        f"http://{config.icecast_host}:{config.icecast_port}"
        f"/admin/metadata?{params}"
    )
    try:
        req = Request(url)
        creds = base64.b64encode(
            f"source:{config.icecast_password}".encode()
        ).decode()
        req.add_header("Authorization", f"Basic {creds}")
        urlopen(req, timeout=5)
        log.info("Metadata → %s", song)
    except Exception as exc:
        log.debug("Metadata update failed: %s", exc)


# ─── Health Reporting ──────────────────────────────────────────────────────────


def write_health(healthy: bool, details: str = ""):
    """Write a JSON health blob that the Docker HEALTHCHECK reads."""
    try:
        with open(HEALTH_FILE, "w") as fh:
            json.dump(
                {"healthy": healthy, "ts": time.time(), "details": details}, fh
            )
    except Exception:
        pass


# ─── Pipeline ─────────────────────────────────────────────────────────────────


class Pipeline:
    """Manages the nrsc5 → ffmpeg streaming pipeline.

    nrsc5 outputs raw 16-bit stereo PCM at 44100 Hz to stdout.
    A "data bridge" thread reads that output, forwards it to ffmpeg's stdin,
    and tracks byte counts / timestamps so the supervisor can detect stalls.
    ffmpeg encodes to MP3 and streams directly to Icecast.
    """

    def __init__(self, config: Config, device_index: int):
        self.config = config
        self.device_index = device_index
        self._procs: dict[str, subprocess.Popen] = {}
        self._threads: list[threading.Thread] = []
        self.running = False
        self.last_data_time = 0.0
        self.bytes_transferred = 0
        self.synchronized = False
        self._current_title: str | None = None
        self._current_artist: str | None = None
        self._last_sent_song: str | None = None
        self._lock = threading.Lock()

    # ── command builders ──────────────────────────────────────────────────

    def _nrsc5_cmd(self) -> list[str]:
        cmd = [
            "nrsc5",
            "-o", "-",           # audio to stdout
            "-t", "raw",         # raw PCM (no WAV header)
            "-l", self.config.nrsc5_log_level,
        ]
        if self.config.sdr_gain != "auto":
            cmd += ["-g", self.config.sdr_gain]
        if self.config.sdr_ppm != "0":
            cmd += ["-p", self.config.sdr_ppm]
        cmd += ["-d", str(self.device_index)]
        cmd += [self.config.fm_frequency, self.config.hd_program]
        return cmd

    def _ffmpeg_cmd(self) -> list[str]:
        mount = self.config.icecast_mount.lstrip("/")
        password = quote(self.config.icecast_password, safe="")
        icecast_url = (
            f"icecast://source:{password}"
            f"@{self.config.icecast_host}:{self.config.icecast_port}/{mount}"
        )
        return [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-loglevel", "warning",
            # Input: raw PCM from nrsc5 (stereo, 16-bit LE, 44.1 kHz)
            "-f", "s16le",
            "-ar", "44100",
            "-ac", "2",
            "-i", "pipe:0",
            # Encode
            "-codec:a", "libmp3lame",
            "-b:a", f"{self.config.mp3_bitrate}k",
            # Output
            "-f", "mp3",
            "-content_type", "audio/mpeg",
            "-ice_name", self.config.icecast_stream_name,
            icecast_url,
        ]

    def _redact(self, text: str) -> str:
        """Hide the Icecast password so logs are safe to share."""
        password = quote(self.config.icecast_password, safe="")
        return text.replace(f"source:{password}@", "source:****@")

    # ── lifecycle ─────────────────────────────────────────────────────────

    def start(self):
        nrsc5_cmd = self._nrsc5_cmd()
        ffmpeg_cmd = self._ffmpeg_cmd()

        log.info("nrsc5:  %s", " ".join(nrsc5_cmd))
        log.info("ffmpeg: %s", self._redact(" ".join(ffmpeg_cmd)))

        self._procs["nrsc5"] = subprocess.Popen(
            nrsc5_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._procs["ffmpeg"] = subprocess.Popen(
            ffmpeg_cmd,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

        self.running = True
        self.last_data_time = time.time()
        self.bytes_transferred = 0
        self.synchronized = False
        self._current_title = None
        self._current_artist = None
        self._last_sent_song = None

        for target, name in [
            (self._data_bridge, "bridge"),
            (self._read_nrsc5_stderr, "nrsc5-log"),
            (self._read_ffmpeg_stderr, "ffmpeg-log"),
        ]:
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        self.running = False
        for name in ("ffmpeg", "nrsc5"):
            proc = self._procs.get(name)
            if proc and proc.poll() is None:
                log.info("Stopping %s (PID %d)", name, proc.pid)
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Must not raise: a stuck ffmpeg would otherwise leave
                    # nrsc5 running and holding the dongle.
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        log.error("%s (PID %d) did not exit after SIGKILL", name, proc.pid)
                except Exception:
                    pass
        self._procs.clear()
        self._threads.clear()

    def last_audio_time(self) -> float | None:
        """When audio last flowed through the bridge, or None if it never did."""
        with self._lock:
            return self.last_data_time if self.bytes_transferred else None

    # ── data bridge ───────────────────────────────────────────────────────

    def _data_bridge(self):
        """Forward audio bytes from nrsc5 → ffmpeg and track throughput."""
        CHUNK = 8192
        nrsc5_out = self._procs["nrsc5"].stdout
        ffmpeg_in = self._procs["ffmpeg"].stdin
        try:
            while self.running:
                data = nrsc5_out.read(CHUNK)
                if not data:
                    log.warning("nrsc5 stdout closed (no more audio)")
                    break
                try:
                    ffmpeg_in.write(data)
                    ffmpeg_in.flush()
                    with self._lock:
                        self.last_data_time = time.time()
                        self.bytes_transferred += len(data)
                except (BrokenPipeError, OSError):
                    log.warning("ffmpeg stdin pipe broken")
                    break
        except Exception as exc:
            log.error("Data bridge error: %s", exc)
        finally:
            self.running = False
            try:
                ffmpeg_in.close()
            except Exception:
                pass

    # ── nrsc5 log parser ──────────────────────────────────────────────────

    def _read_nrsc5_stderr(self):
        """Parse nrsc5 stderr for metadata, signal quality, and errors."""
        try:
            for raw in iter(self._procs["nrsc5"].stderr.readline, b""):
                if not self.running:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                # ── Signal events ─────────────────────────────────────
                if "Synchronized" in line and "Lost" not in line:
                    self.synchronized = True
                    log.info("[nrsc5] %s", line)
                    continue
                if "Lost synchronization" in line:
                    self.synchronized = False
                    log.warning("[nrsc5] Lost synchronization")
                    continue

                # ── ID3 metadata ──────────────────────────────────────
                m = re.search(r"Title:\s+(.*)", line)
                if m:
                    self._current_title = m.group(1).strip() or None
                    self._maybe_send_metadata()
                    continue

                m = re.search(r"Artist:\s+(.*)", line)
                if m:
                    self._current_artist = m.group(1).strip() or None
                    self._maybe_send_metadata()
                    continue

                # ── Signal quality ────────────────────────────────────
                m = re.search(r"MER:\s+(.*)", line)
                if m:
                    log.info("[nrsc5] MER: %s", m.group(1))
                    continue

                m = re.search(r"BER:\s+(.*)", line)
                if m:
                    log.debug("[nrsc5] BER: %s", m.group(1))
                    continue

                # ── Station info ──────────────────────────────────────
                m = re.search(r"Station name:\s+(.*)", line)
                if m:
                    log.info("[nrsc5] Station: %s", m.group(1).strip())
                    continue

                m = re.search(r"Audio bit rate:\s+(.*)", line)
                if m:
                    log.info("[nrsc5] Audio bitrate: %s", m.group(1))
                    continue

                m = re.search(r"Slogan:\s+(.*)", line)
                if m:
                    log.info("[nrsc5] Slogan: %s", m.group(1).strip())
                    continue

                # ── Errors / warnings ─────────────────────────────────
                lower = line.lower()
                if any(kw in lower for kw in ("error", "fatal", "fail")):
                    log.warning("[nrsc5] %s", line)
                else:
                    log.debug("[nrsc5] %s", line)

        except Exception as exc:
            log.error("nrsc5 stderr reader error: %s", exc)

    def _maybe_send_metadata(self):
        """Send metadata to Icecast only when it actually changes."""
        title = self._current_title
        if not title:
            return
        song = (
            f"{self._current_artist} - {title}"
            if self._current_artist
            else title
        )
        if song != self._last_sent_song:
            self._last_sent_song = song
            update_icecast_metadata(self.config, title, self._current_artist)

    # ── ffmpeg log reader ─────────────────────────────────────────────────

    def _read_ffmpeg_stderr(self):
        try:
            for raw in iter(self._procs["ffmpeg"].stderr.readline, b""):
                if not self.running:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                lower = line.lower()
                if any(kw in lower for kw in ("error", "fail", "refused", "broken")):
                    log.warning("[ffmpeg] %s", line)
                else:
                    log.debug("[ffmpeg] %s", line)
        except Exception:
            pass

    # ── health ────────────────────────────────────────────────────────────

    def is_healthy(self, startup_phase: bool = False) -> bool:
        if not self.running:
            return False

        for name, proc in self._procs.items():
            rc = proc.poll()
            if rc is not None:
                log.warning("%s exited (code %s)", name, rc)
                return False

        with self._lock:
            silence_secs = time.time() - self.last_data_time

        timeout = self.config.startup_grace if startup_phase else self.config.stall_timeout
        if silence_secs > timeout:
            log.warning(
                "No audio data for %.0fs (limit %ds, startup=%s)",
                silence_secs,
                timeout,
                startup_phase,
            )
            return False

        return True


# ─── Main ─────────────────────────────────────────────────────────────────────


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    try:
        config = Config()
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 2

    log.info("=" * 60)
    log.info("hdradio2icecast supervisor starting")
    log.info(
        "  Frequency:  %s MHz  HD%s",
        config.fm_frequency,
        int(config.hd_program) + 1,
    )
    log.info("  SDR Device: %s", config.sdr_device)
    log.info("  Gain:       %s", config.sdr_gain)
    log.info("  PPM:        %s", config.sdr_ppm)
    log.info(
        "  Icecast:    %s:%s%s",
        config.icecast_host,
        config.icecast_port,
        config.icecast_mount,
    )
    log.info("  MP3:        %s kbps", config.mp3_bitrate)
    log.info("  Stall det.: %ds (startup grace %ds)", config.stall_timeout, config.startup_grace)
    log.info(
        "  Max outage: %s",
        f"{config.max_outage}s, then exit for a container restart"
        if config.max_outage > 0
        else "disabled",
    )
    log.info("=" * 60)

    shutdown = threading.Event()

    def on_signal(signum, _frame):
        log.info("Signal %d received, shutting down …", signum)
        shutdown.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    attempt = 0
    delay = config.restart_delay_min
    # When audio last flowed. Supervisor start counts as "last known good",
    # so a dongle that's missing at boot still gets MAX_OUTAGE to show up.
    last_audio = time.time()
    exit_code = 0

    while not shutdown.is_set():
        # ── last resort: let Docker rebuild the container ─────────────
        # Covers anything we can't fix from inside, e.g. the container's
        # /dev not showing a re-plugged dongle (see /dev/bus/usb mount in
        # docker-compose.yml). Docker re-scans host devices on restart.
        outage = time.time() - last_audio
        if config.max_outage > 0 and outage >= config.max_outage:
            log.error(
                "No audio for %.0fs (MAX_OUTAGE=%ds) – exiting so Docker "
                "restarts the container",
                outage,
                config.max_outage,
            )
            write_health(False, f"No audio for {outage:.0f}s, exiting")
            exit_code = 1
            break

        try:
            device_index = resolve_device_index(config.sdr_device)
        except DeviceUnavailable as exc:
            write_health(False, f"SDR '{config.sdr_device}' unavailable: {exc}")
            log.warning(
                "SDR '%s' unavailable: %s – no audio for %.0fs, checking again in %ds",
                config.sdr_device,
                exc,
                outage,
                DEVICE_POLL_INTERVAL,
            )
            shutdown.wait(DEVICE_POLL_INTERVAL)
            continue

        attempt += 1
        log.info("─── Starting pipeline (attempt #%d, device index %d) ───", attempt, device_index)

        pipeline = Pipeline(config, device_index)
        try:
            pipeline.start()
        except Exception as exc:
            log.error("Pipeline failed to start: %s", exc)
            pipeline.stop()  # don't leave nrsc5 holding the dongle
            write_health(False, f"Start failed: {exc}")
            shutdown.wait(delay)
            delay = min(delay * 2, config.restart_delay_max)
            continue

        start_time = time.time()
        write_health(True, "Pipeline starting")

        # ── monitor loop ──────────────────────────────────────────────
        while not shutdown.is_set():
            if shutdown.wait(5):
                break
            elapsed = time.time() - start_time
            startup_phase = elapsed < config.startup_grace

            if pipeline.is_healthy(startup_phase):
                phase = "acquiring signal" if startup_phase and not pipeline.synchronized else "streaming"
                write_health(
                    True,
                    f"{phase}, {pipeline.bytes_transferred} bytes, "
                    f"sync={pipeline.synchronized}",
                )
            else:
                log.warning(
                    "Pipeline unhealthy after %.0fs – will restart", elapsed
                )
                write_health(False, "Pipeline unhealthy")
                break

        pipeline.stop()
        audio_time = pipeline.last_audio_time()
        if audio_time is not None:
            last_audio = max(last_audio, audio_time)

        if shutdown.is_set():
            break

        # ── backoff ───────────────────────────────────────────────────
        duration = time.time() - start_time
        if duration >= config.stable_threshold:
            delay = config.restart_delay_min
            log.info(
                "Pipeline was stable (%.0fs ≥ %ds), reset delay → %ds",
                duration,
                config.stable_threshold,
                delay,
            )
        else:
            delay = min(delay * 2, config.restart_delay_max)
            log.warning(
                "Pipeline died quickly (%.0fs < %ds), backoff → %ds",
                duration,
                config.stable_threshold,
                delay,
            )

        log.info("Restarting in %ds …", delay)
        shutdown.wait(delay)

    if exit_code == 0:
        write_health(False, "Supervisor stopped")
    log.info("hdradio2icecast supervisor stopped (exit code %d)", exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
