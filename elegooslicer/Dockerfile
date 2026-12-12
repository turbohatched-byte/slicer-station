# Elegoo Slicer in a web browser.
# Built the same way as the official linuxserver/orcaslicer image:
# the slicer runs on a small Linux desktop that is streamed to your browser.

FROM ghcr.io/linuxserver/baseimage-selkies:debiantrixie

# Change this number to update Elegoo Slicer, then rebuild:
#   docker compose build elegooslicer && docker compose up -d
ARG ELEGOO_VERSION=1.5.3.5

ENV TITLE="Elegoo Slicer" \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    PIXELFLUX_WAYLAND=true

RUN \
  echo "**** install libraries Elegoo Slicer needs ****" && \
  apt-get update && \
  apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gstreamer1.0-alsa \
    gstreamer1.0-gl \
    gstreamer1.0-libav \
    gstreamer1.0-plugins-bad \
    gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-ugly \
    libglu1-mesa \
    libmspack0 \
    libopengl0 \
    libwebkit2gtk-4.1-0 && \
  echo "**** download and unpack Elegoo Slicer v${ELEGOO_VERSION} ****" && \
  cd /tmp && \
  curl -fL -o elegoo.AppImage \
    "https://github.com/ELEGOO-3D/ElegooSlicer/releases/download/v${ELEGOO_VERSION}/ElegooSlicer_Linux_V${ELEGOO_VERSION}.AppImage" && \
  chmod +x elegoo.AppImage && \
  ./elegoo.AppImage --appimage-extract > /dev/null && \
  mv /tmp/squashfs-root /opt/elegooslicer && \
  sed -i 's|^exec |export GDK_BACKEND=x11\nexec |' /opt/elegooslicer/AppRun && \
  echo "**** clean up ****" && \
  apt-get clean && \
  rm -rf /var/lib/apt/lists/* /var/tmp/* /tmp/*

# Elegoo Slicer is started by /custom-services.d/elegooslicer (see that file);
# the desktop autostart files are set to do nothing.
COPY root/ /
RUN chmod +x /defaults/autostart /defaults/autostart_wayland /usr/local/bin/elegoo-launch && \
    chmod 755 /custom-cont-init.d/99-elegoo-autostart /custom-services.d/elegooslicer && \
    chown -R root:root /custom-cont-init.d /custom-services.d

EXPOSE 3001
VOLUME /config
