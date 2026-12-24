# Wexor VPS Bot

Create and manage VPS environments for your users from Discord, with a browser terminal (SSHX).

## Features
- Detects which VPS types your server can run: PRoot, Docker, LXC or KVM
- Ubuntu 20.04, 22.04, 24.04 and Debian 11, 12, 13
- Control panel with Start, Stop, Restart, Refresh, SSHX, Reinstall and Delete
- SSHX links are sent only to the VPS owner's DM
- Owner, main admin and admin roles

## Requirements
- Ubuntu or Debian server or container, with root access
- x86_64 or arm64
- A Discord bot token and your Discord user ID

## Discord setup
1. Create a bot in the [Developer Portal](https://discord.com/developers/applications).
2. On the **Bot** page, turn on **Message Content Intent** and copy the token.
3. Invite the bot to your server with permission to view channels, send messages and embed links.

## Install
```bash
apt update && apt install git -y
git clone https://github.com/whitigerxgaming-design/Compatible-WvmBot.git
cd Compatible-WvmBot
chmod +x install.sh
./install.sh
```

## Update
```bash
cd Compatible-WvmBot
git -c core.fileMode=false pull
./install.sh
```

## Manage the bot
| Command | Action |
|---|---|
| `vpsbot start` | Start or restart the bot |
| `vpsbot stop` | Stop the bot |
| `vpsbot logs` | Show the logs |

## User commands
| Command | Action |
|---|---|
| `$help` | Show commands |
| `$manage [number]` | Open your VPS panel |
| `$myvps` | List your VPSs |
| `$ping` | Bot latency |
| `$uptime` | Host uptime |

## Admin commands
| Command | Action |
|---|---|
| `$create <ramGB> <cpu> <diskGB> @user [days]` | Create a VPS (default 30 days) |
| `$manage @user` | Open a user's VPS panel |
| `$list` | List all VPSs |
| `$node` | Free slots and supported types |
| `$extend <number> <days>` | Add time |
| `$delete <number>` | Delete a VPS immediately, without confirmation |
| `$admins` | List admins |

## Roles
| Command | Who can use it | Result |
|---|---|---|
| `$add-admin @user` | Owner | Makes a main admin |
| `$admin-add @user` | Owner, main admin | Makes an admin |
| `$admin-remove @user` | Owner, main admin | Removes an admin (only the owner can remove a main admin) |

## Settings
Edit `/opt/vpsbot/.env`, then run `vpsbot start`.

| Name | Meaning |
|---|---|
| `DISCORD_TOKEN` | Bot token |
| `MAIN_ADMIN_ID` | Owner's user ID |
| `BOT_NAME` | Name shown in messages |
| `NODE_SLOTS` | Maximum number of VPSs (default 100) |

## Notes
- PRoot environments are not full virtual machines. They have no real root, Docker or systemd, and share the host network. Only give access to people you trust.
- Docker and PRoot disk limits are soft. PRoot RAM limits are also soft.
- After the bot restarts, VPSs are stopped. Users can press **Start**.
- Never share your bot token or SSHX links.
- Check that your hosting provider allows you to share servers.
