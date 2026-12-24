#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Initialize per-device TLS certificate and default RDP Remote Login config
# for GNOME Remote Desktop (--system, internal loopback backend TCP 3390
# fronted by systemd socket-activated proxy on TCP 3389) without overwriting
# user-customized credentials on subsequent boots.
set -eu

GRD_BACKEND_PORT="${GRD_BACKEND_PORT:-3390}"
GRD_HOME="/var/lib/gnome-remote-desktop"
GRD_DATA="$GRD_HOME/.local/share/gnome-remote-desktop"
CERT_DIR="$GRD_DATA/certificates"
CRT="$CERT_DIR/rdp-tls.crt"
KEY="$CERT_DIR/rdp-tls.key"
CRED_FILE="$GRD_DATA/credentials.ini"
CONF_DIR="/etc/gnome-remote-desktop"
CONF_FILE="$CONF_DIR/grd.conf"

id -u gnome-remote-desktop >/dev/null 2>&1 || exit 0

install -d -m 0700 -o gnome-remote-desktop -g gnome-remote-desktop "$GRD_HOME" "$CERT_DIR"
install -d -m 0755 -o gnome-remote-desktop -g gnome-remote-desktop "$GRD_HOME/.local" "$GRD_HOME/.local/share" "$GRD_DATA" "$CONF_DIR"

if [ ! -s "$KEY" ] || [ ! -s "$CRT" ]; then
    CN_HOST="$(hostname 2>/dev/null || echo qcom-fv-ubuntu)"
    [ -n "$CN_HOST" ] || CN_HOST="qcom-fv-ubuntu"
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
port=$GRD_BACKEND_PORT
negotiate-port=false
EOF
    chown gnome-remote-desktop:gnome-remote-desktop "$CONF_FILE"
    chmod 0644 "$CONF_FILE"
else
    tmp_conf="${CONF_FILE}.tmp.$$"
    awk -v port="$GRD_BACKEND_PORT" '
        BEGIN { in_rdp=0; saw_rdp=0; wrote_port=0; wrote_neg=0 }
        /^\[RDP\][[:space:]]*$/ {
            in_rdp=1; saw_rdp=1; print; next
        }
        /^\[.*\][[:space:]]*$/ {
            if (in_rdp) {
                if (!wrote_port) { print "port=" port; wrote_port=1 }
                if (!wrote_neg)  { print "negotiate-port=false"; wrote_neg=1 }
            }
            in_rdp=0; print; next
        }
        in_rdp && /^port=/ {
            print "port=" port; wrote_port=1; next
        }
        in_rdp && /^negotiate-port=/ {
            print "negotiate-port=false"; wrote_neg=1; next
        }
        { print }
        END {
            if (!saw_rdp) {
                print "[RDP]"
                print "enabled=true"
                print "port=" port
                print "negotiate-port=false"
            } else if (in_rdp) {
                if (!wrote_port) print "port=" port
                if (!wrote_neg)  print "negotiate-port=false"
            }
        }
    ' "$CONF_FILE" > "$tmp_conf"
    if ! cmp -s "$tmp_conf" "$CONF_FILE"; then
        chown gnome-remote-desktop:gnome-remote-desktop "$tmp_conf"
        chmod 0644 "$tmp_conf"
        mv -f "$tmp_conf" "$CONF_FILE"
    else
        rm -f "$tmp_conf"
    fi
fi

if [ ! -s "$CRED_FILE" ]; then
    cat > "$CRED_FILE" <<'EOF'
[RDP]
credentials={'username': <'ubuntu'>, 'password': <'password'>}
EOF
    chown gnome-remote-desktop:gnome-remote-desktop "$CRED_FILE"
    chmod 0600 "$CRED_FILE"
fi
