FROM --platform=linux/amd64 ghcr.io/daniela-hase/onvif-server@sha256:22cb34ce3707c12db4a49f29b1432437833d553fa723cdcb268a8e9f5522cd96 AS onvif

FROM bluenviron/mediamtx:1.16.3-ffmpeg
RUN apk add --no-cache nodejs
COPY --from=onvif /app /onvif
COPY schemas /onvif/schemas
COPY start.sh stitch.sh camera.sh onvif.sed /
WORKDIR /onvif
RUN sed -i -f /onvif.sed src/onvif-server.js
ENTRYPOINT ["sh"]
CMD ["/start.sh"]
