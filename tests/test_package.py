import asyncio
from itertools import count
from pathlib import Path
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

from stream_to_nvr import geometry, hooks, rtsp, service, tunnel  # noqa: E402
from openpilot.cereal import messaging  # noqa: E402
from openpilot.common.transformations.camera import DEVICE_CAMERAS  # noqa: E402
from openpilot.starpilot.schema_cache import put_cache  # noqa: E402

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


class RtspTest(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.raw, cls.frames = encode()

  def serve(self, frames):
    server = rtsp.Server(("127.0.0.1", 0), {"road": lambda: iter(frames)}, {"road": lambda: "0.1 0.2"})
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

  def test_title_reaches_the_backend(self):
    url = f"rtsp://comma:{PASSWORD}@127.0.0.1:{self.serve(self.frames).server_address[1]}/road"
    title = run("ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-show_entries", "format_tags=title", "-of", "default=nw=1:nk=1", url)
    self.assertEqual(title.stdout.decode().strip(), "0.1 0.2")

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

  def write(self, raw):
    file = tempfile.NamedTemporaryFile(suffix=".h264")
    self.addCleanup(file.close)
    file.write(raw)
    file.flush()
    return file.name


class ServiceTest(unittest.TestCase):
  def setUp(self):
    FakeParams.values = {}
    self.device = SimpleNamespace(started=False, networkType="wifi", networkMetered=False, deviceType="mici")
    self.panda = SimpleNamespace(ignitionLine=False, ignitionCan=False)
    data = {"deviceState": self.device, "pandaStates": [self.panda], "narrowRoadCameraState": SimpleNamespace(sensor="os04c10")}
    sm = type("Messages", (), {"update": lambda s, t: None, "all_checks": lambda s, services: True, "__getitem__": lambda s, k: data[k]})()
    server = SimpleNamespace(password=None, viewers=set(), last_request=time.monotonic())
    self.tunnel = SimpleNamespace(error=None, run=mock.Mock())
    self.context = SimpleNamespace(params=FakeParams(), sm=sm, server=server, tunnel=self.tunnel, secret=lambda key: PASSWORD,
                                   settings={"server": "home.example:7001", "cellular": False, "driving": False})
    lease = mock.patch.object(service.camera_request, "request")
    self.lease = lease.start()
    self.addCleanup(lease.stop)

  def tick(self):
    status = service.handle("tick", {}, self.context)["status"]
    running = FakeParams.values.get("IsLiveStreaming", False)
    self.assertEqual(self.lease.called, running)
    return status, running

  def test_runs_for_a_connected_recorder(self):
    self.assertEqual(self.tick(), ("Sending 0 streams", True))
    self.assertEqual(FakeParams.values["LivestreamEncoderBitrate"], service.BITRATE)
    self.tunnel.run.assert_called_once_with(tunnel.tunnel_config("home.example:7001", PASSWORD, service.PORT))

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
    with mock.patch.object(service, "network_status", lambda device: status):
      return self.tick()

  def test_cellular_uses_a_lower_bitrate(self):
    self.assertEqual(self.on_cellular(), ("Sending 0 streams", True))
    self.assertEqual(FakeParams.values["LivestreamEncoderBitrate"], service.CELLULAR_BITRATE)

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

  def test_shows_why_the_tunnel_is_down(self):
    self.context.server.last_request = float("-inf")
    self.tunnel.error = "connection refused"
    self.assertEqual(self.tick(), ("connection refused", False))

  def test_sends_road_corners(self):
    camera = messaging.new_message("narrowRoadCameraState")
    camera.narrowRoadCameraState.sensor = "os04c10"
    saved = messaging.new_message("extrinsicsCalibration")
    saved.extrinsicsCalibration.wideFromDeviceEuler = [0.0, -0.02, 0.0]
    expected = DEVICE_CAMERAS["mici", "os04c10"]
    with mock.patch.object(service.HARDWARE, "get_device_type", return_value="mici"), mock.patch.object(service.messaging, "sub_sock"), \
         mock.patch.object(service.messaging, "recv_one", return_value=camera) as received:
      self.assertEqual(service.corners(FakeParams()), geometry.road_corners(expected, [0.0, 0.0, 0.0]))
      put_cache(FakeParams(), "CalibrationParams", saved, block=True)
      self.assertEqual(service.corners(FakeParams()), geometry.road_corners(expected, [0.0, -0.02, 0.0]))
      received.return_value = None
      with self.assertRaises(TimeoutError):
        service.corners(FakeParams())

  def test_cameras_stay_off(self):
    cases = {
      "password": lambda: setattr(self.context, "secret", lambda key: None),
      "car is on": lambda: setattr(self.panda, "ignitionCan", True),
      "backend address": lambda: self.context.settings.update(server=""),
      "unmetered": lambda: setattr(self.device, "networkMetered", True),
      "Waiting for": lambda: setattr(self.device, "networkType", "none"),
      "NVR": lambda: setattr(self.context.server, "last_request", float("-inf")),
    }
    for expected, change in cases.items():
      with self.subTest(expected):
        self.setUp()
        change()
        status, running = self.tick()
        self.assertIn(expected, status)
        self.assertFalse(running)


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


class GeometryTest(unittest.TestCase):
  def test_level_cameras_center_the_road_view(self):
    corners = [float(value) for value in geometry.road_corners(DEVICE_CAMERAS["mici", "os04c10"], [0.0, 0.0, 0.0]).split()]
    low, high = 0.5 - 567 / 1522 / 2, 0.5 + 567 / 1522 / 2
    for actual, expected in zip(corners, [low, low, high, low, low, high, high, high], strict=True):
      self.assertAlmostEqual(actual, expected, places=4)

  def test_tilted_wide_camera_moves_the_road_view_down(self):
    corners = [float(value) for value in geometry.road_corners(DEVICE_CAMERAS["mici", "os04c10"], [0.0, -0.02, 0.0]).split()]
    self.assertAlmostEqual(sum(corners[1::2]) / 4, 0.5 + 0.02 * (1 + (760 / 2 / 1141.5) ** 2) * 425.25 / 760, places=4)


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
