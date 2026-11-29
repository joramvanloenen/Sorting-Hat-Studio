"""CPython-only logic tests for the Feather CircuitPython player.

The firmware executes main() at import time on the board. To avoid touching
GPIO in CI, extract pure functions and small classes using the AST.
"""
import ast
import pathlib
import random
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = ROOT / "feather-rp2040" / "code.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"), filename=str(SOURCE))
WANTED = {
    "clamp", "ease", "sample_track", "ClipSequencer",
    "Servo", "TriggerButton", "play_clip", "CalibrationPort",
    "idle_value", "IdleMotion",
}


class FakeTime:
    now = 0.0

    @classmethod
    def monotonic(cls):
        return cls.now

    @classmethod
    def sleep(cls, dt):
        cls.now += dt


class FakePWM:
    def __init__(self, pin, *, frequency, duty_cycle):
        self.pin = pin
        self.frequency = frequency
        self.duty_cycle = duty_cycle
        self.removed = False

    def deinit(self):
        self.removed = True


class FakePin:
    value = True

    def __init__(self, pin):
        self.ident = pin
        self.value = True

    def deinit(self):
        pass


ENV = {
    "random": random,
    "time": FakeTime,
    "pwmio": types.SimpleNamespace(PWMOut=FakePWM),
    "board": types.SimpleNamespace(D4="pin4", D5="pin5", D9="pin9"),
    "digitalio": types.SimpleNamespace(
        DigitalInOut=FakePin,
        Direction=types.SimpleNamespace(INPUT="input"),
        Pull=types.SimpleNamespace(UP="up"),
    ),
    "gc": types.SimpleNamespace(collect=lambda: None),
    "json": __import__("json"),
    "math": __import__("math"),
    "usb_cdc": types.SimpleNamespace(data=None),
}
extract = ast.Module(
    body=[node for node in TREE.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in WANTED],
    type_ignores=[],
)
exec(compile(extract, str(SOURCE), "exec"), ENV)
clamp, sample_track, ClipSequencer = (ENV[x] for x in ("clamp", "sample_track", "ClipSequencer"))


class MotionTests(unittest.TestCase):
    def test_linear_and_endpoints(self):
        keys = [
            {"t": 0, "v": 0.2, "ease": "linear"},
            {"t": 2, "v": 0.8, "ease": "linear"},
        ]
        self.assertAlmostEqual(sample_track(keys, -1), 0.2)
        self.assertAlmostEqual(sample_track(keys, 1), 0.5)
        self.assertAlmostEqual(sample_track(keys, 3), 0.8)

    def test_smooth_hold_and_duplicate_times(self):
        smooth = [
            {"t": 0, "v": 0, "ease": "smooth"},
            {"t": 1, "v": 1, "ease": "linear"},
        ]
        self.assertAlmostEqual(sample_track(smooth, 0.25), 0.15625)
        smooth[0]["ease"] = "hold"
        self.assertEqual(sample_track(smooth, 0.75), 0)
        duplicates = [
            {"t": 0, "v": 0.1, "ease": "linear"},
            {"t": 0, "v": 0.3, "ease": "linear"},
            {"t": 1, "v": 1, "ease": "linear"},
        ]
        self.assertTrue(0 <= sample_track(duplicates, 0.5) <= 1)
        self.assertEqual(sample_track([], 0.5, 0.42), 0.42)

    def test_next_button_press_cycles_clips_in_list_order(self):
        project = {"clips": [
            {"id": "intro", "audio": "audio/intro.wav"},
            {"id": "blank", "audio": None},
            {"id": "middle", "audio": "audio/middle.wav"},
            {"id": "last", "audio": "audio/last.wav"}
        ]}
        player = ClipSequencer(project)
        self.assertEqual(len(player.clips), 3)
        self.assertEqual(
            [player.next_clip()["id"] for _ in range(7)],
            ["intro", "middle", "last", "intro", "middle", "last", "intro"]
        )

    def test_empty_project_does_not_play_a_placeholder(self):
        player = ClipSequencer({"clips": [{"id": "blank", "audio": None}]})
        self.assertEqual(player.clips, [])
        self.assertIsNone(player.next_clip())
        self.assertIsNone(ClipSequencer({"clips": []}).next_clip())

    def test_pressed_during_playback_requests_next_clip(self):
        FakeTime.now = 0
        jaw = ENV["Servo"]({"pin":"D4","min_us":1200,"max_us":1750,"rest":0.0})
        brow = ENV["Servo"]({"pin":"D5","min_us":1200,"max_us":1750,"rest":0.5})
        button = types.SimpleNamespace(pressed=lambda: True)
        clip = {"id":"a","duration":.2,"tracks":{"jaw":[],"brow":[]}}
        finished = ENV["play_clip"](clip,jaw,brow,button,None,{"audio_offset_ms":0})
        self.assertFalse(finished)
        self.assertEqual(jaw.pwm.duty_cycle, int(1200 * 65535 / 20000))
        self.assertEqual(brow.pwm.duty_cycle, int((1200 + .5 * 550) * 65535 / 20000))

    def test_pwm_conservative_mapping_and_inversion(self):
        cfg = {"pin": "D4", "rest": 0.0, "min_us": 1200, "max_us": 1750, "invert": False}
        servo = ENV["Servo"](cfg)
        self.assertEqual(servo.pwm.frequency, 50)
        self.assertEqual(servo.pwm.duty_cycle, int(1200 * 65535 / 20000))
        servo.set(1.0)
        self.assertEqual(servo.pwm.duty_cycle, int(1750 * 65535 / 20000))
        servo.invert = True
        servo.set(0.0)
        self.assertEqual(servo.pwm.duty_cycle, int(1750 * 65535 / 20000))
        servo.deinit()
        self.assertTrue(servo.pwm.removed)

    def test_raw_calibration_pwm_and_gain(self):
        servo = ENV["Servo"]({"pin": "D4", "min_us": 1200, "max_us": 1750,
                              "rest": 0.0, "gain": 1.5})
        servo.set(0.5)
        self.assertEqual(servo.pwm.duty_cycle, int((1200 + 0.75 * 550) * 65535 / 20000))
        servo.set_pulse_us(1650)
        self.assertEqual(servo.pwm.duty_cycle, int(1650 * 65535 / 20000))
        servo.set_pulse_us(3000)
        self.assertEqual(servo.pwm.duty_cycle, int(2100 * 65535 / 20000))

    def test_live_calibration_usb_protocol_and_disconnect(self):
        class FakeSerial:
            connected = True
            timeout = None
            def __init__(self):
                self.input = bytearray()
                self.output = bytearray()
            @property
            def in_waiting(self):
                return len(self.input)
            def read(self, n):
                data = bytes(self.input[:n])
                del self.input[:n]
                return data
            def write(self, data):
                self.output.extend(data)
                return len(data)

        serial = FakeSerial()
        ENV["usb_cdc"].data = serial
        config = {"jaw": {"pin": "D4", "min_us": 1200, "max_us": 1750},
                  "brow": {"pin": "D5", "min_us": 1200, "max_us": 1750, "rest": 0.5}}
        jaw = ENV["Servo"](config["jaw"])
        brow = ENV["Servo"](config["brow"])
        port = ENV["CalibrationPort"](config, jaw, brow)
        serial.input.extend(b"HELLO\nBEGIN\nMOVE jaw 1650\n")
        self.assertTrue(port.poll())
        self.assertEqual(jaw.pwm.duty_cycle, int(1650 * 65535 / 20000))
        output = serial.output.decode()
        self.assertIn('"type": "hello"', output)
        self.assertIn('"type": "position"', output)
        serial.input.extend(b"END\n")
        self.assertFalse(port.poll())
        self.assertEqual(jaw.pwm.duty_cycle, int(1200 * 65535 / 20000))
        serial.input.extend(b"BEGIN\nMOVE brow 2100\n")
        self.assertTrue(port.poll())
        serial.connected = False
        self.assertFalse(port.poll())
        self.assertEqual(brow.pwm.duty_cycle, int((1200 + .5 * 550) * 65535 / 20000))
        ENV["usb_cdc"].data = None

    def test_audio_disabled_does_not_attempt_audio_decoder(self):
        FakeTime.now = 0
        cfg = {"audio_enabled": False, "audio_offset_ms": 0}
        jaw = ENV["Servo"]({"pin": "D4", "min_us": 1200, "max_us": 1750})
        brow = ENV["Servo"]({"pin": "D5", "min_us": 1200, "max_us": 1750})
        clip = {"id": "test", "duration": 0.06, "audio": "audio/test.mp3",
                "tracks": {"jaw": [{"t": 0, "v": 0.5}], "brow": []}}
        self.assertTrue(ENV["play_clip"](clip, jaw, brow,
                        types.SimpleNamespace(pressed=lambda: False), None, cfg))

    def test_idle_eyebrows_move_more_than_jaw_and_remain_bounded(self):
        idle_value = ENV["idle_value"]
        jaw_travel = []
        brow_travel = []
        for step in range(1200):
            t = step * 0.05
            jaw_travel.append(idle_value(0.0, 0.04, t, "jaw"))
            brow_travel.append(idle_value(0.5, 0.11, t, "brow"))
        self.assertTrue(all(0 <= v <= 0.04 for v in jaw_travel))
        self.assertTrue(all(0.39 <= v <= 0.61 for v in brow_travel))
        self.assertGreater(max(brow_travel) - min(brow_travel),
                           4 * (max(jaw_travel) - min(jaw_travel)))
        self.assertTrue(all(0.90 <= idle_value(1.0, 0.1, t, "brow") <= 1.0
                            for t in (0, 1, 5, 11, 28)))
        self.assertEqual(idle_value(0.4, 0.0, 5.0), 0.4)

    def test_idle_motion_pauses_and_can_be_disabled(self):
        jaw = ENV["Servo"]({"pin": "D4", "min_us": 1200, "max_us": 1750,
                            "rest": 0.0})
        brow = ENV["Servo"]({"pin": "D5", "min_us": 1200, "max_us": 1750,
                             "rest": 0.5})
        still_jaw = jaw.pwm.duty_cycle
        still_brow = brow.pwm.duty_cycle
        off = ENV["IdleMotion"]({"idle_motion": {"enabled": False}}, jaw, brow)
        off.update(1)
        self.assertEqual((jaw.pwm.duty_cycle, brow.pwm.duty_cycle),
                         (still_jaw, still_brow))
        on = ENV["IdleMotion"]({"idle_motion": {"enabled": True,
                               "jaw_amount": 0.04, "brow_amount": 0.11}}, jaw, brow)
        on.update(1)
        self.assertNotEqual(brow.pwm.duty_cycle, still_brow)
        moved = (jaw.pwm.duty_cycle, brow.pwm.duty_cycle)
        on.update(1.02)
        self.assertEqual((jaw.pwm.duty_cycle, brow.pwm.duty_cycle), moved)
        on.pause()
        on.update(1.02)
        self.assertEqual(on.last_frame, 1.02)

    def test_button_debounced_press_and_release(self):
        FakeTime.now = 0
        button = ENV["TriggerButton"]("D9")
        button.pin.value = False
        self.assertFalse(button.pressed())
        FakeTime.now = 0.046
        self.assertTrue(button.pressed())
        self.assertFalse(button.pressed())
        button.pin.value = True
        self.assertFalse(button.pressed())
        FakeTime.now = 0.100
        self.assertFalse(button.pressed())
        button.pin.value = False
        self.assertFalse(button.pressed())
        FakeTime.now = 0.160
        self.assertTrue(button.pressed())

    def test_silent_clip_runs_motion_and_returns_home(self):
        FakeTime.now = 0
        config = {"jaw": {"pin":"D4","min_us":1200,"max_us":1750,"rest":0.0},
                  "brow": {"pin":"D5","min_us":1200,"max_us":1750,"rest":0.5}}
        jaw = ENV["Servo"](config["jaw"])
        brow = ENV["Servo"](config["brow"])
        log = []
        old_jaw = jaw.set
        def record(value):
            log.append(value)
            old_jaw(value)
        jaw.set = record
        button = types.SimpleNamespace(pressed=lambda: False)
        clip = {"id":"intro","duration":0.15,"tracks":{
            "jaw":[{"t":0,"v":0,"ease":"linear"},{"t":0.1,"v":1,"ease":"linear"}],
            "brow":[{"t":0,"v":0.5,"ease":"linear"},{"t":0.1,"v":0.8,"ease":"linear"}]}}
        played = ENV["play_clip"](clip, jaw, brow, button, None, {"audio_offset_ms":0})
        self.assertTrue(played)
        self.assertTrue(any(v > 0 for v in log))
        self.assertEqual(log[-1], 0.0)


if __name__ == "__main__":
    unittest.main()
