FROM python:3.12-slim

# wireguard-tools + iproute2: the optional built-in WireGuard tunnel
# (docker-entrypoint.sh). Without a config in /data/wireguard they are unused.
RUN apt-get update  && apt-get install -y --no-install-recommends wireguard-tools iproute2  && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-docker.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# GeoIP database for peer/VPN country flags. Not part of the image build
# context (see .dockerignore + fetch_geoip.py) since it's not something
# to commit or copy from the host - fetched fresh at build time instead.
RUN python3 fetch_geoip.py

ENV HYDRA_BASE=/data

RUN mkdir -p /data/certs /data/downloads

EXPOSE 8765 6001 6001/udp

CMD ["/bin/bash", "/app/docker-entrypoint.sh"]
