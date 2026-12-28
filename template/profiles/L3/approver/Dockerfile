FROM python:3.14-slim-trixie

COPY --chmod=644 approver.py /opt/approver/
# COPY gives the directory it creates the same mode, which an unprivileged user could not enter.
RUN chmod 755 /opt/approver && mkdir -p /etc/approver
USER 10054:10054
HEALTHCHECK --interval=1s --timeout=2s --retries=10 \
    CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 3130), 1).close()"]
ENTRYPOINT ["python", "-u", "/opt/approver/approver.py"]
