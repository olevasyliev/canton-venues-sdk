#!/usr/bin/env bash
# Install the repo's nginx vhost when its conf-version changes, and never leave the site without HTTPS.
# Run on the server by deploy.sh, from the release being deployed:
#   bash current/examples/canton_venues/deploy/vhost.sh cantonvenues.com canton.46-225-216-13.nip.io
#
# Until 30 Nov 2026 deploy.sh installed the repo's port-80-only file, reloaded nginx, and only then ran
# certbot to put the 443 blocks back: seconds without HTTPS on every conf-version bump, and none at all
# if certbot failed (set -e stopped the deploy there; audit C-8). Now the running nginx keeps its
# working config until the new file has its TLS: the new file is tested but not loaded, certbot adds
# TLS to it and reloads nginx itself, and if nginx -t, certbot or the final check fails, the previous
# file (certbot's edit of the last version) goes back, nginx reloads it, and this exits 1.
# The paths can be overridden for the test (tests/test_audit_infra_2026_11_30.py); prints no secrets.
set -euo pipefail

HOST="$1"
OLD_HOST="$2"
NEW="${VENUES_VHOST_NEW:-$(dirname "$0")/nginx.conf}"
VHOST="${VENUES_VHOST:-/etc/nginx/sites-available/canton-venues}"
LINK="${VENUES_VHOST_LINK:-/etc/nginx/sites-enabled/canton-venues}"
# the working vhost is kept here, outside /etc/nginx, so nginx never loads the copy
PREV="${VENUES_VHOST_PREV:-/opt/canton-venues/nginx-vhost.prev}"

# nginx -t passes a config the running master then refuses on reload (a shared zone whose key or size
# changed: conf-version 12, 30 Nov 2026), and "systemctl reload" still exits 0: the refusal shows only
# as an [emerg] line in the error log, so those are counted before and after
ERRLOG="${VENUES_NGINX_ERRLOG:-/var/log/nginx/error.log}"
WAIT_S="${VENUES_RELOAD_WAIT_S:-2}"
emerg() { local n; n="$(grep -c '\[emerg\]' "$ERRLOG" 2>/dev/null || true)"; echo "${n:-0}"; }

version="$(head -1 "$NEW")"
if grep -qF "$version" "$VHOST" 2>/dev/null; then
  exit 0  # this version is in place (as certbot edited it): nothing to do
fi
echo "▸ vhost: $version"

emerg_before="$(emerg)"
had_prev=0
had_link=0
if [ -f "$VHOST" ]; then cp -p "$VHOST" "$PREV"; had_prev=1; fi
if [ -L "$LINK" ] || [ -e "$LINK" ]; then had_link=1; fi

fail() {
  echo "✗ vhost: $1" >&2
  if [ "$had_prev" = 1 ]; then
    install -m 644 "$PREV" "$VHOST"
    echo "  the previous vhost is back in place" >&2
  else
    rm -f "$VHOST"
  fi
  [ "$had_link" = 1 ] || rm -f "$LINK"
  # nginx serves the box's other sites too: reload only a config that passes
  if nginx -t; then
    systemctl reload nginx
  else
    echo "  nginx -t fails even so: nginx keeps the config it has loaded; fix it by hand before any reload" >&2
  fi
  exit 1
}

install -m 644 "$NEW" "$VHOST"
ln -sfn "$VHOST" "$LINK"
# tested, not loaded: until certbot reloads nginx, the running config (with its 443 blocks) serves
nginx -t || fail "the new vhost does not pass nginx -t"
certbot --nginx -d "$HOST" -d "www.$HOST" --keep-until-expiring --non-interactive --agree-tos \
  --register-unsafely-without-email --redirect || fail "certbot did not add TLS for $HOST"
certbot --nginx -d "$OLD_HOST" --non-interactive --agree-tos --register-unsafely-without-email \
  --reinstall --redirect || fail "certbot did not add TLS for $OLD_HOST"
nginx -t || fail "the vhost as certbot left it does not pass nginx -t"
# one 443 listener per server block of the repo's file (cantonvenues.com and the old host), or the
# site would answer on plain HTTP only
blocks="$(grep -c '^server {' "$NEW")"
tls="$(grep -cE '^[[:space:]]*listen[[:space:]]+443' "$VHOST" || true)"
[ "$tls" -ge "$blocks" ] || fail "certbot left $tls IPv4 443 listener(s) for $blocks server block(s)"
systemctl reload nginx
sleep "$WAIT_S"
[ "$(emerg)" -le "$emerg_before" ] || fail "nginx refused the new config on reload: $(grep '\[emerg\]' "$ERRLOG" | tail -1)"
echo "✓ vhost: $version, with TLS"
