#!/bin/bash
# No systemd, LXD or KVM needed. Run as root inside Ubuntu/Debian.
set -e
[ "$EUID" -eq 0 ] || { echo "Run as root"; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)"; APP=/opt/vpsbot
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y proot python3 python3-venv curl ca-certificates util-linux procps
case "$(uname -m)" in x86_64) ARCH=amd64;; aarch64) ARCH=arm64;; *) echo "Unsupported CPU"; exit 1;; esac

mkdir -p $APP /srv/vps; chmod 700 $APP; chmod 711 /srv/vps
command -v sshx >/dev/null || curl -sSf https://sshx.io/get | sh

if [ ! -f $APP/base.tar.gz ]; then
  URL=https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release
  SUMS="$(curl -fsSL $URL/SHA256SUMS)"
  LINE="$(echo "$SUMS" | grep "base-$ARCH.tar.gz" | tail -n1)"
  FILE="${LINE##*[ *]}"
  curl -fL "$URL/$FILE" -o $APP/base.part
  echo "${LINE%% *}  $APP/base.part" | sha256sum -c -
  mv $APP/base.part $APP/base.tar.gz
fi

echo "Testing PRoot..."
proot -0 -r / /bin/true || { echo "This host blocks ptrace, so PRoot cannot run here."; exit 1; }

cp "$SRC/bot.py" $APP/
python3 -m venv $APP/venv
$APP/venv/bin/pip install -q -U "discord.py>=2.4" python-dotenv psutil

if [ ! -f $APP/.env ]; then
  read -rsp "Discord bot token: " T; echo
  read -rp "Your Discord user ID: " A
  (umask 077; printf 'DISCORD_TOKEN=%s\nMAIN_ADMIN_ID=%s\nBOT_NAME=Wexor\nVPS_RAM_MB=1024\nVPS_DISK_GB=8\nMAX_VPS=10\n' "$T" "$A" > $APP/.env)
fi

cat > $APP/run.sh <<'RUN'
#!/bin/bash
cd /opt/vpsbot
while true; do venv/bin/python bot.py; echo "Bot exited, restarting in 5s"; sleep 5; done
RUN
cat > /usr/local/bin/vpsbot <<'CTL'
#!/bin/bash
stop() { [ -f /opt/vpsbot/pid ] && kill -- -"$(cat /opt/vpsbot/pid)" 2>/dev/null; rm -f /opt/vpsbot/pid; }
case "$1" in
  start) stop; setsid nohup bash /opt/vpsbot/run.sh >>/opt/vpsbot/bot.log 2>&1 & echo $! >/opt/vpsbot/pid; echo started;;
  stop) stop; echo stopped;;
  logs) tail -n 50 -f /opt/vpsbot/bot.log;;
  *) echo "usage: vpsbot start|stop|logs";;
esac
CTL
chmod +x /usr/local/bin/vpsbot
vpsbot start
echo "Done. Logs: vpsbot logs"
