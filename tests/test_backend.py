import os
from pathlib import Path
import re
import subprocess
import unittest
from uuid import UUID

BACKEND = Path(__file__).resolve().parents[1] / "backend"
STITCHED = "STITCHED_WIDE_ROAD_CAMERA"


def start(cameras, **changes):
  env = {"PATH": os.environ["PATH"], "CAMERAS": cameras, "STREAM_PASSWORD": "abc123", "COMMA_IP": "192.0.2.1", "ROAD_CORNERS": "0 0 1 0 0 1 1 1", **changes}
  return subprocess.run(["sh", BACKEND / "start.sh", "cat"], env=env, capture_output=True, text=True, check=False)


class SelectionTest(unittest.TestCase):
  def test_pulls_only_what_is_needed(self):
    cases = {
      "DRIVER_CAMERA": ({"driver"}, {"driver"}),
      "ROAD_CAMERA": ({"road"}, {"road"}),
      "WIDE_CAMERA": ({"wide"}, {"wide"}),
      "ROAD_CAMERA,WIDE_CAMERA,DRIVER_CAMERA": ({"road", "wide", "driver"}, {"road", "wide", "driver"}),
      STITCHED: ({"road", "wide"}, {"wide", "stitched"}),
      f"{STITCHED},DRIVER_CAMERA": ({"road", "wide", "driver"}, {"wide", "stitched", "driver"}),
      f"{STITCHED},WIDE_CAMERA,ROAD_CAMERA,DRIVER_CAMERA": ({"road", "wide", "driver"}, {"road", "wide", "stitched", "driver"}),
    }
    for cameras, (feeds, exposed) in cases.items():
      with self.subTest(cameras):
        config = start(cameras).stdout
        self.assertEqual(sorted(re.findall(r'"rtsp://comma:abc123@192\.0\.2\.1:8554/(\w+)"', config)), sorted(feeds))
        paths = re.findall(r"^  ([\w-]+):$", config.partition("\npaths:\n")[2], re.MULTILINE)
        self.assertEqual(sorted(paths), sorted({f"feed-{name}" for name in feeds} | exposed))
        self.assertEqual("stitch.sh" in config, STITCHED in cameras)

  def test_refuses_bad_settings(self):
    cases = {
      "separated by commas": start(""),
      "without spaces": start("ROAD_CAMERA, WIDE_CAMERA"),
      "Unknown camera FRONT_CAMERA": start("FRONT_CAMERA"),
      "letters and numbers": start("ROAD_CAMERA", STREAM_PASSWORD='a"b'),
      "8 numbers": start(STITCHED, ROAD_CORNERS="0 0 1"),
    }
    for message, result in cases.items():
      with self.subTest(message):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertEqual(result.stdout, "")
    self.assertEqual(start("ROAD_CAMERA", ROAD_CORNERS="").returncode, 0)


class CameraTest(unittest.TestCase):
  def describe(self, name, number="1"):
    env = {"PATH": os.environ["PATH"], "COMMA_NUMBER": number, "ADDRESS": "192.0.2.9", "STREAM_WIDTH": "1280", "STITCH_HEIGHT": "2160", "STITCH_BITRATE": "8000"}
    return subprocess.run(["sh", BACKEND / "camera.sh", name, "cat"], env=env, capture_output=True, text=True, check=False)

  def test_each_camera_is_its_own_device(self):
    configs = [self.describe(name, number).stdout for number in "12" for name in ("driver", "road", "wide", "stitched")]
    self.assertEqual(len({str(UUID(re.search(r"uuid: (\S+)", config)[1])) for config in configs}), 8)
    self.assertTrue(all("hostname: 192.0.2.9\n" in config for config in configs))
    self.assertIn("highQuality: {rtsp: /driver, width: 1280, height: 720,", configs[0])
    self.assertIn("highQuality: {rtsp: /stitched, width: 3840, height: 2160,", configs[3])
    self.assertIn("lowQuality: {rtsp: /wide, width: 1280, height: 720,", configs[3])
    self.assertNotEqual(self.describe("trunk").returncode, 0)


if __name__ == "__main__":
  unittest.main()
