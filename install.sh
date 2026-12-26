#!/bin/bash
set -e
[ "$EUID" -eq 0 ] || { echo "Run as root"; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)"; APP=/opt/vpsbot
export DEBIAN_FRONTEND=noninteractive PATH="$PATH:/snap/bin"
apt-get update
apt-get install -y python3 python3-venv curl ca-certificates util-linux procps tar
apt-get install -y neofetch || echo "neofetch not available"
apt-get install -y proot || echo "Basic VPS type not available"

# LXC/KVM (LXD) and Docker need systemd. A failure here only hides that VPS type.
if [ -d /run/systemd/system ]; then
  if ! lxc storage list >/dev/null 2>&1; then
    { apt-get install -y snapd && snap install lxd; } || echo "LXD could not be installed"
  fi
  if lxc storage list >/dev/null 2>&1 && [ -z "$(lxc storage list --format csv)" ]; then
    lxd init --auto || echo "LXD could not start (is nesting enabled?)"
  fi
  command -v docker >/dev/null || apt-get install -y docker.io || echo "Docker not available"
  if command -v docker >/dev/null; then
    # Docker blocks forwarded traffic, which would cut LXD VPSs off the internet
    mkdir -p /etc/systemd/system/docker.service.d
    cat > /etc/systemd/system/docker.service.d/lxd.conf <<'DROP'
[Service]
ExecStartPost=-/usr/sbin/iptables -I DOCKER-USER -i lxdbr0 -j ACCEPT
ExecStartPost=-/usr/sbin/iptables -I DOCKER-USER -o lxdbr0 -j ACCEPT
DROP
    systemctl daemon-reload
    systemctl enable docker || true
    systemctl restart docker || echo "Docker could not start"
  fi
  if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    ufw allow in on lxdbr0 || true
    ufw route allow in on lxdbr0 || true
    ufw route allow out on lxdbr0 || true
  fi
fi

# Turn off the original bot service so two bots don't share one token
if grep -qs "Wexor VPS Discord Bot" /etc/systemd/system/bot.service; then
  systemctl disable --now bot 2>/dev/null || true
fi

mkdir -p $APP /srv/vps; chmod 700 $APP; chmod 711 /srv/vps
command -v sshx >/dev/null || curl -sSf https://sshx.io/get | sh
cp "$SRC/bot.py" $APP/
python3 -m venv $APP/venv
$APP/venv/bin/pip install -q -U "discord.py>=2.4" python-dotenv psutil

if [ ! -f $APP/.env ]; then
  read -rsp "Discord bot token: " T; echo
  read -rp "Your Discord user ID: " A
  (umask 077; printf 'DISCORD_TOKEN=%s\nMAIN_ADMIN_ID=%s\nBOT_NAME=Wexor\nNODE_SLOTS=100\n' "$T" "$A" > $APP/.env)
fi

if [ -d /run/systemd/system ]; then
  cat > /etc/systemd/system/vpsbot.service <<'UNIT'
[Unit]
Description=VPS Discord Bot
After=network-online.target
Wants=network-online.target
[Service]
ExecStart=/opt/vpsbot/venv/bin/python /opt/vpsbot/bot.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
  cat > /usr/local/bin/vpsbot <<'CTL'
#!/bin/bash
case "$1" in
  start) systemctl restart vpsbot;;
  stop) systemctl stop vpsbot;;
  logs) journalctl -u vpsbot -n 50 -f;;
esac
CTL
  systemctl daemon-reload; systemctl enable vpsbot
else
  cat > /usr/local/bin/vpsbot <<'CTL'
#!/bin/bash
stop() { [ -f /opt/vpsbot/pid ] && kill -- -"$(cat /opt/vpsbot/pid)" 2>/dev/null; rm -f /opt/vpsbot/pid; }
case "$1" in
  start) stop; setsid nohup bash -c 'while true; do /opt/vpsbot/venv/bin/python -u /opt/vpsbot/bot.py; sleep 5; done' >>/opt/vpsbot/bot.log 2>&1 & echo $! >/opt/vpsbot/pid;;
  stop) stop;;
  logs) tail -n 50 -f /opt/vpsbot/bot.log;;
esac
CTL
fi
chmod +x /usr/local/bin/vpsbot
vpsbot start
echo "Done. Logs: vpsbot logs"
