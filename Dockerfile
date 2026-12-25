# Pi Slicer: web app + OrcaSlicer command line, in one image.
# Works on arm64 (Raspberry Pi) and amd64 (PCs, servers).
#
# Ubuntu 24.04 is the base because OrcaSlicer's Linux AppImage is built on it,
# so its system libraries match.
FROM ubuntu:24.04

ARG ORCA_VERSION=2.5.4
ENV DEBIAN_FRONTEND=noninteractive \
    ORCA_DIR=/opt/orca \
    DATA_DIR=/data \
    PORT=8090 \
    PYTHONUNBUFFERED=1

# Libraries OrcaSlicer needs at run time (GTK, WebKit, OpenGL/EGL), xvfb as a
# throwaway virtual display, and Python for the web app.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl python3 python3-venv \
        libgtk-3-0t64 libwebkit2gtk-4.1-0 libgl1 libegl1 libglu1-mesa libosmesa6 \
        libgstreamer1.0-0 libgstreamer-plugins-base1.0-0 libsecret-1-0 libfuse2t64 \
        xvfb xauth locales \
    && rm -rf /var/lib/apt/lists/* \
    && sed -i 's/# en_US.UTF-8/en_US.UTF-8/' /etc/locale.gen && locale-gen
ENV LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8

# Download the official OrcaSlicer AppImage for this CPU and unpack it.
COPY docker/fetch_orca.py /usr/local/bin/fetch_orca.py
RUN python3 /usr/local/bin/fetch_orca.py "${ORCA_VERSION}" /opt/orca

# The web app.
WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /venv && /venv/bin/pip install --no-cache-dir -r requirements.txt
COPY app ./app

VOLUME /data
EXPOSE 8090
HEALTHCHECK --interval=60s --timeout=5s CMD curl -fs "http://localhost:${PORT}/api/health" || exit 1
CMD ["sh", "-c", "exec /venv/bin/uvicorn app.main:app --host 0.0.0.0 --port ${PORT}"]
