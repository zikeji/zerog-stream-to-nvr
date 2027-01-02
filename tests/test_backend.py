import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import HTTPDigestAuthHandler, build_opener
from uuid import UUID

BACKEND = Path(__file__).resolve().parents[1] / "backend"


def start(cameras, **changes):
  env = {"PATH": os.environ["PATH"], "CAMERAS": cameras, "STREAM_PASSWORD": "abc123", **changes}
  return subprocess.run(["sh", BACKEND / "start.sh", "cat"], env=env, capture_output=True, text=True, check=False)


class SelectionTest(unittest.TestCase):
  def test_pulls_only_what_is_needed(self):
    cases = {
      "DRIVER_CAMERA": ["driver"],
      "ROAD_CAMERA": ["road"],
      "WIDE_CAMERA": ["wide"],
      "ROAD_CAMERA,WIDE_CAMERA,DRIVER_CAMERA": ["driver", "road", "wide"],
    }
    for cameras, expected in cases.items():
      with self.subTest(cameras):
        config = start(cameras).stdout
        self.assertEqual(re.findall(r'"rtsp://comma:abc123@tunnel:8554/(\w+)"', config), expected)
        paths = re.findall(r"^  ([\w-]+):$", config.partition("\npaths:\n")[2], re.MULTILINE)
        self.assertEqual(paths, expected)

  def test_boosts_only_the_driver_camera(self):
    plain = start("ROAD_CAMERA,DRIVER_CAMERA").stdout
    self.assertEqual(start("ROAD_CAMERA,DRIVER_CAMERA", AUDIO_BOOST="0").stdout, plain)
    self.assertNotIn("ffmpeg", plain)
    self.assertNotIn("user: any", plain)
    boosted = start("ROAD_CAMERA,DRIVER_CAMERA", AUDIO_BOOST="12").stdout
    self.assertEqual(re.findall(r"^  ([\w-]+):$", boosted.partition("\npaths:\n")[2], re.MULTILINE), ["driver-original", "driver", "road"])
    self.assertIn("volume=12dB", boosted)

  def test_refuses_bad_settings(self):
    cases = {
      "separated by commas": start(""),
      "without spaces": start("ROAD_CAMERA, WIDE_CAMERA"),
      "Unknown camera FRONT_CAMERA": start("FRONT_CAMERA"),
      "letters and numbers": start("ROAD_CAMERA", STREAM_PASSWORD='a"b'),
      "whole number of decibels": start("DRIVER_CAMERA", AUDIO_BOOST="loud"),
      "like 10": start("DRIVER_CAMERA", AUDIO_BOOST="100"),
    }
    for message, result in cases.items():
      with self.subTest(message):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertEqual(result.stdout, "")


class CameraTest(unittest.TestCase):
  def describe(self, name, number="1"):
    env = {"PATH": os.environ["PATH"], "COMMA_NUMBER": number, "ADDRESS": "192.0.2.9", "STREAM_WIDTH": "1280"}
    return subprocess.run(["sh", BACKEND / "camera.sh", name, "cat"], env=env, capture_output=True, text=True, check=False)

  def test_each_camera_is_its_own_device(self):
    configs = [self.describe(name, number).stdout for number in "12" for name in ("driver", "road", "wide")]
    self.assertEqual(len({str(UUID(re.search(r"uuid: (\S+)", config)[1])) for config in configs}), 6)
    self.assertTrue(all("hostname: 192.0.2.9\n" in config for config in configs))
    self.assertIn("highQuality: {rtsp: /driver, width: 1280, height: 720,", configs[0])
    self.assertNotEqual(self.describe("trunk").returncode, 0)


class SnapshotTest(unittest.TestCase):
  SERVE = """
    const server = {config: {name: 'CommaRoad', target: {hostname: 'video', ports: {rtsp: 8554}}, highQuality: {rtsp: '/road'}}};
    require(process.argv[1])(server);
    require('http').createServer(server.listen).listen(0, '127.0.0.1', function () { console.log(this.address().port); });
  """

  def serve(self, ffmpeg):
    folder = tempfile.TemporaryDirectory()
    self.addCleanup(folder.cleanup)
    fake = Path(folder.name) / "ffmpeg"
    fake.write_text(f"#!/bin/sh\n{ffmpeg}\n")
    fake.chmod(0o755)
    env = {"PATH": f"{folder.name}:{os.environ['PATH']}", "STREAM_PASSWORD": "abc123"}
    command = ["node", "-e", self.SERVE, BACKEND / "snapshot.js"]
    server = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    self.addCleanup(server.communicate)
    self.addCleanup(server.kill)
    self.url = f"http://127.0.0.1:{server.stdout.readline().strip()}/snapshot.png"
    return server

  def fetch(self, *login):
    opener = build_opener()
    if login:
      digest = HTTPDigestAuthHandler()
      digest.add_password("zerog-stream-to-nvr", self.url, *login)
      opener.add_handler(digest)
    return opener.open(self.url, timeout=10)

  def test_shows_the_camera_only_to_the_nvr(self):
    self.serve('echo "$@"')
    with self.fetch("comma", "abc123") as picture:
      self.assertEqual(picture.headers["Content-Type"], "image/jpeg")
      self.assertIn(b"-i rtsp://comma:abc123@video:8554/road ", picture.read())
    for login in ((), ("comma", "wrong"), ("admin", "abc123")):
      with self.subTest(login):
        with self.assertRaises(HTTPError) as refused:
          self.fetch(*login)
        self.assertEqual(refused.exception.code, 401)
        refused.exception.close()

  def test_a_failed_snapshot_keeps_the_password_out_of_the_log(self):
    for ffmpeg in ("exit 1", "exit 0"):
      with self.subTest(ffmpeg):
        server = self.serve(ffmpeg)
        with self.assertRaises(HTTPError) as failed:
          self.fetch("comma", "abc123")
        self.assertEqual(failed.exception.code, 503)
        failed.exception.close()
        server.kill()
        log = server.stderr.read()
        self.assertIn("CommaRoad snapshot failed", log)
        self.assertNotIn("abc123", log)


if __name__ == "__main__":
  unittest.main()
