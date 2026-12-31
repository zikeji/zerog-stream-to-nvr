from functools import partial
import threading
import time

from openpilot.cereal import log, messaging
from openpilot.common.hardware import HARDWARE
from openpilot.common.params import Params
from openpilot.common.transformations.camera import DEVICE_CAMERAS
from openpilot.starpilot.galaxy import camera_request
from openpilot.starpilot.schema_cache import get_cache
from openpilot.starpilot.software.zerog_policy import network_status, unmetered

from .geometry import road_corners
from .rtsp import Frame, Server
from .tunnel import Tunnel, tunnel_config

PORT = 8554
BITRATE = 1_500_000
CELLULAR_BITRATE = 500_000
FRAME_TIMEOUT_MS = 5000
IDLE_SECONDS = 60
V4L2_BUF_FLAG_KEYFRAME = 0x8
VEHICLE_STATE = ["deviceState", "pandaStates"]
UNCALIBRATED = [0.0, 0.0, 0.0]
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


def on_cellular(sm):
  return str(sm["deviceState"].networkType).startswith("cell")


def blocker(sm, params, settings):
  sm.update(0)
  if not sm.all_checks(VEHICLE_STATE):
    return "Waiting for the comma"
  if not settings["driving"] and (sm["deviceState"].started or any(panda.ignitionLine or panda.ignitionCan for panda in sm["pandaStates"])):
    return "Paused while the car is on"
  if not on_cellular(sm):
    return None if unmetered(sm["deviceState"]) else "Waiting for unmetered Wi-Fi"
  if not settings["cellular"]:
    return "Waiting for Wi-Fi"
  online, prime = network_status(sm["deviceState"])
  if prime:
    return "Cellular streaming is off on comma Prime"
  if params.get_bool("GsmMetered"):
    return "Turn off Cellular Metered to stream over cellular"
  return None if online else "Waiting for a network"


def hold_cameras(params, bitrate):
  camera_request.request()
  params.put("LivestreamEncoderBitrate", bitrate)
  if not params.get_bool("IsLiveStreaming"):
    params.put_bool("IsLiveStreaming", True)


def corners(params):
  message = messaging.recv_one(messaging.sub_sock("narrowRoadCameraState", timeout=FRAME_TIMEOUT_MS))
  if message is None:
    raise TimeoutError("The road camera is not running")
  camera = DEVICE_CAMERAS[HARDWARE.get_device_type(), str(message.narrowRoadCameraState.sensor)]
  saved = get_cache(params, "CalibrationParams")
  if not saved:
    return road_corners(camera, UNCALIBRATED)
  with log.Event.from_bytes(saved) as event:
    return road_corners(camera, event.extrinsicsCalibration.wideFromDeviceEuler)


def handle(event, data, context):
  if event == "startup":
    context.params = Params()
    context.sm = messaging.SubMaster(VEHICLE_STATE, ignore_avg_freq=VEHICLE_STATE)
    context.server = Server(("127.0.0.1", PORT), {name: partial(frames, topic) for name, topic in CAMERAS.items()},
                            {"wide": partial(corners, context.params)})
    context.tunnel = Tunnel()
    threading.Thread(target=context.server.serve_forever, daemon=True).start()
    return {"status": "Starting"}

  server = context.server
  server.password = context.secret("password")
  try:
    config = tunnel_config(context.settings["server"], server.password, PORT)
  except ValueError:
    config = None
  if not server.password:
    reason = "Set a stream password in Settings"
  elif config is None:
    reason = "Set the backend address in Settings"
  else:
    reason = blocker(context.sm, context.params, context.settings)
  context.tunnel.run(None if reason else config)
  if reason:
    return {"status": reason}
  if not server.viewers and time.monotonic() - server.last_request > IDLE_SECONDS:
    return {"status": context.tunnel.error or "Waiting for the NVR"}
  hold_cameras(context.params, CELLULAR_BITRATE if on_cellular(context.sm) else BITRATE)
  return {"status": f"Sending {len(server.viewers)} streams"}
