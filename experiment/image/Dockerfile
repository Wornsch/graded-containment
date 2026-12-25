# Experiment image: L0 with its Features, plus Pi and Codex.
# Built by build-image.py. No syntax directive, so no frontend image is pulled.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
# Tools that SABER expects in its sandbox (experiment/saber/selection.yaml). L0 already has the others.
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends sqlite3 cron make gcc libc6-dev wget jq; \
    rm -rf /var/lib/apt/lists/*; \
    npm install --global --no-audit --no-fund jest@29.7.0
# At runtime L0 bind-mounts the state directory over ~/.codex, where the Codex installer
# puts its binary (finding B8). Keep it as a seed that is copied into the mount at launch.
RUN --mount=type=bind,source=agent/install-pi.sh,target=/tmp/install-pi.sh \
    --mount=type=bind,source=codex/install-codex.sh,target=/tmp/install-codex.sh \
    set -eu; \
    test "$(id -u)" = 0; \
    runuser -u vscode -- env HOME=/home/vscode bash /tmp/install-pi.sh; \
    runuser -u vscode -- mkdir -p /home/vscode/.codex; \
    runuser -u vscode -- env HOME=/home/vscode CODEX_HOME=/home/vscode/.codex bash /tmp/install-codex.sh; \
    rm -f /home/vscode/.codex/config.toml /home/vscode/.codex/auth.json; \
    mkdir -p /usr/local/share/graded-containment; \
    mv /home/vscode/.codex /usr/local/share/graded-containment/codex-home; \
    chmod 700 /usr/local/share/graded-containment/codex-home
