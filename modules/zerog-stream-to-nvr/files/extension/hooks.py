import asyncio

from openpilot.starpilot.galaxy import camera_request

RECHECK_SECONDS = 10


def hold_open(next_call, settings, *args, **kwargs):
  if not camera_request.requested():
    return next_call(*args, **kwargs)
  from openpilot.system.webrtc import webrtcd
  state = args[0]
  if state.teardown is not None:
    state.teardown.cancel()
  state.teardown = asyncio.get_running_loop().call_later(RECHECK_SECONDS, webrtcd.schedule_teardown, state)
