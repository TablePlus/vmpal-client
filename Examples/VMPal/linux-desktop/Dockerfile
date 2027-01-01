FROM debian:trixie-slim
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    xvfb xdotool scrot openbox xterm xfonts-base \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --shell /bin/sh desktop
