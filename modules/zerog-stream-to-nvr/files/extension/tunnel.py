import fcntl
import json
import os
import socket
import struct
import subprocess
import sys
import threading
from urllib.parse import urlsplit

from openpilot.starpilot.galaxy.frpc_asset import bundled_frpc_path

DEFAULT_PORT = 7000
SIOCGIFADDR = 0x8915
EXIT_WITH_SERVICE = "import ctypes, os, sys; ctypes.CDLL(None).prctl(1, 9); os.execv(sys.argv[1], sys.argv[1:])"


def tunnel_config(address, token, camera_port):
  server = urlsplit("//" + address.strip().split("://")[-1])
  if not server.hostname:
    raise ValueError("Missing backend address")
  return {
    "serverAddr": server.hostname,
    "serverPort": server.port or DEFAULT_PORT,
    "loginFailExit": False,
    "auth": {"token": token},
    "log": {"disablePrintColor": True},
    "transport": {"heartbeatInterval": 10, "heartbeatTimeout": 30},
    "proxies": [{"name": "cameras", "type": "tcp", "localIP": "127.0.0.1", "localPort": camera_port, "remotePort": camera_port}],
  }


def stay_on(interface, config):
  with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as query:
    address = socket.inet_ntoa(fcntl.ioctl(query, SIOCGIFADDR, struct.pack("256s", interface.encode()))[20:24])
  return {**config, "transport": {**config["transport"], "connectServerLocalIP": address}}


class Tunnel:
  def __init__(self):
    self.process = None
    self.config = None
    self.error = None

  def run(self, config):
    if self.process and (config != self.config or self.process.poll() is not None):
      self.process.kill()
      self.process.wait()
      self.process = None
    if config is None or self.process:
      return
    frpc = bundled_frpc_path()
    if frpc is None:
      self.error = "This StarPilot version has no usable frpc"
      return
    self.config, self.error = config, None
    file = os.memfd_create("frpc")
    try:
      os.write(file, json.dumps(config).encode())
      self.process = subprocess.Popen([sys.executable, "-I", "-c", EXIT_WITH_SERVICE, frpc, "-c", f"/proc/self/fd/{file}"], pass_fds=(file,),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    finally:
      os.close(file)
    threading.Thread(target=self.watch, args=(self.process.stdout,), daemon=True).start()

  def watch(self, log):
    with log:
      for line in log:
        if "success" in line:
          self.error = None
        elif "[W]" in line or "[E]" in line:
          self.error = "".join(filter(str.isprintable, line.rsplit("] ", 1)[-1]))[:100]
