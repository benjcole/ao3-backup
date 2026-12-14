#!/bin/sh
# Pull the latest changes from Git, preserve .env and data/, run tests, and restart OpenRC service.
# Installed as /usr/local/bin/ao3-backup-update on Alpine LXC.

set -eu

INSTALL_DIR="${AO3_INSTALL_DIR:-/opt/ao3-backup}"
SERVICE_USER="${AO3_SERVICE_USER_NAME:-ao3}"
SERVICE_GROUP="${AO3_SERVICE_GROUP_NAME:-ao3}"

if [ ! -d "${INSTALL_DIR}/.git" ]; then
    echo "ERROR: ${INSTALL_DIR} is not a git repository."
    echo "Clone your repo to ${INSTALL_DIR} (or add a remote with: git -C ${INSTALL_DIR} remote add origin <url>)."
    exit 1
fi

echo "==> Pulling latest commits into ${INSTALL_DIR}..."
git -C "${INSTALL_DIR}" pull --ff-only

echo "==> Refreshing service & helper scripts..."
chmod +x "${INSTALL_DIR}/run.py" "${INSTALL_DIR}/deploy/alpine-lxc-update.sh"
if [ -d /etc/init.d ]; then
    cp "${INSTALL_DIR}/deploy/ao3-backup.openrc" /etc/init.d/ao3-backup
    chmod +x /etc/init.d/ao3-backup
fi
if [ -w /usr/local/bin ]; then
    cp "${INSTALL_DIR}/deploy/alpine-lxc-update.sh" /usr/local/bin/ao3-backup-update
    chmod +x /usr/local/bin/ao3-backup-update
fi

if id -u "${SERVICE_USER}" >/dev/null 2>&1; then
    chown -R "${SERVICE_USER}:${SERVICE_GROUP}" "${INSTALL_DIR}"
fi
if [ -f "${INSTALL_DIR}/.env" ]; then
    chmod 600 "${INSTALL_DIR}/.env"
fi

echo "==> Verifying test suite..."
(cd "${INSTALL_DIR}" && python3 -m unittest discover -s tests)

if command -v rc-service >/dev/null 2>&1; then
    echo "==> Restarting ao3-backup service..."
    rc-service ao3-backup restart
    rc-service ao3-backup status
else
    echo "==> Update complete (OpenRC not detected; restart your running server process)."
fi
