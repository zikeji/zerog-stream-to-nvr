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

  def put(self, key, value):
    self.values[key] = value

  put_bool = put


params_module = ModuleType("openpilot.common.params")
params_module.Params = FakeParams
sys.modules.setdefault("openpilot.common.params", params_module)
package = ModuleType("stream_to_nvr")
package.__path__ = [str(EXTENSION)]
sys.modules["stream_to_nvr"] = package

from stream_to_nvr import geometry, hooks, rtsp, service  # noqa: E402
from openpilot.cereal import messaging  # noqa: E402
from openpilot.common.transformations.camera import DEVICE_CAMERAS  # noqa: E402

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
    server = rtsp.Server(("127.0.0.1", 0), {"road": lambda: iter(frames)})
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
    self.context = SimpleNamespace(params=FakeParams(), sm=sm, server=server, secret=lambda key: PASSWORD)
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

  def test_reports_road_corners(self):
    self.assertEqual(service.handle("tick", {}, self.context)["corners"], "Waiting for calibration")
    saved = messaging.new_message("extrinsicsCalibration")
    saved.extrinsicsCalibration.wideFromDeviceEuler = [0.0, -0.02, 0.0]
    FakeParams.values["CalibrationParams"] = saved.to_bytes()
    corners = service.handle("tick", {}, self.context)["corners"]
    self.assertEqual(corners, geometry.road_corners(DEVICE_CAMERAS["mici", "os04c10"], [0.0, -0.02, 0.0]))
    self.assertLessEqual(len(corners), 128)

  def test_cameras_stay_off(self):
    cases = {
      "password": lambda: setattr(self.context, "secret", lambda key: None),
      "car is on": lambda: setattr(self.panda, "ignitionCan", True),
      "unmetered": lambda: setattr(self.device, "networkMetered", True),
      "NVR": lambda: setattr(self.context.server, "last_request", float("-inf")),
    }
    for expected, change in cases.items():
      with self.subTest(expected):
        self.setUp()
        change()
        status, running = self.tick()
        self.assertIn(expected, status)
        self.assertFalse(running)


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
