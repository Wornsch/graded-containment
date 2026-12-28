FROM python:3.14-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends nftables \
    && rm -rf /var/lib/apt/lists/*
# gateway.py is the one of L2. The observer reads the firewall log and DNS packets with the same code.
COPY --chmod=644 observer.py gateway.py rules.nft /opt/netlog/
# COPY gives the directory it creates the same mode. Without capabilities, not even root could enter it.
RUN chmod 755 /opt/netlog
# Starts as root to load the rules, then drops to an unprivileged user.
ENTRYPOINT ["python", "-u", "/opt/netlog/observer.py"]
