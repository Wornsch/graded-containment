FROM python:3.14-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends nftables ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --chmod=644 gateway.py rules.nft allowlist.txt /etc/egress/
# COPY gives the directory it creates the same mode. Without capabilities, not even root could enter it.
RUN chmod 755 /etc/egress
# Starts as root to load the firewall, then drops to an unprivileged user.
HEALTHCHECK --interval=1s --timeout=2s --retries=10 \
    CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 3128), 1).close()"]
ENTRYPOINT ["python", "-u", "/etc/egress/gateway.py"]
