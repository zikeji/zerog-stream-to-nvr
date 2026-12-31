import hashlib
import hmac
import re
import secrets
import socket
import socketserver
import struct
import threading
import time
from base64 import b64encode
from contextlib import closing, suppress
from typing import NamedTuple
from urllib.parse import urlsplit

USER = "comma"
REALM = "comma"
PAYLOAD_TYPE = 96
VIDEO, AUDIO = 0, 1
AAC_16KHZ_MONO = "1408"
MAX_PAYLOAD = 1400
MAX_THREADS = 24
MAX_LINE = 4096
SPS, PPS, FU_A = 7, 8, 28


class Frame(NamedTuple):
  data: bytes
  keyframe: bool
  index: int
  timestamp_ns: int


def nal_units(annexb):
  return [nal for part in annexb.split(b"\0\0\1") if (nal := part.rstrip(b"\0"))]


def rtp_payloads(nal):
  if len(nal) <= MAX_PAYLOAD:
    return [nal]
  indicator, kind = nal[0] & 0xE0 | FU_A, nal[0] & 0x1F
  size = MAX_PAYLOAD - 2
  return [bytes((indicator, (start == 1) << 7 | (start + size >= len(nal)) << 6 | kind)) + nal[start:start + size]
          for start in range(1, len(nal), size)]


def interleaved(track, payloads, sequence, timestamp, ssrc):
  last = len(payloads) - 1
  return b"".join(
    struct.pack("!cBHBBHII", b"$", track * 2, len(payload) + 12, 0x80, (i == last) << 7 | PAYLOAD_TYPE + track, (sequence + i) & 0xFFFF,
                timestamp & 0xFFFFFFFF, ssrc) + payload
    for i, payload in enumerate(payloads))


def describe(camera, keyframe, audio):
  parameters = {nal[0] & 0x1F: nal for nal in nal_units(keyframe.data) if nal[0] & 0x1F in (SPS, PPS)}
  sps, pps = parameters[SPS], parameters[PPS]
  sound = (
    f"m=audio 0 RTP/AVP {PAYLOAD_TYPE + AUDIO}", "c=IN IP4 0.0.0.0", f"a=rtpmap:{PAYLOAD_TYPE + AUDIO} mpeg4-generic/16000/1",
    f"a=fmtp:{PAYLOAD_TYPE + AUDIO} streamtype=5;profile-level-id=1;mode=AAC-hbr;sizelength=13;indexlength=3;indexdeltalength=3;config={AAC_16KHZ_MONO}",
    f"a=control:trackID={AUDIO}") if audio else ()
  return "\r\n".join((
    "v=0", "o=- 0 0 IN IP4 0.0.0.0", f"s={camera}", "t=0 0", f"m=video 0 RTP/AVP {PAYLOAD_TYPE}", "c=IN IP4 0.0.0.0",
    f"a=rtpmap:{PAYLOAD_TYPE} H264/90000",
    f"a=fmtp:{PAYLOAD_TYPE} packetization-mode=1;profile-level-id={sps[1:4].hex()};"
    f"sprop-parameter-sets={b64encode(sps).decode()},{b64encode(pps).decode()}",
    f"a=control:trackID={VIDEO}", *sound, ""))


def digest(*parts):
  return hashlib.md5(":".join(parts).encode()).hexdigest()


class Handler(socketserver.StreamRequestHandler):
  timeout = 60

  def setup(self):
    super().setup()
    self.nonce = secrets.token_hex(16)
    self.session = secrets.token_hex(8)
    self.write_lock = threading.Lock()
    self.stopped = threading.Event()
    self.camera = None
    self.tracks = set()

  def handle(self):
    with suppress(OSError, ValueError):
      while request := self.read_request():
        self.respond(*request)
    self.stopped.set()

  def read_request(self):
    while (first := self.rfile.read(1)) == b"$":
      _, length = struct.unpack("!BH", self.rfile.read(3))
      self.rfile.read(length)
    if not first:
      return None
    method, uri, _ = (first + self.rfile.readline(MAX_LINE)).decode("ascii").split()
    headers = {}
    while line := self.rfile.readline(MAX_LINE).decode("latin-1").strip():
      name, _, value = line.partition(":")
      headers[name.lower()] = value.strip()
      if len(headers) > 32:
        raise ValueError("Too many headers")
    if int(headers.get("content-length", 0)):
      raise ValueError("Unexpected request body")
    return method, uri, headers

  def authorized(self, method, uri, headers):
    password = self.server.password
    if not password:
      return False
    answer = re.search(r'\bresponse="([0-9a-f]{32})"', headers.get("authorization", ""))
    expected = digest(digest(USER, REALM, password), self.nonce, digest(method, uri))
    return answer is not None and hmac.compare_digest(answer[1], expected)

  def reply(self, status, headers, extra=(), body=""):
    lines = [f"RTSP/1.0 {status}", f"CSeq: {headers.get('cseq', '0')}", *extra]
    if body:
      lines += ["Content-Type: application/sdp", f"Content-Length: {len(body)}"]
    self.send("\r\n".join((*lines, "", body)).encode())

  def send(self, data):
    with self.write_lock:
      self.connection.sendall(data)

  def respond(self, method, uri, headers):
    if method == "OPTIONS":
      return self.reply("200 OK", headers, ["Public: OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN"])
    if not self.authorized(method, uri, headers):
      return self.reply("401 Unauthorized", headers, [f'WWW-Authenticate: Digest realm="{REALM}", nonce="{self.nonce}"'])
    self.server.last_request = time.monotonic()
    camera, _, control = urlsplit(uri).path.strip("/").partition("/")
    audio = self.server.audio and camera in self.server.microphones
    track = AUDIO if control == f"trackID={AUDIO}" else VIDEO
    if camera not in self.server.cameras or track == AUDIO and not audio:
      return self.reply("404 Not Found", headers)
    session = f"Session: {self.session};timeout={self.timeout}"
    if method == "DESCRIBE":
      keyframe = next((frame for frame in self.server.cameras[camera]() if frame.keyframe), None)
      if keyframe is None:
        return self.reply("503 Service Unavailable", headers)
      return self.reply("200 OK", headers, [f"Content-Base: {uri.rstrip('/')}/"], describe(camera, keyframe, audio))
    if method == "SETUP":
      if "RTP/AVP/TCP" not in headers.get("transport", ""):
        return self.reply("461 Unsupported Transport", headers)
      self.camera = camera
      self.tracks.add(track)
      return self.reply("200 OK", headers, [f"Transport: RTP/AVP/TCP;unicast;interleaved={track * 2}-{track * 2 + 1}", session])
    if method == "PLAY":
      if self.camera is None or self in self.server.viewers:
        return self.reply("455 Method Not Valid in This State", headers)
      self.reply("200 OK", headers, [session])
      self.server.viewers.add(self)
      if AUDIO in self.tracks and self.server.audio:
        threading.Thread(target=self.stream_audio, daemon=True).start()
      return threading.Thread(target=self.stream, daemon=True).start()
    if method == "TEARDOWN":
      self.reply("200 OK", headers, [session])
      raise ValueError("Session closed")
    if method == "GET_PARAMETER":
      return self.reply("200 OK", headers, [session])
    return self.reply("405 Method Not Allowed", headers)

  def stream(self):
    sequence, ssrc, expected = 0, secrets.randbits(32), None
    try:
      for frame in self.server.cameras[self.camera]():
        if self.stopped.is_set():
          return
        if not frame.keyframe and frame.index != expected:
          continue
        expected = frame.index + 1
        payloads = [payload for nal in nal_units(frame.data) for payload in rtp_payloads(nal)]
        self.send(interleaved(VIDEO, payloads, sequence, frame.timestamp_ns * 9 // 100_000, ssrc))
        sequence += len(payloads)
    except OSError:
      pass
    finally:
      self.server.viewers.discard(self)
      self.hang_up()

  def stream_audio(self):
    sequence, ssrc = 0, secrets.randbits(32)
    with suppress(OSError), closing(self.server.microphones[self.camera](self.stopped)) as frames:
      for timestamp, frame in frames:
        if self.stopped.is_set() or not self.server.audio:
          break
        self.send(interleaved(AUDIO, [struct.pack("!HH", 16, len(frame) << 3) + frame], sequence, timestamp, ssrc))
        sequence += 1
    if sequence:
      self.hang_up()

  def hang_up(self):
    with suppress(OSError):
      self.connection.shutdown(socket.SHUT_RDWR)


class Server(socketserver.ThreadingTCPServer):
  allow_reuse_address = True
  daemon_threads = True

  def __init__(self, address, cameras, microphones):
    self.cameras = cameras
    self.microphones = microphones
    self.audio = False
    self.password = None
    self.viewers = set()
    self.last_request = float("-inf")
    super().__init__(address, Handler)

  def offer_audio(self, audio):
    if audio == self.audio:
      return
    self.audio = audio
    for viewer in [*self.viewers]:
      if viewer.camera in self.microphones:
        viewer.hang_up()

  def verify_request(self, request, client_address):
    return threading.active_count() < MAX_THREADS

  def handle_error(self, request, client_address):
    pass
