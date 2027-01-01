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
  ${2:-$1}:
    source: "rtsp://comma:$STREAM_PASSWORD@tunnel:8554/$1"
EOF
}

boosted_feed() {
  feed "$1" "$1-original"
  cat <<EOF
    runOnReady: >-
      ffmpeg -nostdin -v error -rtsp_transport tcp -i rtsp://127.0.0.1:8554/$1-original
      -map 0 -c:v copy -af volume=${AUDIO_BOOST}dB,alimiter=limit=0.9:level=disabled -c:a aac -b:a 32k
      -rtsp_transport tcp -f rtsp rtsp://127.0.0.1:8554/$1
    runOnReadyRestart: yes
  $1:
EOF
}

case "$CAMERAS" in
  '' | *[!A-Z_,]*) fail "List cameras in COMPOSE_PROFILES, separated by commas without spaces" ;;
esac
for name in $(echo "$CAMERAS" | tr ',' ' '); do
  case "$name" in
    DRIVER_CAMERA | ROAD_CAMERA | WIDE_CAMERA) ;;
    *) fail "Unknown camera $name in COMPOSE_PROFILES" ;;
  esac
done
case "$STREAM_PASSWORD" in
  '' | *[!A-Za-z0-9]*) fail "STREAM_PASSWORD needs letters and numbers only" ;;
esac
AUDIO_BOOST=${AUDIO_BOOST:-0}
case "$AUDIO_BOOST" in
  *[!0-9]* | ???*) fail "AUDIO_BOOST needs a whole number of decibels, like 10" ;;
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
EOF
  if [ "$AUDIO_BOOST" -gt 0 ]; then
    cat <<EOF
  - user: any
    ips: [127.0.0.1]
    permissions:
      - action: read
        path: driver-original
      - action: publish
        path: driver
EOF
  fi
  cat <<EOF
pathDefaults:
  rtspTransport: tcp
paths:
EOF
  if enabled DRIVER_CAMERA; then
    if [ "$AUDIO_BOOST" -gt 0 ]; then
      boosted_feed driver
    else
      feed driver
    fi
  fi
  if enabled ROAD_CAMERA; then
    feed road
  fi
  if enabled WIDE_CAMERA; then
    feed wide
  fi
} > "$config"

[ $# -gt 0 ] || set -- /mediamtx
exec "$@" "$config"
