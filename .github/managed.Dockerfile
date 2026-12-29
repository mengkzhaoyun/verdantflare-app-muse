FROM debian:bookworm-slim
ARG KASM_DEB=kasmvncserver_debian_bookworm_1.5.2_amd64.deb
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl chromium ffmpeg python3 python3-venv fonts-noto-cjk fonts-liberation xkb-data x11-xkb-utils && \
    curl -fsSL "https://github.com/kasmtech/KasmVNC/releases/download/v1.5.2/$KASM_DEB" -o /tmp/kasm.deb && \
    echo '5f4bfda43e89178782eac37ae463b1d95d16ac5e45da8b7989ec75404e764993  /tmp/kasm.deb' | sha256sum -c - && \
    apt-get install -y --no-install-recommends /tmp/kasm.deb && \
    rm -f /tmp/kasm.deb && rm -rf /var/lib/apt/lists/* && \
    groupadd -g 65532 muse && useradd -u 65532 -g muse -M -d /tmp muse && \
    install -d -m 700 -o muse -g muse /data && \
    test -x /usr/bin/Xvnc && test -f /usr/share/kasmvnc/www/index.html
COPY requirements.txt /opt/requirements.txt
RUN python3 -m venv /opt/browser && /opt/browser/bin/pip install --no-cache-dir -r /opt/requirements.txt
COPY brand_desktop.py index.html /opt/branding/
RUN python3 /opt/branding/brand_desktop.py /usr/share/kasmvnc/www /opt/branding/index.html
COPY muse_desktop.py muse_dispatch.py muse_worker.py muse_response.py muse_composer.py muse_original.py muse_input.py muse_project.py muse_image.py muse_video.py /opt/
COPY --chmod=0555 muse /muse
USER 65532:65532
ENV MUSE_MODE=managed MUSE_BIND=0.0.0.0 MUSE_DB=/data/orders.db
EXPOSE 8000 8001 48083
ENTRYPOINT ["/muse"]
