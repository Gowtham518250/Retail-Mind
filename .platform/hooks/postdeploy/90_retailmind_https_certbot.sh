#!/usr/bin/env bash
set -Eeuo pipefail

LOG_FILE="/var/log/retailmind-https-setup.log"
exec > >(tee -a "$LOG_FILE") 2>&1

TLS_DIR="/etc/retailmind-tls"
WEBROOT="/var/www/letsencrypt"
CERTBOT_DIR="/opt/retailmind-certbot"
RENEW_SCRIPT="/usr/local/sbin/retailmind-install-ip-cert.sh"
TIMER_SERVICE="/etc/systemd/system/retailmind-certbot-renew.service"
TIMER_UNIT="/etc/systemd/system/retailmind-certbot-renew.timer"
API_CNAME="retailmind-api-staging.ap-southeast-2.elasticbeanstalk.com"

log() { echo "[RETAILMIND-HTTPS] $*"; }
trap 'status=$?; log "HTTPS setup stopped with exit code ${status}; the backend deployment remains intact. Keep port 443 closed until a trusted certificate is verified."; exit 0' ERR

# Never make an application deployment fail just because the CA or package
# index is temporarily unavailable. In that case port 443 remains closed at
# the security group and the old HTTP API is left unchanged.
setup_https() {
    install -d -o root -g root -m 0755 "$WEBROOT/.well-known/acme-challenge"
    install -d -o root -g root -m 0700 "$TLS_DIR"

    # Locate the Python 3.11 interpreter installed by the Elastic Beanstalk
    # Python platform. Do not modify the application's own virtualenv.
    BASE_PYTHON=""
    shopt -s nullglob
    for candidate in /var/app/venv/staging-*/bin/python3 /var/app/venv/staging-*/bin/python; do
        if [[ -x "$candidate" ]] && "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
            BASE_PYTHON="$candidate"
            break
        fi
    done
    shopt -u nullglob
    if [[ -z "$BASE_PYTHON" ]]; then
        for candidate in /usr/bin/python3.11 /usr/local/bin/python3.11; do
            if [[ -x "$candidate" ]]; then BASE_PYTHON="$candidate"; break; fi
        done
    fi
    if [[ -z "$BASE_PYTHON" ]]; then
        log "Could not find Python 3.11 to install isolated Certbot; HTTPS was not enabled."
        return 0
    fi

    if [[ ! -x "$CERTBOT_DIR/bin/certbot" ]]; then
        log "Installing Certbot in an isolated virtual environment."
        "$BASE_PYTHON" -m venv "$CERTBOT_DIR"
        "$CERTBOT_DIR/bin/python" -m pip install --upgrade pip
        "$CERTBOT_DIR/bin/python" -m pip install 'certbot>=5.4,<6'
    fi
    VERSION_TEXT="$("$CERTBOT_DIR/bin/certbot" --version)"
    VERSION="${VERSION_TEXT##* }"
    IFS=. read -r VERSION_MAJOR VERSION_MINOR _VERSION_PATCH <<< "$VERSION"
    if ! [[ "$VERSION_MAJOR" =~ ^[0-9]+$ && "$VERSION_MINOR" =~ ^[0-9]+$ ]] \
        || (( 10#$VERSION_MAJOR < 5 || (10#$VERSION_MAJOR == 5 && 10#$VERSION_MINOR < 4) )); then
        log "Certbot version is older than 5.4; HTTPS was not enabled."
        return 0
    fi

    # Use the EC2 instance metadata service (IMDSv2) to discover the active
    # public IPv4. No public IP, credentials, or account secrets are logged.
    TOKEN="$(curl -fsS --connect-timeout 2 --max-time 4 -X PUT \
        'http://169.254.169.254/latest/api/token' \
        -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')"
    PUBLIC_IP="$(curl -fsS --connect-timeout 2 --max-time 4 \
        -H "X-aws-ec2-metadata-token: $TOKEN" \
        'http://169.254.169.254/latest/meta-data/public-ipv4')"
    if ! [[ "$PUBLIC_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
        log "Instance metadata did not return a valid public IPv4; HTTPS was not enabled."
        return 0
    fi

    CERT_NAME="retailmind-ip-${PUBLIC_IP//./-}"
    CERT_LINEAGE="/etc/letsencrypt/live/$CERT_NAME"

    # Install the deploy hook before issuance so renewals and first issuance
    # both copy the current lineage into the Nginx TLS path and reload safely.
    cat > "$RENEW_SCRIPT" <<'HOOK'
#!/usr/bin/env bash
set -Eeuo pipefail
TLS_DIR="/etc/retailmind-tls"
LINEAGE="${RENEWED_LINEAGE:-}"
if [[ -z "$LINEAGE" || ! -s "$LINEAGE/fullchain.pem" || ! -s "$LINEAGE/privkey.pem" ]]; then
    echo "[RETAILMIND-HTTPS] Certbot deploy hook could not find renewed certificate files." >&2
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
HOOKÚ[ÙÍL‰‘S‘U×ÔÐÔ’T‚‚ˆÑT•ÓÒÏLˆYˆÖÈ\È‰ÑT•ÓS‘PQÑKÙ[ÚZ[‹œ[Hˆ	‰ˆ\È‰ÑT•ÓS‘PQÑKÜš]šÙ^Kœ[HˆWNÈ[‚ˆYˆÜ[œÜÛLHZ[ˆ‰ÑT•ÓS‘PQÑKØÙ\œ[Hˆ[›ÛÝ]XÚXÚÚ\‰P“P×ÒTˆ‹Ù]‹Û[‰ŒHˆ	‰ˆÜ[œÜÛLHZ[ˆ‰ÑT•ÓS‘PQÑKØÙ\œ[Hˆ[›ÛÝ]XÚXÚÙ[™MÌŽ‹Ù]‹Û[‰ŒNÈ[‚ˆÑT•ÓÒÏLBˆÙÈH˜[YÙ\YšXØ]H›ÜˆHÝ\œ™[[œÝ[˜ÙHT\È[™XYH[œÝ[Y[ˆÙ\›Ýˆ‚ˆšBˆšB‚ˆYˆÖÈ‰ÑT•ÓÒÈˆY\HWNÈ[‚ˆÙÈ”™\]Y\Ý[™ÈHÚÜ[]™YX›XÈTÙ\YšXØ]Hœ›ÛH]	ÜÈ[˜Üž\ˆ‚ˆ‰ÑT•“ÕÑT‹Øš[‹ØÙ\›ÝˆÙ\Û›HK[›Û‹Z[\˜XÝ]™HK\]ZY]ˆKXYÜ™YK]ÜÈK\™YÚ\Ý\‹][œØY™[K]Ú]Ý]Y[XZ[ˆK\™Y™\œ™Y\›Ùš[HÚÜ]™YˆK]ÙXœ›ÛÝK]ÙXœ›ÛÝ\]‰ÑP”“ÓÕˆˆKZ\XY™\ÜÈ‰P“P×ÒTˆKXÙ\[˜[YH‰ÑT•ÓSQH‚ˆšB‚ˆYˆÖÈH\È‰ÑT•ÓS‘PQÑKÙ[ÚZ[‹œ[HˆH\È‰ÑT•ÓS‘PQÑKÜš]šÙ^Kœ[HˆWHˆHÜ[œÜÛLHZ[ˆ‰ÑT•ÓS‘PQÑKØÙ\œ[Hˆ[›ÛÝ]XÚXÚÚ\‰P“P×ÒTˆ‹Ù]‹Û[‰ŒHˆHÜ[œÜÛLHZ[ˆ‰ÑT•ÓS‘PQÑKØÙ\œ[Hˆ[›ÛÝ]XÚXÚÙ[™‹Ù]‹Û[‰ŒNÈ[‚ˆÙÈ“]	ÜÈ[˜Üž\Y›Ý›ÝšYHHÝ\œ™[H˜[YÙ\YšXØ]H›Üˆ\È[œÝ[˜ÙHTˆÜÈ]\Ý™[XZ[ˆÛÜÙYˆ‚ˆ™]\›ˆˆšB‚ˆ‘S‘UÑQÓS‘PQÑOH‰ÑT•ÓS‘PQÑHˆ‰‘S‘U×ÔÐÔ’T‚‚ˆÈ™K\[ˆÙ\›Ý]™\žHÚ^Ý\œÎÈ]ÈÝÛˆ™[™]Ø[Ú[™ÝÈXÚY\ÈÚ[ˆÂˆÈ™[™]ÈHMŒZÝ\ˆÙ\YšXØ]KˆH\ÞHÛÚÈ™[ØYÈ™Ú[žÛ›HÚ[‚ˆÈÙ\›ÝÝXØÙ\ÜÙ[HØZ[œÈH™\XÙ[Y[Ù\YšXØ]K‚ˆØ]ˆ‰SQT—ÔÑT•’PÑHˆSÑ—ÔÑT•’PÑB–Õ[š]B‘\ØÜš\[ÛT™[™]È™]Z[Z[™ÚÜ[]™Y]	ÜÈ[˜Üž\TÙ\YšXØ]B•Ø[Ï[™]ÛÜšË[Û›[™K\™Ù]Y\[™]ÛÜšË[Û›[™K\™Ù]‚–ÔÙ\šXÙWB•\O[Û™\ÚÝ‘^XÔÝ\IÑT•“ÕÑT‹Øš[‹ØÙ\›Ý™[™]ÈK\]ZY]KY\ÞKZÛÚÈ	‘S‘U×ÔÐÔ’T‘SÑ—ÔÑT•’PÑB‚ˆØ]ˆ‰SQT—ÕS’Uˆ	ÑSÑ—ÕSQT‰Â–Õ[š]B‘\ØÜš\[ÛPÚXÚÈ™]Z[Z[™TÙ\YšXØ]H™[™]Ø[‚–Õ[Y\—B“Û›ÛÝÙXÏLLZ[‚“Û•[š]XÝ]™TÙXÏMš”˜[™ÛZ^™Y[^TÙXÏLŒZ[‚”\œÚ\Ý[]YB‚–Ò[œÝ[B•Ø[YžO][Y\œË\™Ù]‘SÑ—ÕSQT‚‚ˆÞ\Ý[XÝY[[Û‹\™[ØYˆÞ\Ý[XÝ[˜X›HK[›ÝÈ™]Z[Z[™XÙ\›Ý\™[™]Ë[Y\‚‚ˆÈÛÛ™š\›HH[›š[™ÈÈšÜÝ\ÈH\ÝYÙ\YšXØ]H™Y›Ü™BˆÈÜ[š[™ÈËˆ™Ú[ž	ÜÈÙ[‹\ÚYÛ™Y›ÛÝÝ˜\Ù\YšXØ]H\È™]™\ˆ^ÜÙY‚ˆ™Ú[ž]ˆÙÈ•\ÝYTÙ\YšXØ]H\È[œÝ[Y›ÜˆHÝ\œ™[X›XÈY™\ÜËˆÈ\È™XYH›Üˆ^\›˜[™\šYšXØ][Û‹ˆ‚ŸB‚œÙ]\ÚÂ™^]