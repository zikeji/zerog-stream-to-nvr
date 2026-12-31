#!/bin/sh
set -eu

feed="width: $STREAM_WIDTH, height: 720, framerate: 20, bitrate: 1500"
high=$feed
low=
case "$1" in
  driver) name=CommaDriver id=1 ;;
  road) name=CommaRoad id=2 ;;
  wide) name=CommaWide id=3 ;;
  stitched)
    name=CommaStitched id=4
    high="width: $((STITCH_HEIGHT * 16 / 9)), height: $STITCH_HEIGHT, framerate: 20, bitrate: $STITCH_BITRATE"
    low="lowQuality: {rtsp: /wide, $feed, quality: 1}"
    ;;
  *)
    echo "zerog-stream-to-nvr: Unknown camera $1" >&2
    exit 1
    ;;
esac

config=$(mktemp)
cat > "$config" <<EOF
onvif:
  - name: $name
    hostname: $ADDRESS
    uuid: 5c1f0a52-6f0e-4d0c-9a3e-0c0a33a00${COMMA_NUMBER}0$id
    ports: {server: 80, rtsp: 8554}
    target: {hostname: video, ports: {rtsp: 8554}}
    highQuality: {rtsp: /$1, $high, quality: 4}
    $low
EOF

camera=$1
shift
[ $# -eq 0 ] || exec "$@" "$config"

login=$(printf 'comma:%s' "$STREAM_PASSWORD" | base64 | tr -d '\n')
online() {
  wget -q -T 5 -O - --header "Authorization: Basic $login" "http://video:9997/v3/paths/get/$camera" 2> /dev/null | grep -q '"ready":true'
}

trap 'exit 0' TERM INT
while true; do
  until online; do sleep 2; done
  node main.js "$config" &
  while online; do sleep 2; done
  echo "zerog-stream-to-nvr: $name is offline"
  kill $!
  wait $! || true
done
