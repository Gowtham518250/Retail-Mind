#!/usr/bin/env bash
set -Eeuo pipefail

TLS_DIR="/etc/retailmind-tls"
WEBROOT="/var/www/letsencrypt"

install -d -o root -g root -m 0755 "$WEBROOT/.well-known/acme-challenge"
install -d -o root -g root -m 0700 "$TLS_DIR"

# Nginx validates its configuration before the postdeploy hook runs. On a new
# instance, provide a temporary self-signed placeholder so the 443 vhost can
# start; it is never exposed publicly because port 443 is opened only after the
# postdeploy hook installs a publicly trusted Let's Encrypt certificate.
if [[ ! -s "$TLS_DIR/fullchain.pem" || ! -s "$TLS_DIR/privkey.pem" ]]; then
    TMP_DIR="$(mktemp -d "$TLS_DIR/bootstrap.XXXXXX")"
    trap 'rm -rf "$TMP_DIR"' EXIT
    openssl req -x509 -nodes -newkey rsa:2048 -days 2 \
        -keyout "$TMP_DIR/privkey.pem" \
        -out "$TMP_DIR/fullchain.pem" \
        -subj "/CN=retailmind-staging-bootstrap" \
        >/dev/null 2>&1
    install -o root -g root -m 0600 "$TMP_DIR/privkey.pem" "$TLS_DIR/privkey.pem"
    install -o root -g root -m 0644 "$TMP_DIR/fullchain.pem" "$TLS_DIR/fullchain.pem"
fi

chmod 0700 "$TLS_DIR"
chmod 0600 "$TLS_DIR/privkey.pem"
chmod 0644 "$TLS_DIR/fullchain.pem"
echo "[RETAILMIND-HTTPS] TLS paths and ACME webroot prepared."
