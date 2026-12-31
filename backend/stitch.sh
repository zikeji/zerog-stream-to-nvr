#!/bin/sh
set -eu

open="-rtsp_transport tcp -probesize 32 -analyzeduration 0 -fpsprobesize 0"
corners=$(ffprobe -v error $open -show_entries format_tags=title -of default=nw=1:nk=1 "rtsp://comma:$STREAM_PASSWORD@tunnel:8554/wide")

graph=$(echo "$corners" | awk -v H="$STITCH_HEIGHT" -v nudge="$ROAD_NUDGE" '
  function min(a, b) { return a < b ? a : b }
  function max(a, b) { return a > b ? a : b }
  function even(v) { return int(v / 2) * 2 }
  NF != 8 { print "zerog-stream-to-nvr: The comma did not send its camera alignment. Update the package on the comma." > "/dev/stderr"; exit 1 }
  {
    W = even(H * 16 / 9); split(nudge, shift, " ")
    for (i = 1; i <= 7; i += 2) { x[i] = $i * W + shift[1] * H / 1080; y[i] = $(i + 1) * H + shift[2] * H / 1080 }
    left = even(min(x[1], x[5])); top = even(min(y[1], y[3]))
    w = even(max(x[3], x[7]) - left) + 2; h = even(max(y[5], y[7]) - top) + 2
    warp = "perspective=sense=destination:interpolation=cubic"
    for (i = 1; i <= 7; i += 2) warp = warp sprintf(":x%d=%.2f:y%d=%.2f", (i - 1) / 2, x[i] - left, (i - 1) / 2, y[i] - top)
    printf "[0:v]scale=%d:%d:flags=bicubic,setsar=1[wide];", W, H
    printf "[1:v]scale=%d:%d:flags=bicubic,setsar=1,format=yuv420p,%s[road];", w, h, warp
    printf "color=white:s=%dx%d:r=20:d=0.05,format=gray,drawbox=c=black:t=2,%s[mask];", w, h, warp
    printf "[road][mask]alphamerge[inset];[wide][inset]overlay=%d:%d:format=yuv420,format=yuv420p[out]", left, top
  }')

input="$open -i rtsp://127.0.0.1:$RTSP_PORT"
exec ffmpeg -hide_banner -loglevel warning $input/feed-wide $input/feed-road -filter_complex "$graph" -map '[out]' -fps_mode vfr -enc_time_base 1/90000 \
  -c:v libx264 -preset veryfast -crf 23 -maxrate "${STITCH_BITRATE}k" -bufsize "${STITCH_BITRATE}k" -g 40 -bf 0 -x264-params fps=20 \
  -f rtsp -rtsp_transport tcp "rtsp://127.0.0.1:$RTSP_PORT/stitched"
