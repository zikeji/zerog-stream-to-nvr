from importlib import import_module
import threading
import time

ANSWER_FIRST_SECONDS = 1
CPU_WINDOW_SECONDS = 11


def load():
  time.sleep(ANSWER_FIRST_SECONDS)
  import_module("openpilot.cereal.messaging")
  time.sleep(CPU_WINDOW_SECONDS)
  import_module(".stream", __package__)


def handle(event, data, context):
  if event == "startup":
    context.started = False
    context.loading = threading.Thread(target=load, daemon=True)
    context.loading.start()
  if context.loading.is_alive():
    return {"status": "Starting"}
  stream = import_module(".stream", __package__)
  if not context.started:
    stream.start(context)
    context.started = True
  return stream.tick(context)
