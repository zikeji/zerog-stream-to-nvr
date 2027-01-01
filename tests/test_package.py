import asyncio
from itertools import count
import math
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock

EXTENSION = Path(__file__).resolve().parents[1] / "modules/zerog-stream-to-nvr/files/extension"


class FakeParams:
  values = {}

  def get(self, key):
    return self.values.get(key)

  def get_bool(self, key):
    return bool(self.values.get(key))

  def put(self, key, value, block=False):
    self.values[key] = value

  put_bool = put


params_module = ModuleType("openpilot.common.params")
params_module.Params = FakeParams
sys.modules.setdefault("openpilot.common.params", params_module)
package = ModuleType("stream_to_nvr")
package.__path__ = [str(EXTENSION)]
sys.modules["stream_to_nvr"] = package

from stream_to_nvr import hooks, microphone, rtsp, service, stream, tunnel  # noqa: E402

PASSWORD = "testpassword"
FPS = 20


def run(*args):
  return subprocess.run(args, capture_output=True, check=False, timeout=60)


def encode(frames=60):
  raw = run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate={FPS}", "-frames:v", str(frames), "-c:v", "libx264",
            "-preset", "veryfast", "-pix_fmt", "yuv420p", "-b:v", "5M", "-g", "5", "-bf", "0", "-x264-params", "aud=1:slices=1", "-f", "h264", "-").stdout
  units = raw.split(b"\0\0\0\1\x09")[1:]
  return raw, [rtsp.Frame(b"\0\0\0\1\x09" + unit, b"\x67" in unit[:16], i, i * 1_000_000_000 // FPS) for i, unit in enumerate(units)]


def frame_hashes(*source):
  result = run("ffmpeg", "-v", "error", *source, "-fps_mode", "passthrough", "-f", "framemd5", "-")
  return [line.split(",")[-1].strip() for line in result.stdout.decode().splitlines() if not line.startswith("#")], result.stderr.decode()


def tone(frequency):
  for chunk in count():
    time.sleep(0.05)
    yield struct.pack("<800h", *(round(16000 * math.sin(2 * math.pi * frequency * (chunk * 800 + i) / microphone.SAMPLE_RATE)) for i in range(800)))


class RtspTest(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.raw, cls.frames = encode()

  def serve(self, frames, microphones=None):
    server = rtsp.Server(("127.0.0.1", 0), {"road": lambda: iter(frames)}, microphones or {})
    server.password = PASSWORD
    threading.Thread(target=server.serve_forever, daemon=True).start()
    self.addCleanup(server.server_close)
    self.addCleanup(server.shutdown)
    return server

  def pull(self, server, password=PASSWORD, path="road", transport="tcp"):
    return frame_hashes("-rtsp_transport", transport, "-i", f"rtsp://comma:{password}@127.0.0.1:{server.server_address[1]}/{path}")

  def test_every_frame_survives(self):
    expected, _ = frame_hashes("-f", "h264", "-i", self.write(self.raw))
    received, errors = self.pull(self.serve(self.frames))
    self.assertEqual(len(expected), len(self.frames))
    self.assertGreater(max(len(frame.data) for frame in self.frames), rtsp.MAX_PAYLOAD)
    self.assertEqual(errors, "")
    self.assertEqual(received, expected)

  def test_waits_for_a_keyframe_after_a_gap(self):
    expected, _ = frame_hashes("-f", "h264", "-i", self.write(self.raw))
    received, errors = self.pull(self.serve([*self.frames[:7], *self.frames[8:]]))
    self.assertEqual(errors, "")
    self.assertEqual(received, expected[:7] + expected[10:])

  def test_rejects(self):
    server = self.serve(self.frames)
    self.assertIn("401", self.pull(server, password="wrong")[1])
    self.assertIn("404", self.pull(server, path="trunk")[1])
    self.assertIn("461", self.pull(server, transport="udp")[1])
    server.password = None
    self.assertIn("401", self.pull(server, password="None")[1])
    self.assertIn("503", self.pull(self.serve([]))[1])

  def paced(self):
    for frame in self.frames:
      time.sleep(1 / FPS)
      yield frame

  def test_carries_the_microphone(self):
    server = self.serve(self.paced(), {"road": lambda stopped: microphone.aac_frames(tone(440))})
    server.audio = True
    sound = run("ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i", f"rtsp://comma:{PASSWORD}@127.0.0.1:{server.server_address[1]}/road",
                "-map", "0:a", "-t", "1.5", "-f", "s16le", "-")
    self.assertEqual(sound.stderr.decode(), "")
    samples = struct.unpack(f"<{len(sound.stdout) // 2}h", sound.stdout)[-microphone.SAMPLE_RATE:]
    self.assertEqual(len(samples), microphone.SAMPLE_RATE)
    rising = sum(a < 0 <= b for a, b in zip(samples, samples[1:], strict=False))
    self.assertAlmostEqual(rising, 440, delta=5)
    self.assertGreater(max(samples), 8000)

  def test_reconnects_after_a_long_silence(self):
    with mock.patch.object(microphone, "MAX_GAP_SECONDS", 0.5):
      sound = tone(440)
      chunks = (chunk for i, chunk in enumerate(sound) if i != 20 or time.sleep(1) is None)
      viewer = SimpleNamespace(server=SimpleNamespace(microphones={"driver": lambda stopped: microphone.aac_frames(chunks)}, audio=True),
                               camera="driver", stopped=threading.Event(), send=mock.Mock(), hang_up=mock.Mock())
      rtsp.Handler.stream_audio(viewer)
    self.assertGreater(viewer.send.call_count, 8)
    viewer.hang_up.assert_called_once_with()

  def test_microphone_stays_closed_when_off(self):
    listen = mock.Mock()
    server = self.serve(self.frames, {"road": listen})
    self.assertEqual(self.pull(server)[1], "")
    listen.assert_not_called()
    self.assertNotIn("audio", rtsp.describe("road", self.frames[0], False))

  def test_reconnects_when_audio_changes(self):
    server = self.serve([], {"driver": None})
    server.viewers = [SimpleNamespace(camera=camera, hang_up=mock.Mock()) for camera in ("driver", "road")]
    for audio in (False, True, True, False):
      server.offer_audio(audio)
    self.assertEqual({viewer.camera: viewer.hang_up.call_count for viewer in server.viewers}, {"driver": 2, "road": 0})

  def write(self, raw):
    file = tempfile.NamedTemporaryFile(suffix=".h264")
    self.addCleanup(file.close)
    file.write(raw)
    file.flush()
    return file.name


class StartupTest(unittest.TestCase):
  def test_answers_before_loading_openpilot(self):
    code = """
import sys
from types import ModuleType, SimpleNamespace
package = ModuleType("stream_to_nvr")
package.__path__ = [sys.argv[1]]
sys.modules["stream_to_nvr"] = package
from stream_to_nvr import service
context = SimpleNamespace()
print([service.handle(event, {}, context)["status"] for event in ("startup", "tick")], [name for name in sys.modules if name.startswith("openpilot")])
"""
    self.assertEqual(run(sys.executable, "-c", code, str(EXTENSION)).stdout.decode().strip(), "['Starting', 'Starting'] []")

  def test_starts_once_when_loaded(self):
    context, loaded = SimpleNamespace(), threading.Event()
    with mock.patch.object(service, "load", loaded.wait), mock.patch.object(stream, "start") as start, \
         mock.patch.object(stream, "tick", return_value={"status": "Sending 3 streams"}) as tick:
      self.assertEqual(service.handle("startup", {}, context)["status"], "Starting")
      start.assert_not_called()
      loaded.set()
      context.loading.join()
      self.assertEqual([service.handle("tick", {}, context)["status"] for _ in range(2)], ["Sending 3 streams"] * 2)
      start.assert_called_once_with(context)
      self.assertEqual(tick.call_count, 2)


class StreamTest(unittest.TestCase):
  def setUp(self):
    FakeParams.values = {}
    self.device = SimpleNamespace(started=False, networkType="wifi", networkMetered=False, deviceType="mici")
    self.panda = SimpleNamespace(ignitionLine=False, ignitionCan=False)
    data = {"deviceState": self.device, "pandaStates": [self.panda]}
    sm = type("Messages", (), {"update": lambda s, t: None, "all_checks": lambda s, services: True, "__getitem__": lambda s, k: data[k]})()
    server = SimpleNamespace(password=None, viewers=set(), last_request=time.monotonic(), offer_audio=mock.Mock())
    self.tunnel = SimpleNamespace(error=None, run=mock.Mock())
    self.context = SimpleNamespace(params=FakeParams(), sm=sm, server=server, tunnel=self.tunnel, secret=lambda key: PASSWORD,
                                   settings={"server": "home.example:7001", "cellular": False, "driving": False, "audio": False})
    lease = mock.patch.object(stream.camera_request, "request")
    self.lease = lease.start()
    self.addCleanup(lease.stop)
    self.interface = None
    for name, value in (("get_default_route_iface", lambda: self.interface or {"wifi": "wlan0", "cell4G": "ppp0"}.get(self.device.networkType)),
                        ("stay_on", lambda interface, config: {**config, "bound": interface})):
      patch = mock.patch.object(stream, name, value)
      patch.start()
      self.addCleanup(patch.stop)

  def tick(self):
    status = stream.tick(self.context)["status"]
    running = FakeParams.values.get("IsLiveStreaming", False)
    self.assertEqual(self.lease.called, running)
    return status, running

  def test_runs_for_a_connected_recorder(self):
    self.assertEqual(self.tick(), ("Sending 0 streams", True))
    self.assertEqual(FakeParams.values["LivestreamEncoderBitrate"], stream.BITRATE)
    self.tunnel.run.assert_called_once_with({**tunnel.tunnel_config("home.example:7001", PASSWORD, stream.PORT), "bound": "wlan0"})

  def test_drives_only_when_allowed(self):
    self.device.started = self.panda.ignitionLine = True
    self.assertEqual(self.tick(), ("Paused while the car is on", False))
    self.context.settings["driving"] = True
    self.assertEqual(self.tick(), ("Sending 0 streams", True))

  def on_cellular(self, *, allowed=True, metered=False, status=(True, False)):
    self.setUp()
    self.device.networkType, self.device.networkMetered = "cell4G", True
    self.context.settings["cellular"] = allowed
    FakeParams.values["GsmMetered"] = metered
    with mock.patch.object(stream, "network_status", lambda device: status):
      return self.tick()

  def test_cellular_uses_a_lower_bitrate(self):
    self.assertEqual(self.on_cellular(), ("Sending 0 streams", True))
    self.assertEqual(FakeParams.values["LivestreamEncoderBitrate"], stream.CELLULAR_BITRATE)

  def test_cellular_stays_off(self):
    cases = {
      "Waiting for Wi-Fi": {"allowed": False},
      "comma Prime": {"status": (True, True)},
      "Cellular Metered": {"metered": True},
      "Waiting for a network": {"status": (False, False)},
    }
    for expected, options in cases.items():
      with self.subTest(expected):
        status, running = self.on_cellular(**options)
        self.assertIn(expected, status)
        self.assertFalse(running)
        self.tunnel.run.assert_called_once_with(None)

  def test_audio_needs_both_toggles(self):
    for audio, recording, expected in ((True, True, True), (True, False, False), (False, True, False)):
      with self.subTest(audio=audio, recording=recording):
        self.setUp()
        self.context.settings["audio"] = audio
        FakeParams.values["RecordAudio"] = recording
        status, _ = self.tick()
        self.context.server.offer_audio.assert_called_once_with(expected)
        self.assertEqual("Microphone Recording" in status, audio and not recording)

  def test_shows_why_the_tunnel_is_down(self):
    self.context.server.last_request = float("-inf")
    self.tunnel.error = "connection refused"
    self.assertEqual(self.tick(), ("connection refused", False))

  def test_waits_when_the_interface_is_gone(self):
    with mock.patch.object(stream, "stay_on", side_effect=OSError):
      self.assertEqual(self.tick(), ("Waiting for a network", False))
    self.tunnel.run.assert_called_once_with(None)

  def test_cameras_stay_off(self):
    cases = {
      "password": lambda: setattr(self.context, "secret", lambda key: None),
      "car is on": lambda: setattr(self.panda, "ignitionCan", True),
      "backend address": lambda: self.context.settings.update(server=""),
      "unmetered": lambda: setattr(self.device, "networkMetered", True),
      "Waiting for": lambda: setattr(self.device, "networkType", "none"),
      "Waiting for a network": lambda: setattr(self, "interface", "ppp0"),
      "NVR": lambda: setattr(self.context.server, "last_request", float("-inf")),
    }
    for expected, change in cases.items():
      with self.subTest(expected):
        self.setUp()
        change()
        status, running = self.tick()
        self.assertIn(expected, status)
        self.assertFalse(running)
        if expected != "NVR":
          self.tunnel.run.assert_called_once_with(None)


class MicrophoneTest(unittest.TestCase):
  def setUp(self):
    self.stopped = threading.Event()
    self.panda = SimpleNamespace(ignitionLine=False, ignitionCan=False)
    data = {"deviceState": SimpleNamespace(started=False), "pandaStates": [self.panda]}
    self.seen = dict.fromkeys(data, True)
    sm = type("Messages", (), {"update": lambda s, t: time.sleep(t / 1000), "__getitem__": lambda s, k: data[k], "seen": self.seen})
    for target, name, value in ((microphone.messaging, "SubMaster", lambda services: sm()), (microphone, "RECORD", ["cat", "/dev/zero"])):
      patch = mock.patch.object(target, name, value)
      patch.start()
      self.addCleanup(patch.stop)

  def test_lets_go_without_being_read(self):
    for change in (lambda: setattr(self.panda, "ignitionLine", True), lambda: self.stopped.set()):
      self.setUp()
      sound = microphone.record_parked(self.stopped)
      self.assertEqual(len(next(sound)), microphone.CHUNK_BYTES)
      recorder = sound.gi_frame.f_locals["recorder"]
      self.assertIsNone(recorder.poll())
      change()
      recorder.wait(1)

  def test_lets_go_when_nobody_listens(self):
    sound = microphone.record_parked(self.stopped)
    next(sound)
    recorder = sound.gi_frame.f_locals["recorder"]
    sound.close()
    self.assertIsNotNone(recorder.poll())

  def test_follows_the_drive(self):
    def wait(seconds):
      waits.append(self.seen["pandaStates"])
      self.seen["pandaStates"] = len(waits) > 1
      return len(waits) > 3

    waits = []
    with mock.patch.object(self.stopped, "wait", wait), \
         mock.patch.object(microphone, "follow_drive", lambda stopped: iter([b"drive"])), \
         mock.patch.object(microphone, "record_parked", lambda stopped: iter([b"parked"])):
      sound = microphone.microphone(self.stopped)
      self.assertEqual(next(sound), b"parked")
      self.assertEqual(len(waits), 2)
      self.panda.ignitionCan = True
      self.assertEqual(list(sound), [b"drive"])


FAKE_FRPC = """#!/bin/sh
cat "$2" > /dev/null
echo "[I] login to server success"
echo "[W] [client/service.go:1] connect to server error: $(cat "$2" | tr -dc a-z0-9:.)" | cut -c1-200
exec sleep 60
"""


class TunnelTest(unittest.TestCase):
  def setUp(self):
    folder = tempfile.TemporaryDirectory()
    self.addCleanup(folder.cleanup)
    self.frpc = Path(folder.name) / "frpc"
    self.frpc.write_text(FAKE_FRPC)
    self.frpc.chmod(0o755)
    patch = mock.patch.object(tunnel, "bundled_frpc_path", lambda: str(self.frpc))
    patch.start()
    self.addCleanup(patch.stop)
    self.tunnel = tunnel.Tunnel()
    self.addCleanup(self.tunnel.run, None)

  def wait_for(self, condition):
    deadline = time.monotonic() + 10
    while not condition():
      self.assertLess(time.monotonic(), deadline)
      time.sleep(0.02)

  def test_reads_the_address(self):
    cases = {
      "example.com": ("example.com", 7000), " example.com:7001 ": ("example.com", 7001),
      "https://example.com:7001/": ("example.com", 7001), "[2001:db8::1]:7001": ("2001:db8::1", 7001),
    }
    for address, expected in cases.items():
      with self.subTest(address):
        config = tunnel.tunnel_config(address, PASSWORD, 8554)
        self.assertEqual((config["serverAddr"], config["serverPort"]), expected)
    for address in ("", " ", ":7000", "example.com:port", "example.com:70000"):
      with self.subTest(address), self.assertRaises(ValueError):
        tunnel.tunnel_config(address, PASSWORD, 8554)

  def test_stays_on_one_interface(self):
    config = tunnel.tunnel_config("example.com", PASSWORD, 8554)
    self.assertEqual(tunnel.stay_on("lo", config)["transport"], {**config["transport"], "connectServerLocalIP": "127.0.0.1"})
    self.assertNotIn("connectServerLocalIP", config["transport"])
    for interface in ("", "missing0"):
      with self.subTest(interface), self.assertRaises(OSError):
        tunnel.stay_on(interface, config)

  def test_runs_until_told_otherwise(self):
    config = {"serveraddr": "one"}
    self.tunnel.run(config)
    first = self.tunnel.process
    self.wait_for(lambda: self.tunnel.error)
    self.assertEqual(self.tunnel.error, "connect to server error: serveraddr:one")
    self.tunnel.run(dict(config))
    self.assertIs(self.tunnel.process, first)
    self.tunnel.run({"serveraddr": "two"})
    self.assertIsNotNone(first.poll())
    second = self.tunnel.process
    second.kill()
    second.wait()
    self.tunnel.run({"serveraddr": "two"})
    self.assertIsNot(self.tunnel.process, second)
    third = self.tunnel.process
    self.tunnel.run(None)
    self.assertIsNotNone(third.poll())

  def test_stops_when_the_service_is_killed(self):
    code = """
import json, sys, time
sys.path.insert(0, sys.argv[1])
import tunnel
tunnel.bundled_frpc_path = lambda: sys.argv[2]
running = tunnel.Tunnel()
running.run({})
while not running.error:
  time.sleep(0.02)
print(running.process.pid, flush=True)
time.sleep(60)
"""
    owner = subprocess.Popen([sys.executable, "-c", code, str(EXTENSION), str(self.frpc)], stdout=subprocess.PIPE, text=True)
    self.addCleanup(owner.stdout.close)
    child = int(owner.stdout.readline())
    owner.kill()
    owner.wait()
    self.wait_for(lambda: not Path(f"/proc/{child}").exists() or "\nState:\tZ" in Path(f"/proc/{child}/status").read_text())


class HookTest(unittest.TestCase):
  def test_holds_until_the_lease_ends(self):
    async def scenario():
      state = SimpleNamespace(teardown=None)
      stock, calls = [], count()
      done = asyncio.Event()

      def schedule_teardown(*args, **kwargs):
        next(calls)
        return hooks.hold_open(lambda *a, **k: (stock.append(a), done.set()), {}, *args, **kwargs)

      webrtc, webrtcd = ModuleType("openpilot.system.webrtc"), SimpleNamespace(schedule_teardown=schedule_teardown)
      webrtc.webrtcd = webrtcd
      leases = iter((True, True, False))
      with mock.patch.dict(sys.modules, {"openpilot.system.webrtc": webrtc, "openpilot.system.webrtc.webrtcd": webrtcd}), \
           mock.patch.object(hooks, "RECHECK_SECONDS", 0.01), \
           mock.patch.object(hooks.camera_request, "requested", lambda: next(leases)):
        schedule_teardown(state, 30.0)
        self.assertEqual(stock, [])
        await asyncio.wait_for(done.wait(), 2)
      self.assertEqual((stock, next(calls)), ([(state,)], 3))

    asyncio.run(scenario())


if __name__ == "__main__":
  unittest.main()
