# Wexor VPS Bot

A Discord bot that gives users a private Ubuntu 24.04 environment (PRoot) with a web terminal (sshx). No systemd, LXD, LXC or KVM needed.

## Requirements
- Ubuntu or Debian (x86_64 or arm64), run as root (Docker containers work if ptrace is allowed)
- Internet access
- A Discord bot token and your Discord user ID

## Discord setup
1. Create an application at https://discord.com/developers/applications and copy the token from the **Bot** page.
2. Invite the bot with the `bot` and `applications.commands` scopes.
3. Enable Developer Mode in Discord, then right-click your name and choose **Copy User ID**.

## Install
Run as root on a VPS or in a container:

```bash
apt update && apt install git -y
git clone https://github.com/whitigerxgaming-design/Compatible-WvmBot.git
cd Compatible-WvmBot
chmod +x install.sh
./install.sh
```

On a VPS with systemd, the bot starts by itself after a reboot. In a container without systemd, run `vpsbot start` after a restart.

## Manage the bot
| Command | Action |
|---|---|
| `vpsbot start` | Start or restart the bot |
| `vpsbot stop` | Stop the bot |
| `vpsbot logs` | Follow the logs |

## Discord commands
| Command | Who | Action |
|---|---|---|
| `/create user days` | Admin | Give a user a VPS (default 30 days) |
| `/vps number` | Owner or admin | Open the control panel |

Panel buttons: Start, Stop, Restart, Refresh, SSHX, Reinstall (erases files) and Delete (admin only).

## Settings
Edit `/opt/vpsbot/.env`, then run `vpsbot stop && vpsbot start`.

| Name | Default | Meaning |
|---|---|---|
| `DISCORD_TOKEN` | required | Bot token |
| `MAIN_ADMIN_ID` | required | Your user ID |
| `BOT_NAME` | Wexor | Name shown on the panel |
| `VPS_RAM_MB` | 1024 | RAM limit per VPS |
| `VPS_DISK_GB` | 8 | Disk limit per VPS |
| `MAX_VPS` | 10 | Maximum number of VPSs |

To update, run `git -c core.fileMode=false pull && ./install.sh` inside `Compatible-WvmBot`, then `vpsbot stop && vpsbot start`. Your `.env` and VPS files are kept.

## Limitations
- These are not real VPSs: no real root, Docker or systemd.
- Isolation is basic. Users share the network and kernel and can see the process list, so only give access to people you trust.
- RAM and disk limits are checked about every 30 seconds. CPU is not limited.
- Never share your bot token or sshx links.
- Check that your hosting provider allows sharing shells.

## Files
- Bot: `/opt/vpsbot/`
- VPS data: `/srv/vps/`
