#!/usr/bin/env bash
# Deploy Canton Venues from a git ref, never from the working tree.
#   examples/canton_venues/deploy/deploy.sh [ref]     (default: HEAD)
# Prints no secrets: the server's .env stays on the server and nothing here reads it.
set -euo pipefail

SERVER="${VENUES_SERVER:-root@46.225.216.13}"
HOST="cantonvenues.com"
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
SHA="$(git -C "$REPO" rev-parse --short "${1:-HEAD}")"

echo "▸ release $SHA"
git -C "$REPO" archive --format=tar "$SHA" | ssh "$SERVER" "
  set -e
  mkdir -p /opt/canton-venues/releases/$SHA /var/www/canton-venues/api/v1
  tar xf - -C /opt/canton-venues/releases/$SHA"

ssh "$SERVER" "
  set -e
  cd /opt/canton-venues
  test -d .venv || python3 -m venv .venv
  .venv/bin/pip install -q --upgrade \"./releases/$SHA[venues,video]\"
  ln -sfn releases/$SHA current
  install -m 644 current/examples/canton_venues/site/index.html current/examples/canton_venues/site/*.png \
    current/examples/canton_venues/site/llms.txt current/examples/canton_venues/site/robots.txt /var/www/canton-venues/
  install -m 644 current/examples/canton_venues/site/api-index.json /var/www/canton-venues/api/v1/index.json
  # the ChatGPT plugin review's demo recording (chatgpt-plugin/plugin.json review.demo_recording_url)
  install -D -m 644 current/examples/canton_venues/site/demo/chatgpt.mp4 /var/www/canton-venues/demo/chatgpt.mp4
  # the 13.5 s film "now in ChatGPT and Claude" (15 Dec 2026), posted on X by xone.py from a one-off timer
  install -D -m 644 current/examples/canton_venues/site/demo/canton-venues-chatgpt-claude.mp4 /var/www/canton-venues/demo/canton-venues-chatgpt-claude.mp4
  # the MCP registry's proof that we hold cantonvenues.com (public key only; the private half is not on the box)
  install -D -m 644 current/examples/canton_venues/site/.well-known/mcp-registry-auth /var/www/canton-venues/.well-known/mcp-registry-auth
  # OpenAI's domain check for the ChatGPT plugin (a public token, not a secret)
  install -D -m 644 current/examples/canton_venues/site/.well-known/openai-apps-challenge /var/www/canton-venues/.well-known/openai-apps-challenge
  # the build page changes only with the code: written once per deploy (build_page.py)
  (cd current/examples/canton_venues && /opt/canton-venues/.venv/bin/python build_page.py --out /var/www/canton-venues)
  (cd current/examples/canton_venues && /opt/canton-venues/.venv/bin/python pricing_page.py --out /var/www/canton-venues)
  (cd current/examples/canton_venues && /opt/canton-venues/.venv/bin/python legal_pages.py --out /var/www/canton-venues)
  (cd current/examples/canton_venues && /opt/canton-venues/.venv/bin/python about_page.py --out /var/www/canton-venues)
  install -m 644 current/examples/canton_venues/deploy/canton-venues.service current/examples/canton_venues/deploy/canton-venues-mcp.service current/examples/canton_venues/deploy/canton-venues-contact.service \
    current/examples/canton_venues/deploy/canton-venues-study.service current/examples/canton_venues/deploy/canton-venues-study.timer \
    current/examples/canton_venues/deploy/canton-venues-crosscheck.service current/examples/canton_venues/deploy/canton-venues-crosscheck.timer \
    current/examples/canton_venues/deploy/canton-venues-weekly.service current/examples/canton_venues/deploy/canton-venues-weekly.timer \
    current/examples/canton_venues/deploy/canton-venues-watchdog.service current/examples/canton_venues/deploy/canton-venues-watchdog.timer \
    current/examples/canton_venues/deploy/canton-venues-quotecheck.service current/examples/canton_venues/deploy/canton-venues-quotecheck.timer \
    current/examples/canton_venues/deploy/canton-venues-arkiv.service current/examples/canton_venues/deploy/canton-venues-arkiv.timer \
    current/examples/canton_venues/deploy/canton-venues-selfcheck.service current/examples/canton_venues/deploy/canton-venues-selfcheck.timer \
    current/examples/canton_venues/deploy/canton-venues-xauto.service current/examples/canton_venues/deploy/canton-venues-xauto.timer /etc/systemd/system/
  # the units' ReadWritePaths (30 Nov 2026) name these: a hardened service cannot create them itself,
  # so they are made here when missing (never truncated)
  mkdir -p /var/www/canton-venues-state
  mkdir -p -m 700 /opt/canton-venues/x
  test -e /opt/canton-venues/contact.jsonl || install -m 600 /dev/null /opt/canton-venues/contact.jsonl
  # nothing runs as root (25 Dec 2026): canton-venues collects, checks and posts; the two services
  # strangers reach have users of their own, each owning its one log and holding none of the keys
  for u in canton-venues canton-mcp canton-contact; do id \$u >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin \$u; done
  chown canton-contact:canton-contact /opt/canton-venues/contact.jsonl
  install -d -o canton-mcp -g canton-mcp -m 750 /var/www/canton-venues-state/mcp
  for f in mcp-calls.jsonl mcp-calls.jsonl.1; do
    test -e /var/www/canton-venues-state/\$f && test ! -e /var/www/canton-venues-state/mcp/\$f && mv /var/www/canton-venues-state/\$f /var/www/canton-venues-state/mcp/
  done || true
  chown -R canton-mcp:canton-mcp /var/www/canton-venues-state/mcp
  # what this script and the pages above wrote as root goes to the user whose services rewrite it
  chown -R canton-venues:canton-venues /var/www/canton-venues /opt/canton-venues/x
  find /var/www/canton-venues-state -path /var/www/canton-venues-state/mcp -prune -o -exec chown -h canton-venues:canton-venues {} +
  # the contact form gets the bot's token and the owner's chat, none of the other keys
  umask 077
  grep -E '^(TELEGRAM_BOT_TOKEN|CONTACT_CHAT_ID)=' /opt/canton-venues/.env > /opt/canton-venues/contact.env || true
  umask 022
  # the release is read-only to the hardened services, so Python could not cache its bytecode there and
  # would compile collect.py and the rest on every start and every timer run: compiled once here
  /opt/canton-venues/.venv/bin/python -m compileall -q current/examples/canton_venues >/dev/null || true
  # (re)install the vhost only when the repo's conf-version changes; certbot then adds TLS. vhost.sh
  # keeps the working config live until certbot is done and puts it back if anything fails (exit 1)
  bash current/examples/canton_venues/deploy/vhost.sh $HOST
  systemctl daemon-reload
  systemctl enable canton-venues canton-venues-mcp canton-venues-contact >/dev/null 2>&1
  # the study timer is enabled once and never restarted here: it only writes spreads.json
  systemctl is-enabled canton-venues-study.timer >/dev/null 2>&1 || systemctl enable --now canton-venues-study.timer
  # the daily cross-check timer, enabled once like the study's (OnCalendar, not Persistent: enabling never fires it)
  systemctl is-enabled canton-venues-crosscheck.timer >/dev/null 2>&1 || systemctl enable --now canton-venues-crosscheck.timer
  # the weekly card's timer, the same way (OnCalendar, not Persistent). Its first card appears on its
  # first run; deploy does not run it
  systemctl is-enabled canton-venues-weekly.timer >/dev/null 2>&1 || systemctl enable --now canton-venues-weekly.timer
  # the watchdog's timer, enabled once: every ten minutes it reads the live site and messages the owner
  # on Telegram only when the snapshot is over 30 min old, and once when it is fresh again
  systemctl is-enabled canton-venues-watchdog.timer >/dev/null 2>&1 || systemctl enable --now canton-venues-watchdog.timer
  # the quote check's timer, hourly at :20: our pool math against the venues' own quotes
  systemctl is-enabled canton-venues-quotecheck.timer >/dev/null 2>&1 || systemctl enable --now canton-venues-quotecheck.timer
  # the Arkiv log's timer, hourly at :25 after the quote check: the snapshot written to Arkiv's testnet
  systemctl is-enabled canton-venues-arkiv.timer >/dev/null 2>&1 || systemctl enable --now canton-venues-arkiv.timer
  # the self-check's timer, hourly at :40: are the published figures whole and do they add up (selfcheck.py)
  systemctl is-enabled canton-venues-selfcheck.timer >/dev/null 2>&1 || systemctl enable --now canton-venues-selfcheck.timer
  # the X posts' timer, 10:00 and 15:30 Barcelona time (xauto.py). Enabling it changes who drafts, not who posts: without
  # XAUTO=live in .env it only sends drafts to the owner. The first start by hand writes its sign of life, which
  # is what keeps the collector's older daily draft quiet
  systemctl is-enabled canton-venues-xauto.timer >/dev/null 2>&1 || { systemctl enable --now canton-venues-xauto.timer; systemctl start canton-venues-xauto.service || true; }
  systemctl restart canton-venues canton-venues-mcp canton-venues-contact
  sleep 3
  systemctl is-active canton-venues canton-venues-mcp canton-venues-contact
  ls -1t releases | tail -n +6 | sed 's|^|releases/|' | xargs -r rm -r --"

echo "✓ https://$HOST"
