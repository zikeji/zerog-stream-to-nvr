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
  feed-$1:
    source: "rtsp://comma:$STREAM_PASSWORD@$COMMA_IP:8554/$1"
EOF
}

camera() {
  cat <<EOF
  $1:
    source: rtsp://127.0.0.1:8554/feed-$1
    alwaysAvailable: yes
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
if enabled STITCHED_WIDE_ROAD_CAMERA && [ "$(echo "$ROAD_CORNERS" | wc -w)" -ne 8 ]; then
  fail "ROAD_CORNERS needs 8 numbers"
fi

config=$(mktemp)
{
  cat <<EOF
rtmp: no
hls: no
webrtc: no
srt: no
rtspTransports: [tcp]
authInternalUsers:
  - user: comma
    pass: "$STREAM_PASSWORD"
    permissions:
      - action: read
  - user: any
    ips: ["127.0.0.1"]
    permissions:
      - action: read
      - action: publish
pathDefaults:
  rtspTransport: tcp
  alwaysAvailableTracks:
    - codec: H264
paths:
EOF
  if enabled DRIVER_CAMERA; then
    feed driver
    camera driver
  fi
  if enabled ROAD_CAMERA; then
    feed road
    camera road
  elif enabled STITCHED_WIDE_ROAD_CAMERA; then
    feed road
  fi
  if enabled STITCHED_WIDE_ROAD_CAMERA; then
    feed wide
    cat <<EOF
    runOnReady: sh /stitch.sh
    runOnReadyRestart: yes
  stitched:
    alwaysAvailable: yes
EOF
    camera wide
  elif enabled WIDE_CAMERA; then
    feed wide
    camera wide
  fi
} > "$config"

[ $# -gt 0 ] || set -- /mediamtx
exec "$@" "$config"
