#!/bin/sh
set -eu

case "$1" in
  driver) name=CommaDriver id=1 ;;
  road) name=CommaRoad id=2 ;;
  wide) name=CommaWide id=3 ;;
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
    highQuality: {rtsp: /$1, width: $STREAM_WIDTH, height: 720, framerate: 20, bitrate: 1500, quality: 4}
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
