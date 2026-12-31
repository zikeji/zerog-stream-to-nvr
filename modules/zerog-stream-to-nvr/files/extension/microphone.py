from contextlib import closing
import os
import struct
import subprocess
import threading
import time

import ffmpeg

from openpilot.cereal import messaging

VEHICLE_STATE = ["deviceState", "pandaStates"]
SAMPLE_RATE = 16000
CHUNK_BYTES = 1600
FRAME_SAMPLES = 1024
ADTS_HEADER = 7
MAX_GAP_SECONDS = 30
RECORD = ["arecord", "-q", "-D", "hw:0,0", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", str(SAMPLE_RATE), "-F", "50000", "-B", "500000"]
ENCODE = [os.path.join(ffmpeg.BIN_DIR, "ffmpeg"), "-v", "quiet", "-probesize", "32", "-analyzeduration", "0", "-f", "matroska", "-i", "pipe:0",
          "-af", "aresample=async=1:min_hard_comp=0.3", "-c:a", "aac", "-aac_coder", "fast", "-b:a", "32k",
          "-threads", "1", "-flush_packets", "1", "-f", "adts", "pipe:1"]


def element(identifier, data):
  return bytes.fromhex(identifier) + struct.pack("!Q", 1 << 56 | len(data)) + data


def cluster(milliseconds, samples):
  return element("1f43b675", element("e7", struct.pack("!Q", milliseconds)) + element("a3", b"\x81\0\0\x80" + samples))


MATROSKA_HEADER = element("1a45dfa3", element("4282", b"matroska")) + bytes.fromhex("1853806701ffffffffffffff") + element("1654ae6b", element("ae", b"".join((
  element("d7", b"\1"), element("73c5", b"\1"), element("83", b"\2"), element("86", b"A_PCM/INT/LIT"),
  element("e1", element("b5", struct.pack("!d", SAMPLE_RATE)) + element("9f", b"\1") + element("6264", b"\x10"))))))


def car_on(sm):
  return sm["deviceState"].started or any(panda.ignitionLine or panda.ignitionCan for panda in sm["pandaStates"])


def release_in_time(recorder, stopped):
  sm = messaging.SubMaster(VEHICLE_STATE)
  while recorder.poll() is None:
    sm.update(100)
    if stopped.is_set() or car_on(sm):
      recorder.kill()


def record_parked(stopped):
  with subprocess.Popen(RECORD, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as recorder:
    try:
      threading.Thread(target=release_in_time, args=(recorder, stopped), daemon=True).start()
      while len(samples := recorder.stdout.read(CHUNK_BYTES)) == CHUNK_BYTES:
        yield samples
    finally:
      recorder.kill()


def follow_drive(stopped):
  sock = messaging.sub_sock("rawAudioData", timeout=1000)
  while not stopped.is_set() and (message := messaging.recv_one(sock)) is not None:
    yield message.rawAudioData.data


def microphone(stopped):
  sm = messaging.SubMaster(VEHICLE_STATE)
  while not stopped.wait(1):
    sm.update(0)
    if all(sm.seen[service] for service in VEHICLE_STATE):
      yield from follow_drive(stopped) if car_on(sm) else record_parked(stopped)


def aac_frames(chunks):
  with closing(chunks), subprocess.Popen(ENCODE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as encoder:
    try:
      os.set_blocking(encoder.stdout.fileno(), False)
      encoder.stdin.write(MATROSKA_HEADER)
      start = latest = time.monotonic()
      count, stream = 0, b""
      for samples in chunks:
        previous, latest = latest, time.monotonic()
        if latest - previous > MAX_GAP_SECONDS:
          return
        encoder.stdin.write(cluster(int((latest - start) * 1000), samples))
        stream += encoder.stdout.read() or b""
        while len(stream) > ADTS_HEADER and len(stream) >= (size := (stream[3] & 3) << 11 | stream[4] << 3 | stream[5] >> 5):
          yield count * FRAME_SAMPLES, stream[ADTS_HEADER:size]
          stream = stream[size:]
          count += 1
    finally:
      encoder.kill()


def listen(stopped):
  return aac_frames(microphone(stopped))
