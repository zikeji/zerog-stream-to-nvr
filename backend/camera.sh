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
tracks() {
  case "$(wget -q -T 5 -O - --header "Authorization: Basic $login" "http://video:9997/v3/paths/get/$camera" 2> /dev/null)" in
    *'"ready":true'*'"MPEG-4 Audio"'*) echo audio ;;
    *'"ready":true'*) echo video ;;
    *) echo none ;;
  esac
}

trap 'exit 0' TERM INT
while true; do
  TRACKS=$(tracks)
  if [ "$TRACKS" = none ]; then
    sleep 2
    continue
  fi
  export TRACKS
  node main.js "$config" &
  while [ "$(tracks)" = "$TRACKS" ]; do sleep 2; done
  echo "zerog-stream-to-nvr: $name is offline"
  kill $!
  wait $! || true
done
