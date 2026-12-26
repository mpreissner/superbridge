# SuperBridge: virtual UniFi SuperLink gateway, sirens and chime for Home Assistant.
#
# The image holds only SuperBridge's own code. The Protect-derived JS is
# extracted from your console into /data on first start, never baked in.
FROM debian:trixie-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-cryptography python3-openssl python3-nacl python3-requests \
      nodejs openssl sshpass openssh-client iproute2 ca-certificates tini \
      iptables jq \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY VERSION ./
COPY src/ src/
COPY deploy/install.sh deploy/extract_protect_js.js deploy/
COPY deploy/container/entrypoint.sh deploy/container/

# SUPERBRIDGE_ENV here too, not only in the entrypoint: the healthcheck
# runs through docker exec, outside the entrypoint's environment.
ENV SUPERBRIDGE_DATA=/data \
    SUPERBRIDGE_ENV=/data/superbridge.env \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8
VOLUME /data

# iptables is for the HA add-on's port redirect (port_redirect.py).
# Protect connects in on these; HA speakers fetch 8097/8098; admin UI on 8099.
EXPOSE 443/tcp 8381/tcp 8571/tcp 8080/tcp 8097/tcp 8098/tcp 8099/tcp 10001/udp

HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python3", "/app/src/healthcheck.py"]

ENTRYPOINT ["/usr/bin/tini", "--", "/app/deploy/container/entrypoint.sh"]
