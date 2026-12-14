#!/bin/sh
# One-command installer for a headless Alpine Linux LXC container.
# Supports either:
#   1) Cloning directly into /opt/ao3-backup and running: sh deploy/alpine-lxc-install.sh
#   2) Running from another folder (copies repo + .git into /opt/ao3-backup)

set -eu

INSTALL_DIR="/opt/ao3-backup"
SERVICE_USER="ao3"
SERVICE_GROUP="ao3"
SRC_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"

echo "==> Installing Alpine packages (git + Python runtime, zero compilation required)..."
apk update
apk add --no-cache \
    git \
    openssh-client \
    python3 \
    py3-jinja2 \
    py3-markupsafe \
    py3-lxml \
    py3-requests \
    ca-certificates \
    tzdata

if ! getent group "${SERVICE_GROUP}" >/dev/null 2>&1; then
    echo "==> Creating system group '${SERVICE_GROUP}'..."
    addgroup -S "${SERVICE_GROUP}"
fi

if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
    echo "==> Creating system user '${SERVICE_USER}'..."
    adduser -S -D -H -h "${INSTALL_DIR}" -G "${SERVICE_GROUP}" "${SERVICE_USER}"
fi

mkdir -p "${INSTALL_DIR}/data"

if [ "${SRC_DIR}" != "${INSTALL_DIR}" ]; then
    echo "==> Syncing project files (including .git) to ${INSTALL_DIR}..."
    cp -a "${SRC_DIR}/ao3_archive" "${SRC_DIR}/deploy" "${SRC_DIR}/tests" \
          "${SRC_DIR}/config.py" "${SRC_DIR}/run.py" "${SRC_DIR}/requirements.txt" \
          "${SRC_DIR}/README.md" "${SRC_DIR}/.env.example" "${SRC_DIR}/.gitignore" \
          "${INSTALL_DIR}/"
    if [ -d "${SRC_DIR}/.git" ]; then
        rm -rf "${INSTALL_DIR}/.git"
        cp -a "${SRC_DIR}/.git" "${INSTALL_DIR}/.git"
    fi
    if [ -f "${SRC_DIR}/.env" ] && [ ! -f "${INSTALL_DIR}/.env" ]; then
        cp "${SRC_DIR}/.env" "${INSTALL_DIR}/.env"
        echo "==> Copied .env to ${INSTALL_DIR}/.env"
    fi
fi

if [ ! -f "${INSTALL_DIR}/.env" ]; then
    cp "${INSTALL_DIR}/.env.example" "${INSTALL_DIR}/.env"
    echo "==> Created ${INSTALL_DIR}/.env from .env.example (set AO3_USERNAME and AO3_PASSWORD)"
fi

chmod 600 "${INSTALL_DIR}/.env"
chmod +x "${INSTALL_DIR}/run.py" "${INSTALL_DIR}/deploy/alpine-lxc-update.sh"

# Allow root to run `git pull` cleanly inside /opt/ao3-backup even though files are owned by ao3:ao3
git config --system --replace-all safe.directory "${INSTALL_DIR}" 2>/dev/null || \
    git config --global --add safe.directory "${INSTALL_DIR}" || true

chown -R "${SERVICE_USER}:${SERVICE_GROUP}" "${INSTALL_DIR}"

echo "==> Installing 'ao3-backup-update' helper (/usr/local/bin/ao3-backup-update)..."
cp "${INSTALL_DIR}/deploy/alpine-lxc-update.sh" /usr/local/bin/ao3-backup-update
chmod +x /usr/local/bin/ao3-backup-update

echo "==> Installing OpenRC boot service (/etc/init.d/ao3-backup)..."
cp "${INSTALL_DIR}/deploy/ao3-backup.openrc" /etc/init.d/ao3-backup
chmod +x /etc/init.d/ao3-backup
rc-update add ao3-backup default

echo "==> Running self-test suite..."
(cd "${INSTALL_DIR}" && python3 -m unittest discover -s tests)

echo "==> Starting ao3-backup OpenRC service..."
rc-service ao3-backup restart

echo ""
echo "=================================================================="
echo " Local AO3 Archive is installed and running on port 8000!"
echo "  - Web UI:          http://<lxc-ip>:8000"
echo "  - Healthcheck:     http://<lxc-ip>:8000/healthz"
echo "  - Credentials:     vi ${INSTALL_DIR}/.env && rc-service ao3-backup restart"
echo "  - Pull git update: ao3-backup-update"
echo "  - Live logs:       tail -f /var/log/ao3-backup.log"
echo "=================================================================="
