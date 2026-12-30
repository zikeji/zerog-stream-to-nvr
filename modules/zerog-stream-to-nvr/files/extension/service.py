from functools import partial
import threading
import time

from openpilot.cereal import log, messaging
from openpilot.common.params import Params
from openpilot.common.transformations.camera import DEVICE_CAMERAS
from openpilot.starpilot.galaxy import camera_request
from openpilot.starpilot.software.zerog_policy import unmetered

from .geometry import road_corners
from .rtsp import Frame, Server

PORT = 8554
BITRATE = 1_500_000
FRAME_TIMEOUT_MS = 5000
IDLE_SECONDS = 60
V4L2_BUF_FLAG_KEYFRAME = 0x8
VEHICLE_STATE = ["deviceState", "pandaStates"]
CAMERAS = {
  "road": "livestreamNarrowRoadEncodeData",
  "wide": "livestreamWideRoadEncodeData",
  "driver": "livestreamCabinEncodeData",
}


def frames(topic):
  sock = messaging.sub_sock(topic, timeout=FRAME_TIMEOUT_MS)
  while (message := messaging.recv_one(sock)) is not None:
    encoded = getattr(message, topic)
    index = encoded.idx
    yield Frame(encoded.header + encoded.data, bool(index.flags & V4L2_BUF_FLAG_KEYFRAME), index.encodeId, index.timestampEof)


def blocker(sm):
  sm.update(0)
  if not sm.all_checks(VEHICLE_STATE):
    return "Waiting for the comma"
  if sm["deviceState"].started or any(panda.ignitionLine or panda.ignitionCan for panda in sm["pandaStates"]):
    return "Paused while the car is on"
  if not unmetered(sm["deviceState"]):
    return "Waiting for unmetered Wi-Fi"
  return None


def hold_cameras(params):
  camera_request.request()
  params.put("LivestreamEncoderBitrate", BITRATE)
  if not params.get_bool("IsLiveStreaming"):
    params.put_bool("IsLiveStreaming", True)


def saved_corners(params, sm):
  camera = DEVICE_CAMERAS.get((str(sm["deviceState"].deviceType), str(sm["narrowRoadCameraState"].sensor)))
  saved = params.get("CalibrationParams")
  if camera is None or not saved:
    return "Waiting for calibration"
  with log.Event.from_bytes(saved) as event:
    return road_corners(camera, event.extrinsicsCalibration.wideFromDeviceEuler)


def handle(event, data, context):
  if event == "startup":
    context.params = Params()
    context.sm = messaging.SubMaster([*VEHICLE_STATE, "narrowRoadCameraState"], ignore_avg_freq=VEHICLE_STATE)
    context.server = Server(("", PORT), {name: partial(frames, topic) for name, topic in CAMERAS.items()})
    threading.Thread(target=context.server.serve_forever, daemon=True).start()
    return {"status": "Starting"}

  server = context.server
  server.password = context.secret("password")
  if not server.password:
    return {"status": "Set a stream password in Settings"}
  if reason := blocker(context.sm):
    return {"status": reason}
  if not server.viewers and time.monotonic() - server.last_request > IDLE_SECONDS:
    return {"status": "Waiting for the NVR"}
  hold_cameras(context.params)
  return {"status": f"Sending {len(server.viewers)} streams", "corners": saved_corners(context.params, context.sm)}
