#!/usr/bin/env bash
set -Eeuo pipefail
LOG_FILE="/var/log/retailmind-https-setup.log"
exec > >(tee -a "$LOG_FILE") 2>&1
log() { echo "[RETAILMIND-HTTPS] $*"; }
trap 'rc=$?; log "setup stopped (exit $rc); backend deploy remains intact; keep port 443 closed until a trusted certificate is verified."; exit 0' ERR

TLS_DIR="/etc/retailmind-tls"
WEBROOT="/var/www/letsencrypt"
CERTBOT_DIR="/opt/retailmind-certbot"
RENEW_HOOK="/usr/local/sbin/retailmind-install-ip-cert.sh"

setup_https() {
    install -d -o root -g root -m 0755 "$WEBROOT/.well-known/acme-challenge"
    install -d -o root -g root -m 0700 "$TLS_DIR"

    # Use the Elastic Beanstalk Python 3.11 interpreter, but isolate Certbot.
    BASE_PYTHON=""
    shopt -s nullglob
    for candidate in /var/app/venv/staging-*/bin/python3 /var/app/venv/staging-*/bin/python; do
        if [[ -x "$candidate" ]] && "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
            BASE_PYTHON="$candidate"
            break
        fi
    done
    shopt -u nullglob
    if [[ -z "$BASE_PYTHON" && -x /usr/bin/python3.11 ]]; then BASE_PYTHON=/usr/bin/python3.11; fi
    if [[ -z "$BASE_PYTHON" ]]; then log "Python 3.11 not found; HTTPS was not enabled."; return 0; fi

    if [[ ! -x "$CERTBOT_DIR/bin/certbot" ]]; then
        "$BASE_PYTHON" -m venv "$CERTBOT_DIR"
        "$CERTBOT_DIR/bin/python" -m pip install --upgrade pip
        "$CERTBOT_DIR/bin/python" -m pip install 'certbot>=5.4,<6'
    fi

    # Read the instance public IPv4 through IMDSv2; never print the token.
    TOKEN="$(curl -fsS --connect-timeout 2 --max-time 4 -X PUT \
        'http://169.254.169.254/latest/api/token' \
        -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')"
    PUBLIC_IP="$(curl -fsS --connect-timeout 2 --max-time 4 \
        -H "X-aws-ec2-metadata-token: $TOKEN" \
        'http://169.254.169.254/latest/meta-data/public-ipv4')"
    if ! [[ "$PUBLIC_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
        log "No usable public IPv4 found; HTTPS was not enabled."
        return 0
    fi

    CERT_NAME="retailmind-ip-$(printf '%s' "$PUBLIC_IP" | tr '.' '-')"
    LINEAGE="/etc/letsencrypt/live/$CERT_NAME"

    # Certbot calls this deploy hook after initial issuance and each renewal.
    cat > "$RENEW_HOOK" <<'HOOK'
#!/usr/bin/env bash
set -Eeuo pipefail
TLS_DIR="/etc/retailmind-tls"
LINEAGE="$RENEWED_LINEAGE"
if [[ -z "$LINEAGE" || ! -s "$LINEAGE/fullchain.pem" || ! -s "$LINEAGE/privkey.pem" ]]; then
    echo "[RETAILMIND-HTTPS] Certbot did not provide certificate files." >&2
    exit 1
fi
TMP_DIR="$(mktemp -d "$TLS_DIR/renew.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
install -o root -g root -m 0644 "$LINEAGE/fullchain.pem" "$TMP_DIR/fullchain.pem"
install -o root -g root -m 0600 "$LINEAGE/privkey.pem" "$TMP_DIR/privkey.pem"
mv -f "$TMP_DIR/fullchain.pem" "$TLS_DIR/fullchain.pem"
mv -f "$TMP_DIR/privkey.pem" "$TLS_DIR/privkey.pem"
nginx -t
systemctl reload nginx
echo "[RETAILMIND-HTTPS] Trusted certificate installed and Nginx reloaded."
HOOK
    chmod 0750 "$RENEW_HOOK"

    # Renew early if the current certificate does not match this public IP or
    # has less than 48 hours remaining. IP certificates last 160 hours.
    if [[ ! -s "$LINEAGE/cert.pem" ]] \
        || ! openssl x509 -in "$LINEAGE/cert.pem" -noout -checkip "$PUBLIC_IP" >/dev/null 2>&1 \
        || ! openssl x509 -in "$LINEAGE/cert.pem" -noout -checkend 172800 >/dev/null 2>&1; then
        "$CERTBOT_DIR/bin/certbot" certonly --non-interactive --quiet \
            --agree-tos --register-unsafely-without-email \
            --preferred-profile shortlived \
            --webroot --webroot-path "$WEBROOT" \
            --ip-address "$PUBLIC_IP" --cert-name "$CERT_NAME"
    fi

    if [[ ! -s "$LINEAGE/cert.pem" ]] \
        || ! openssl x509 -in "$LINEAGE/cert.pem" -noout -checkip "$PUBLIC_IP" >/dev/null 2>&1 \
        || ! openssl x509 -in "$LINEAGE/cert.pem" -noout -checkend 86400 >/dev/null 2>&1; then
        log "A trusted certificate for this IP was not obtained; port 443 must remain closed."
        return 0
    fi

    RENEWED_LINEAGE="$LINEAGE" "$RENEW_HOOK"

    cat > /etc/systemd/system/retailmind-certbot-renew.service <<'SERVICE'
[Unit]
Description=Renew Retail Mind short-lived Let's Encrypt IP certificate
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
ExecStart=/opt/retailmind-certbot/bin/certbot renew --quiet --deploy-hook /usr/local/sbin/retailmind-install-ip-cert.sh
SERVICE
    cat > /etc/systemd/system/retailmind-certbot-renew.timer <<'TIMER'
[Unit]
Description=Check Retail Mind IP certificate renewal
[Timer]
OnBootSec=10min
OnUnitActiveSec=6h
RandomizedDelaySec=20min
Persistent=true
[Install]
WantedBy=timers.target
TIMER
    systemctl daemon-reload
    systemctl enable --now retailmind-certbot-renew.timer
    nginx -t
    log "Trusted IP certificate installed; Nginx HTTPS listener is ready for verification."
}

setup_https
exit 0
