#!/bin/sh
set -eu

fail() {
  echo "zerog-stream-to-nvr: $1" >&2
  exit 1
}

enabled() {
  case ",$CAMERAS," in
    *",$1,"*) return 0 ;;
    *) return 1 ;;
  esac
}

feed() {
  cat <<EOF
  $1:
    source: "rtsp://comma:$STREAM_PASSWORD@tunnel:8554/$1"
EOF
}

case "$CAMERAS" in
  '' | *[!A-Z_,]*) fail "List cameras in COMPOSE_PROFILES, separated by commas without spaces" ;;
esac
for name in $(echo "$CAMERAS" | tr ',' ' '); do
  case "$name" in
    DRIVER_CAMERA | ROAD_CAMERA | WIDE_CAMERA | STITCHED_WIDE_ROAD_CAMERA) ;;
    *) fail "Unknown camera $name in COMPOSE_PROFILES" ;;
  esac
done
case "$STREAM_PASSWORD" in
  '' | *[!A-Za-z0-9]*) fail "STREAM_PASSWORD needs letters and numbers only" ;;
esac

config=$(mktemp)
{
  cat <<EOF
rtmp: no
hls: no
webrtc: no
srt: no
api: yes
rtspTransports: [tcp]
authInternalUsers:
  - user: comma
    pass: "$STREAM_PASSWORD"
    permissions:
      - action: read
      - action: api
  - user: any
    ips: ["127.0.0.1"]
    permissions:
      - action: read
      - action: publish
pathDefaults:
  rtspTransport: tcp
paths:
EOF
  if enabled DRIVER_CAMERA; then
    feed driver
  fi
  if enabled ROAD_CAMERA || enabled STITCHED_WIDE_ROAD_CAMERA; then
    feed road
  fi
  if enabled WIDE_CAMERA || enabled STITCHED_WIDE_ROAD_CAMERA; then
    feed wide
  fi
  if enabled STITCHED_WIDE_ROAD_CAMERA; then
    cat <<EOF
    runOnReady: sh /stitch.sh
    runOnReadyRestart: yes
  stitched:
EOF
  fi
} > "$config"

[ $# -gt 0 ] || set -- /mediamtx
exec "$@" "$config"
