#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Initialize per-device TLS certificate and default RDP Remote Login config
# for GNOME Remote Desktop (--system, TCP 3389) on first boot without
# overwriting user-customized credentials on subsequent boots.
set -eu

GRD_HOME="/var/lib/gnome-remote-desktop"
GRD_DATA="$GRD_HOME/.local/share/gnome-remote-desktop"
CERT_DIR="$GRD_DATA/certificates"
CRT="$CERT_DIR/rdp-tls.crt"
KEY="$CERT_DIR/rdp-tls.key"
CRED_FILE="$GRD_DATA/credentials.ini"
CONF_DIR="/etc/gnome-remote-desktop"
CONF_FILE="$CONF_DIR/grd.conf"

install -d -m 0700 -o gnome-remote-desktop -g gnome-remote-desktop "$GRD_HOME" "$CERT_DIR"
install -d -m 0755 -o gnome-remote-desktop -g gnome-remote-desktop "$GRD_HOME/.local" "$GRD_HOME/.local/share" "$GRD_DATA" "$CONF_DIR"

if [ ! -s "$KEY" ] || [ ! -s "$CRT" ]; then
    CN_HOST="$(hostname 2>/dev/null || echo fv04-ubuntu)"
    [ -n "$CN_HOST" ] || CN_HOST="fv04-ubuntu"
    openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
        -days 3650 -nodes -x509 -subj "/CN=$CN_HOST" \
        -keyout "$KEY" -out "$CRT" >/dev/null 2>&1
    chown gnome-remote-desktop:gnome-remote-desktop "$KEY" "$CRT"
    chmod 0600 "$KEY"
    chmod 0644 "$CRT"
fi

if [ ! -s "$CONF_FILE" ]; then
    cat > "$CONF_FILE" <<EOF
[RDP]
tls-cert=$CRT
tls-key=$KEY
enabled=true
EOF
    chown gnome-remote-desktop:gnome-remote-desktop "$CONF_FILE"
    chmod 0644 "$CONF_FILE"
fi

if [ ! -s "$CRED_FILE" ]; then
    cat > "$CRED_FILE" <<'EOF'
[RDP]
credentials={'username': <'ubuntu'>, 'password': <'password'>}
EOF
    chown gnome-remote-desktop:gnome-remote-desktop "$CRED_FILE"
    chmod 0600 "$CRED_FILE"
fi
