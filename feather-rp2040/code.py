# Sorting Hat Studio — Adafruit Feather RP2040 (CircuitPython 9/10)
# Standalone WAV/MP3 + two PWM servos; D9 advances through recordings on each press.
# Copy code.py, config.json, project.json and audio/ onto CIRCUITPY.
# No extra .mpy libraries are required.
import board
import digitalio
import pwmio
import audiobusio
import audiomp3
import audiocore
import json
import time
import gc
import math
import usb_cdc
from array import array

CONFIG_PATH = "/config.json"
PROJECT_PATH = "/project.json"
DEFAULT_CONFIG = {
    "jaw": {"pin": "D4", "min_us": 1200, "max_us": 1750, "invert": False, "rest": 0.0},
    "brow": {"pin": "D5", "min_us": 1200, "max_us": 1750, "invert": False, "rest": 0.5},
    "button_pin": "D9",
    "audio_offset_ms": 0,
    "start_on_boot": False,
    "test_tone_on_boot": False,
    "audio_enabled": True,
    "idle_motion": {"enabled": True, "jaw_amount": 0.04, "brow_amount": 0.11, "speed": 1.0}
}

def clamp(x, lo=0.0, hi=1.0):
    return min(hi, max(lo, float(x)))

def load_json(path, default):
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        print("Cannot load", path, ":", exc)
        return default

def ease(u, mode):
    if mode == "hold":
        return 0.0
    if mode == "smooth":
        return u * u * (3.0 - 2.0 * u)
    return u

def sample_track(keys, t, rest=0.0):
    # Matches the browser / Raspberry Pi easing semantics.
    if not keys:
        return rest
    if t <= float(keys[0]["t"]):
        return clamp(keys[0]["v"])
    if t >= float(keys[-1]["t"]):
        return clamp(keys[-1]["v"])
    # Binary search: fine with thousands of audio-generated jaw keys.
    left, right = 0, len(keys) - 1
    while right - left > 1:
        mid = (left + right) // 2
        if float(keys[mid]["t"]) <= t:
            left = mid
        else:
            right = mid
    a, b = keys[left], keys[right]
    start = float(a["t"])
    span = float(b["t"]) - start
    if span <= 0.0:
        return clamp(b["v"])
    u = clamp((t - start) / span)
    return clamp(float(a["v"]) + (float(b["v"]) - float(a["v"])) * ease(u, a.get("ease", "linear")))

class Servo:
    PERIOD_US = 20000.0  # 50 Hz servo PWM
    def __init__(self, cfg):
        self.min_us = max(750.0, min(2250.0, float(cfg.get("min_us", 1200))))
        self.max_us = max(750.0, min(2250.0, float(cfg.get("max_us", 1750))))
        if self.max_us <= self.min_us:
            raise ValueError("Servo max_us must exceed min_us")
        self.rest = clamp(cfg.get("rest", 0.0))
        self.invert = bool(cfg.get("invert", False))
        self.gain = clamp(cfg.get("gain", 1.0), 0.0, 4.0)
        self.pin_name = cfg["pin"]
        self.pwm = pwmio.PWMOut(getattr(board, cfg["pin"]), frequency=50, duty_cycle=0)
        self.set(self.rest)
    def set(self, value):
        v = clamp(self.rest + (clamp(value) - self.rest) * self.gain)
        if self.invert:
            v = 1.0 - v
        pulse_us = self.min_us + v * (self.max_us - self.min_us)
        self.pwm.duty_cycle = int(pulse_us * 65535.0 / self.PERIOD_US)
    def set_pulse_us(self, value):
        # Calibration only: direct PWM control bypasses min/max, rest, gain and invert.
        # Hard safety limits do not protect against mechanical end stops.
        pulse_us = clamp(value, 900.0, 2100.0)
        self.pwm.duty_cycle = int(pulse_us * 65535.0 / self.PERIOD_US)
        return int(pulse_us)
    def home(self):
        self.set(self.rest)
    def deinit(self):
        self.pwm.deinit()

def idle_value(rest, amount, t, channel="jaw", speed=1.0):
    """Slow independent servo movement inside calibrated travel limits."""
    rest = clamp(rest)
    amount = clamp(amount, 0.0, 0.3)
    speed = clamp(speed, 0.1, 3.0)
    if amount <= 0.0:
        return rest
    t *= speed
    if channel == "brow":
        wave = 0.59 * math.sin(t * 0.79 + 0.8) + 0.41 * math.sin(t * 0.29 + 2.1)
    else:
        wave = 0.68 * math.sin(t * 0.51 + 1.5) + 0.32 * math.sin(t * 0.19 + 3.0)
    # When rest is at an endpoint, move inward only.
    if rest <= amount:
        return clamp(rest + amount * 0.5 * (1.0 + wave))
    if rest >= 1.0 - amount:
        return clamp(rest - amount * 0.5 * (1.0 + wave))
    return clamp(rest + amount * wave)


class IdleMotion:
    """25 Hz idle update; paused during recordings and USB calibration."""
    def __init__(self, cfg, jaw, brow):
        settings = cfg.get("idle_motion") or {}
        self.enabled = bool(settings.get("enabled", True))
        self.jaw_amount = clamp(settings.get("jaw_amount", 0.04), 0.0, 0.3)
        self.brow_amount = clamp(settings.get("brow_amount", 0.11), 0.0, 0.3)
        self.speed = clamp(settings.get("speed", 1.0), 0.1, 3.0)
        self.jaw = jaw
        self.brow = brow
        self.last_frame = -1.0

    def update(self, now):
        if not self.enabled:
            return
        if self.last_frame >= 0.0 and now - self.last_frame < 0.04:
            return
        self.last_frame = now
        self.jaw.set(idle_value(self.jaw.rest, self.jaw_amount, now, "jaw", self.speed))
        self.brow.set(idle_value(self.brow.rest, self.brow_amount, now, "brow", self.speed))

    def pause(self):
        self.last_frame = -1.0


class CalibrationPort:
    """Optional second USB serial connection for the browser live calibrator.

    boot.py enables usb_cdc.data. The normal CircuitPython console is untouched.
    Commands are ASCII lines; replies are JSON lines. No flash writes occur here:
    the browser saves config.json to CIRCUITPY from the host.
    """
    def __init__(self, config, jaw, brow):
        self.config = config
        self.servos = {"jaw": jaw, "brow": brow}
        self.port = usb_cdc.data
        self.active = False
        self.buffer = bytearray()
        if self.port is not None:
            self.port.timeout = 0

    def send(self, message):
        if self.port is not None and self.port.connected:
            try:
                self.port.write((json.dumps(message) + "\n").encode("utf-8"))
            except OSError:
                pass

    def handle(self, command):
        words = command.strip().split()
        if not words:
            return
        op = words[0].upper()
        try:
            if op == "HELLO":
                self.send({"type": "hello", "version": 1, "active": self.active,
                           "config": self.config})
            elif op == "BEGIN":
                self.active = True
                self.servos["jaw"].home()
                self.servos["brow"].home()
                self.send({"type": "mode", "active": True})
            elif op == "END":
                self.active = False
                self.servos["jaw"].home()
                self.servos["brow"].home()
                self.send({"type": "mode", "active": False})
            elif op == "MOVE" and len(words) == 3 and self.active:
                channel = words[1].lower()
                if channel not in self.servos:
                    raise ValueError("Unknown servo channel")
                pulse = self.servos[channel].set_pulse_us(float(words[2]))
                self.send({"type": "position", "channel": channel, "pulse_us": pulse})
            elif op == "HOME" and self.active:
                channel = words[1].lower() if len(words) > 1 else "both"
                if channel not in ("jaw", "brow", "both"):
                    raise ValueError("Unknown servo channel")
                for name, servo in self.servos.items():
                    if channel == "both" or channel == name:
                        servo.home()
                self.send({"type": "home", "channel": channel})
            else:
                raise ValueError("Unknown command or calibration not active")
        except (ValueError, KeyError) as exc:
            self.send({"type": "error", "message": str(exc)})

    def poll(self):
        if self.port is None:
            return False
        if not self.port.connected:
            # Browser closed or USB disconnected: return to resting pose.
            if self.active:
                self.active = False
                for servo in self.servos.values():
                    servo.home()
            self.buffer = bytearray()
            return False
        if self.port.in_waiting:
            raw = self.port.read(min(self.port.in_waiting, 128))
            if raw:
                for byte in raw:
                    if byte in (10, 13):
                        if self.buffer:
                            line = self.buffer.decode("ascii", "ignore")
                            self.buffer = bytearray()
                            self.handle(line)
                    elif len(self.buffer) < 80:
                        self.buffer.append(byte)
                    else:
                        self.buffer = bytearray()
        return self.active

class TriggerButton:
    def __init__(self, pin_name):
        self.pin = digitalio.DigitalInOut(getattr(board, pin_name))
        self.pin.direction = digitalio.Direction.INPUT
        self.pin.pull = digitalio.Pull.UP
        self.raw = False
        self.stable = False
        self.changed_at = time.monotonic()
    def pressed(self):
        raw = not self.pin.value  # active-low button to GND
        now = time.monotonic()
        if raw != self.raw:
            self.raw = raw
            self.changed_at = now
        if raw != self.stable and now - self.changed_at >= 0.045:
            self.stable = raw
            return raw   # one event on each debounced press
        return False
    def deinit(self):
        self.pin.deinit()

def audio_sample(path):
    # Keep file handle open as long as the decoder is playing.
    source = open(path, "rb")
    try:
        if path.lower().endswith(".mp3"):
            return source, audiomp3.MP3Decoder(source)
        if path.lower().endswith(".wav"):
            return source, audiocore.WaveFile(source)
        raise ValueError("Only .mp3 and PCM .wav files are supported")
    except Exception:
        source.close()
        raise

def play_clip(clip, jaw, brow, button, audio, cfg, calibration=None):
    name = clip.get("id", "untitled")
    duration = max(0.0, float(clip.get("duration", 0.0)))
    # Feather exports keep each clip's keyframes in its own file so the
    # 264-KB-RAM RP2040 never has to parse every timeline at once.
    motion_path = clip.get("motion")
    if motion_path:
        if ".." in motion_path or motion_path.startswith("/"):
            raise ValueError("Unsafe motion path: " + motion_path)
        motion = load_json("/" + motion_path, {})
        tracks = motion.get("tracks") or {}
    else:
        tracks = clip.get("tracks") or {}
    jaw_keys = tracks.get("jaw") or []
    brow_keys = tracks.get("brow") or []
    source = None
    decoder = None
    audible = False
    filename = clip.get("audio")
    print("Playing:", name)
    try:
        if filename and cfg.get("audio_enabled", True):
            # Editor-produced paths live inside audio/. Prevent escaping CIRCUITPY.
            if ".." in filename or filename.startswith("/"):
                raise ValueError("Unsafe audio path: " + filename)
            try:
                source, decoder = audio_sample("/" + filename)
                if audio is None:
                    raise RuntimeError("I2S amplifier not initialized")
                print("AUDIO START:", filename)
                audio.play(decoder)
                audible = True
            except (OSError, ValueError, RuntimeError) as exc:
                print("Audio unavailable:", filename, exc)
                if source:
                    source.close()
                    source = None
                decoder = None
        start = time.monotonic()
        offset = float(cfg.get("audio_offset_ms", 0)) / 1000.0
        next_frame = start
        while time.monotonic() - start < duration:
            if calibration is not None and calibration.poll():
                print("USB calibration requested: stopping playback")
                return True
            if button.pressed():
                print("Skipping to next recording")
                return False
            now = time.monotonic()
            t = max(0.0, now - start + offset)
            jaw.set(sample_track(jaw_keys, t, jaw.rest))
            brow.set(sample_track(brow_keys, t, brow.rest))
            # Motion uses a monotonic clock so decoding/USB logging does not
            # accumulate drift relative to audio playback.
            if audible and not audio.playing and now - start > 0.15:
                break
            next_frame += 0.02  # 50 animation updates per second
            pause = next_frame - time.monotonic()
            if pause > 0:
                time.sleep(min(pause, 0.02))
            else:
                next_frame = time.monotonic()
        return True
    finally:
        if audio is not None:
            audio.stop()
        # Release the decoder before closing its file.
        decoder = None
        gc.collect()
        if source:
            source.close()
        jaw.home()
        brow.home()

class ClipSequencer:
    """Play one recorded clip per button press, cycling in library order.

    The exported manifest holds only recordings; fallback filtering lets the
    player read older manifests that still contain blank/no-audio entries.
    No automatic multi-clip ceremony or random selection is performed.
    """
    def __init__(self, project):
        self.clips = [clip for clip in project.get("clips", []) if clip.get("audio")]
        self.position = 0

    def next_clip(self):
        if not self.clips:
            return None
        clip = self.clips[self.position]
        self.position = (self.position + 1) % len(self.clips)
        return clip


def play_diagnostic_tone(audio):
    """Small, quiet test beep to identify wiring/I2S problems."""
    if audio is None:
        print("TEST TONE: I2S output not available")
        return
    rate = 22050
    count = int(rate * 0.35)
    samples = array("h")
    for i in range(count):
        fade = min(1.0, i / 440.0, (count - i - 1) / 440.0)
        samples.append(int(4500 * max(0.0, fade) * math.sin(2.0 * math.pi * 440.0 * i / rate)))
    wave = audiocore.RawSample(samples, sample_rate=rate)
    print("TEST TONE: 440 Hz / 0.35 seconds")
    audio.play(wave)
    while audio.playing:
        time.sleep(0.01)
    audio.stop()


def main():
    config = load_json(CONFIG_PATH, DEFAULT_CONFIG)
    project = load_json(PROJECT_PATH, {"version": 1, "clips": []})
    jaw = brow = button = audio = calibration = idle = None
    try:
        jaw = Servo(config["jaw"])
        brow = Servo(config["brow"])
        button = TriggerButton(config.get("button_pin", "D9"))
        calibration = CalibrationPort(config, jaw, brow)
        idle = IdleMotion(config, jaw, brow)
        if config.get("audio_enabled", True):
            try:
                audio = audiobusio.I2SOut(bit_clock=board.A0, word_select=board.A1, data=board.A2)
            except Exception as exc:
                print("I2S setup error:", exc, "(servos can still move silently)")
        else:
            print("TEST MODE: audio disabled, servo movement remains enabled")
        print("Sorting Hat Feather ready. Press button (D9 to GND).")
        if config.get("audio_enabled", True) and config.get("test_tone_on_boot", False):
            try:
                play_diagnostic_tone(audio)
            except Exception as exc:
                print("TEST TONE ERROR:", exc)
        sequence = ClipSequencer(project)
        print("Loaded", len(sequence.clips), "recordings in performance-list order.")
        # A boot-start counts as the first playback. Otherwise D9 starts #1.
        advance = bool(config.get("start_on_boot", False))
        while True:
            if calibration.poll():
                # USB calibration owns the servos; never apply idle motion here.
                advance = False
                idle.pause()
                time.sleep(0.012)
                continue
            if not advance:
                advance = button.pressed()
            if not advance:
                idle.update(time.monotonic())
            if advance:
                idle.pause()
                clip = sequence.next_clip()
                if clip is None:
                    print("No audio performances available. Export from Sorting Hat Studio.")
                    advance = False
                else:
                    print("Playing:", clip.get("title", clip.get("id", "recording")))
                    # play_clip returns False if D9 is pressed during playback.
                    # That press is already debounced/consumed, so immediately
                    # play the NEXT recording without asking for another press.
                    finished = play_clip(clip, jaw, brow, button, audio, config, calibration)
                    advance = not finished
                    if finished:
                        print("Ready. Press D9 for the next performance.")
            time.sleep(0.02)
    finally:
        if audio:
            audio.deinit()
        if button:
            button.deinit()
        if jaw:
            jaw.home()
            jaw.deinit()
        if brow:
            brow.home()
            brow.deinit()

try:
    main()
except Exception as error:
    print("Sorting Hat stopped:", repr(error))
    raise
