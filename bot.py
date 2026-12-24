import os, json, time, shutil, signal, asyncio, subprocess, secrets, re, hashlib, platform, urllib.request
from typing import Union
import discord, psutil
from discord.ext import commands, tasks
from dotenv import load_dotenv

APP = os.path.dirname(os.path.abspath(__file__))
load_dotenv(f"{APP}/.env")
os.environ["PATH"] += ":/snap/bin"
os.environ.setdefault("HOME", "/root")
TOKEN = os.environ["DISCORD_TOKEN"]
OWNER = int(os.environ["MAIN_ADMIN_ID"])
NAME = os.getenv("BOT_NAME", "Wexor")
SLOTS = int(os.getenv("NODE_SLOTS", "100"))
DATA, DB, ADB, IMG = "/srv/vps", f"{APP}/vps.json", f"{APP}/admins.json", f"{APP}/images"
CERT = "/etc/ssl/certs/ca-certificates.crt"
CORES = sorted(os.sched_getaffinity(0))
OSES = {"ubuntu:24.04": "Ubuntu 24.04 LTS", "ubuntu:22.04": "Ubuntu 22.04 LTS",
        "ubuntu:20.04": "Ubuntu 20.04 LTS", "debian:13": "Debian 13 (Trixie)",
        "debian:12": "Debian 12 (Bookworm)", "debian:11": "Debian 11 (Bullseye)"}
TYPES = {"proot": "PRoot", "docker": "Docker", "lxc": "LXC", "kvm": "KVM"}

def load(path):
    return json.load(open(path)) if os.path.exists(path) else {}

def save(path, data):
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, indent=2)
    os.replace(path + ".tmp", path)

db, admins = load(DB), load(ADB)
running, locks, live = {}, {}, {}   # running: id -> (process, link, start time)

def lock(i): return locks.setdefault(i, asyncio.Lock())
def is_admin(uid): return uid == OWNER or str(uid) in admins
def is_main(uid): return uid == OWNER or admins.get(str(uid)) == "main"
def kind(v): return v.get("type", "proot")
def spec(v): return v.get("ram", 1024), v.get("cpu", len(CORES)), v.get("disk", 8)
def online(i): return i in running and running[i][0].returncode is None

async def sh(*cmd, timeout=600):
    p = await asyncio.create_subprocess_exec(*cmd, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        return 1, "timed out"
    return p.returncode, out.decode(errors="replace")

async def must(*cmd):
    rc, out = await sh(*cmd)
    if rc:
        raise RuntimeError(out[-500:])
    return out

async def detect():
    """Which VPS types can this server really run?"""
    found = []
    if shutil.which("proot") and (await sh("proot", "-0", "-r", "/", "/bin/true", timeout=20))[0] == 0:
        found.append("proot")
    if shutil.which("docker") and (await sh("docker", "info", timeout=30))[0] == 0:
        found.append("docker")
    if shutil.which("lxc"):
        rc, out = await sh("lxc", "storage", "list", "--format", "csv", timeout=30)
        if rc == 0 and out.strip():
            found.append("lxc")
            if os.path.exists("/dev/kvm"):
                found.append("kvm")
    return found

def fetch_image(key):
    """Download an official Ubuntu/Debian filesystem once and keep it."""
    path = f"{IMG}/{key.replace(':', '-')}.tar.gz"
    if os.path.exists(path):
        return path
    repo, tag = key.split(":")
    with urllib.request.urlopen("https://auth.docker.io/token?service=registry.docker.io"
                                f"&scope=repository:library/{repo}:pull", timeout=60) as r:
        token = json.load(r)["token"]
    def get(part):
        req = urllib.request.Request(f"https://registry-1.docker.io/v2/library/{repo}/{part}")
        req.add_unredirected_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.oci.image.index.v1+json, "
                       "application/vnd.docker.distribution.manifest.list.v2+json, "
                       "application/vnd.oci.image.manifest.v1+json, "
                       "application/vnd.docker.distribution.manifest.v2+json")
        return urllib.request.urlopen(req, timeout=300)
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    with get(f"manifests/{tag}") as r:
        index = json.load(r)
    digest = next(m["digest"] for m in index["manifests"]
                  if m["platform"]["architecture"] == arch and m["platform"]["os"] == "linux")
    with get(f"manifests/{digest}") as r:
        layer = json.load(r)["layers"][0]["digest"]
    os.makedirs(IMG, exist_ok=True)
    with get(f"blobs/{layer}") as r, open(path + ".part", "wb") as f:
        shutil.copyfileobj(r, f)
    with open(path + ".part", "rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != layer.split(":")[1]:
            raise RuntimeError("Image checksum mismatch")
    os.replace(path + ".part", path)
    return path

def build_proot(i, image):
    home, uid = f"{DATA}/{i}", db[i]["uid"]
    root = f"{home}/root"
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(root)
    subprocess.run(["tar", "-xf", image, "-C", root], check=True)
    for src, dst in [("/etc/resolv.conf", "etc/resolv.conf"), (CERT, CERT[1:]),
                     (shutil.which("sshx"), "usr/local/bin/sshx")]:
        path = f"{root}/{dst}"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.lexists(path): os.remove(path)
        shutil.copy(src, path)
    with open(f"{root}/etc/apt/apt.conf.d/99vps", "w") as f:
        f.write('APT::Sandbox::User "root";\n')
    with open(f"{root}/root/.bashrc", "a") as f:
        f.write(f"\nPS1='root@{db[i]['host']}:\\w# '\n")
    os.makedirs(f"{home}/tmp")
    subprocess.run(["chown", "-hR", f"{uid}:{uid}", home], check=True)
    os.chmod(home, 0o700)

async def wait_ready(host):
    for _ in range(90):
        if (await sh("lxc", "exec", host, "--", "true", timeout=10))[0] == 0:
            return
        await asyncio.sleep(2)
    raise RuntimeError("VPS did not boot in time")

async def build(i):
    v = db[i]
    t, key, (ram, cpu, disk) = kind(v), v.get("os", "ubuntu:24.04"), spec(v)
    if t == "proot":
        image = await asyncio.to_thread(fetch_image, key)
        return await asyncio.to_thread(build_proot, i, image)
    host, sshx = v["host"], shutil.which("sshx")
    if t == "docker":
        await must("docker", "run", "-d", "--name", host, "--hostname", host, "--memory", f"{ram}m",
                   "--cpus", str(cpu), key, "sleep", "infinity")
        await must("docker", "exec", host, "mkdir", "-p", "/etc/ssl/certs", "/usr/local/bin")
        await must("docker", "cp", sshx, f"{host}:/usr/local/bin/sshx")
        await must("docker", "cp", "-L", CERT, f"{host}:{CERT}")
    else:
        image = key if key.startswith("ubuntu") else "images:" + key.replace(":", "/")
        extra = ["--vm"] if t == "kvm" else ["-c", "security.nesting=true"]
        await must("lxc", "launch", image, host, "-c", f"limits.cpu={cpu}",
                   "-c", f"limits.memory={ram}MiB", "-d", f"root,size={disk}GiB", *extra)
        await wait_ready(host)
        await must("lxc", "file", "push", "-p", "--mode=0755", sshx, f"{host}/usr/local/bin/sshx")
        await must("lxc", "file", "push", "-p", CERT, f"{host}{CERT}")

def procs(uid):
    return [p for p in psutil.process_iter(["uids"])
            if p.info["uids"] and p.info["uids"].real == uid]

async def stop(i):
    v = db[i]
    if kind(v) == "proot":
        for _ in range(3):
            for p in procs(v["uid"]):
                try: p.send_signal(signal.SIGKILL)
                except psutil.NoSuchProcess: pass
            await asyncio.sleep(0.2)
    elif kind(v) == "docker":
        await sh("docker", "stop", "-t", "3", v["host"])
    else:
        await sh("lxc", "stop", "-f", v["host"])
    running.pop(i, None)

async def destroy(i):
    await stop(i)
    v = db[i]
    if kind(v) == "proot":
        await asyncio.to_thread(shutil.rmtree, f"{DATA}/{i}", True)
    elif kind(v) == "docker":
        await sh("docker", "rm", "-f", v["host"])
    else:
        await sh("lxc", "delete", "-f", v["host"])

async def start(i):
    if online(i):
        return running[i][1]
    v = db[i]
    if time.time() > v["expires"]:
        raise RuntimeError("This VPS has expired.")
    await stop(i)
    t, host, opts = kind(v), v.get("host"), {}
    run = ["/usr/local/bin/sshx", "--quiet", "--shell", "/bin/bash"]
    if t == "proot":
        home = f"{DATA}/{i}"
        cpus = ",".join(str(CORES[(int(i) + k) % len(CORES)]) for k in range(min(spec(v)[1], len(CORES))))
        cmd = ["taskset", "-c", cpus, "prlimit", "--nproc=300", "--", "proot", "-0",
               "-r", f"{home}/root", "-b", "/dev", "-b", "/proc", "-b", "/sys",
               "-b", f"{home}/tmp:/tmp", "-w", "/root", *run]
        env = {"HOME": "/root", "USER": "root", "TERM": "xterm-256color", "LANG": "C.UTF-8",
               "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
               "PROOT_TMP_DIR": f"{home}/tmp"}
        opts = dict(env=env, user=v["uid"], group=v["uid"], extra_groups=[], cwd=home,
                    start_new_session=True)
    elif t == "docker":
        await must("docker", "start", host)
        cmd = ["docker", "exec", "-e", "HOME=/root", "-e", "TERM=xterm-256color", host, *run]
    else:
        await must("lxc", "start", host)
        await wait_ready(host)
        cmd = ["lxc", "exec", host, "--env", "HOME=/root", "--env", "TERM=xterm-256color", "--", *run]
    p = await asyncio.create_subprocess_exec(*cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, **opts)
    seen = []
    async def read_link():
        while line := (await p.stdout.readline()).decode(errors="replace"):
            seen.append(line)
            if "https://sshx.io/" in line:
                return line[line.index("https://"):].split()[0]
    try:
        link = await asyncio.wait_for(read_link(), 60)
    except asyncio.TimeoutError:
        link = None
    if not link:
        await stop(i)
        print(f"VPS {i} start failed: {''.join(seen)[-1000:]}", flush=True)
        raise RuntimeError("Your VPS could not start. Ask the admin to check the logs.")
    running[i] = (p, link, time.time())
    return link

def mb(text):
    m = re.match(r"\s*([\d.]+)\s*([kKMGT]?)(i?)B", text)
    if not m: return 0
    base = 1024 if m[3] else 1000
    return float(m[1]) * base ** {"": 0, "K": 1, "M": 2, "G": 3, "T": 4}[m[2].upper()] / 1048576

async def usage(i):
    """Returns CPU %, RAM in MB, disk in GB."""
    v = db[i]
    t, host, cores = kind(v), v.get("host"), spec(v)[1]
    cpu = ram = disk = 0
    try:
        if t == "proot":
            def sample():
                times, mem = {}, 0
                for p in procs(v["uid"]):
                    try:
                        c = p.cpu_times()
                        times[p.pid] = c.user + c.system
                        mem += p.memory_info().rss
                    except psutil.NoSuchProcess: pass
                return times, mem / 1048576
            a, _ = sample()
            await asyncio.sleep(1)
            b, ram = sample()
            cpu = 100 * sum(x - a[k] for k, x in b.items() if k in a) / cores
            out = (await sh("du", "-sk", f"{DATA}/{i}"))[1].split()
            disk = int(out[-2]) / 1048576
        elif t == "docker":
            out = await must("docker", "ps", "-as", "--filter", f"name=^{host}$", "--format", "{{.Size}}")
            disk = mb(out) / 1024
            if online(i):
                out = await must("docker", "stats", "--no-stream", "--format",
                                 "{{.CPUPerc}}|{{.MemUsage}}", host)
                c, m = out.strip().split("|")
                cpu, ram = float(c.strip("%")) / cores, mb(m)
        elif online(i):
            out = (await must("lxc", "exec", host, "--", "sh", "-c",
                   "head -1 /proc/stat; sleep 1; head -1 /proc/stat; "
                   "grep -E 'MemTotal|MemAvailable' /proc/meminfo; df -kP / | tail -1")).splitlines()
            a, b = ([int(x) for x in line.split()[1:9]] for line in out[:2])
            total = sum(b) - sum(a)
            cpu = 100 * (1 - (b[3] + b[4] - a[3] - a[4]) / total) if total else 0
            ram = (int(out[2].split()[1]) - int(out[3].split()[1])) / 1024
            disk = int(out[4].split()[2]) / 1048576
    except (RuntimeError, ValueError, IndexError):
        pass
    return max(0, min(100, cpu)), ram, disk

def card(title, text="", color=0x00C8FF):
    e = discord.Embed(title=f"🌟 {NAME} - {title}", description=text, color=color,
                      timestamp=discord.utils.utcnow())
    e.set_footer(text=f"{NAME} VPS Manager")
    if bot.user:
        e.set_thumbnail(url=bot.user.display_avatar.url)
    return e

def bar(percent):
    n = max(1 if percent > 0 else 0, min(12, round(12 * percent / 100)))
    return "■" * n + "□" * (12 - n)

async def panel(i):
    v = dict(db[i])
    ram_max, cores, disk_max = spec(v)
    on = online(i)
    since = running[i][2] if on else None
    cpu, ram, disk = await usage(i)
    rp, dp = 100 * ram / ram_max, 100 * disk / disk_max
    e = card("VPS Panel", color=0x8BE000 if on else 0xE04040)
    e.description = (f"### VPS #{i}\n{'🟢 **ONLINE**' if on else '🔴 **OFFLINE**'}\n"
                     f"```CPU  {bar(cpu)}  {cpu:.1f}%\nRAM  {bar(rp)}  {rp:.1f}%\n"
                     f"DISK {bar(dp)}  {dp:.1f}%```")
    for name, value in [("🐧 System", OSES.get(v.get("os", "ubuntu:24.04"))),
                        ("🏷️ Hostname", f"`{v.get('host', i)}`"), ("🖥️ Node", "Local"),
                        ("🧠 Memory", f"`{ram:.0f} / {ram_max} MB`"),
                        ("💿 Disk", f"`{disk:.1f} / {disk_max} GB`"), ("⚙️ CPU", f"`{cores} cores`"),
                        ("⏱️ Online since", f"<t:{int(since)}:R>" if since else "-"),
                        ("📅 Expires", f"<t:{int(v['expires'])}:R>"), ("👤 Owner", f"<@{v['owner']}>")]:
        e.add_field(name=name, value=value)
    e.add_field(name="📶 Latency", value=f"Bot `{bot.latency * 1000:.0f} ms`", inline=False)
    view = discord.ui.View(timeout=None)
    for a in ACTIONS:
        view.add_item(Button(a, i))
    return e, view

def go_live(i, message):
    if i in live:
        live[i].cancel()
    async def loop():
        for _ in range(30):
            await asyncio.sleep(10)
            if i not in db or not online(i): return
            try:
                e, view = await panel(i)
                await message.edit(embed=e, view=view)
            except (discord.HTTPException, KeyError):
                return
    live[i] = asyncio.create_task(loop())

async def send_panel(where, i):
    e, view = await panel(i)
    go_live(i, await where.send(embed=e, view=view))

async def dm_link(i, link):
    try:
        user = await bot.fetch_user(db[i]["owner"])
        await user.send(f"🔐 SSHX link for VPS #{i} (don't share it):\n<{link}>")
        return True
    except discord.HTTPException:
        return False

ACTIONS = {"start": ("▶️", discord.ButtonStyle.success), "stop": ("⏹️", discord.ButtonStyle.danger),
           "restart": ("🔄", discord.ButtonStyle.primary), "refresh": ("🔃", discord.ButtonStyle.secondary),
           "sshx": ("💻", discord.ButtonStyle.secondary), "reinstall": ("💿", discord.ButtonStyle.secondary),
           "delete": ("🗑️", discord.ButtonStyle.danger)}

async def wipe(i, action):
    async with lock(i):
        if i not in db: return
        await destroy(i)
        if action == "delete":
            del db[i]
            save(DB, db)
        else:
            await build(i)

class Button(discord.ui.DynamicItem[discord.ui.Button], template=r"vps:(?P<a>\w+):(?P<i>\d+)"):
    def __init__(self, a, i):
        emoji, style = ACTIONS[a]
        super().__init__(discord.ui.Button(label=a.upper() if a == "sshx" else a.title(), emoji=emoji,
                         style=style, custom_id=f"vps:{a}:{i}",
                         row=0 if a in list(ACTIONS)[:4] else 1))
        self.a, self.i = a, i

    @classmethod
    async def from_custom_id(cls, itx, item, m):
        return cls(m["a"], m["i"])

    async def callback(self, itx):
        a, i, v, user = self.a, self.i, db.get(self.i), itx.user.id
        if not v or (user != v["owner"] and not is_admin(user)):
            return await itx.response.send_message("That VPS is not yours.", ephemeral=True)
        if a == "delete" and not is_admin(user):
            return await itx.response.send_message("Only admins can delete.", ephemeral=True)
        if a in ("delete", "reinstall"):
            view = discord.ui.View(timeout=60)
            yes = discord.ui.Button(label=f"Yes, {a} (erases files)", style=discord.ButtonStyle.danger)
            async def confirm(c):
                await c.response.defer(ephemeral=True, thinking=True)
                try:
                    await wipe(i, a)
                    await c.followup.send(f"VPS #{i}: {a} done.", ephemeral=True)
                except Exception as ex:
                    print(f"{a} failed: {ex!r}", flush=True)
                    await c.followup.send(f"{a} failed. Check the logs.", ephemeral=True)
            yes.callback = confirm
            view.add_item(yes)
            return await itx.response.send_message("Are you sure?", view=view, ephemeral=True)
        await itx.response.defer()
        if i in live:
            live[i].cancel()
        try:
            link = None
            async with lock(i):
                if i not in db: return
                if a in ("stop", "restart"):
                    await stop(i)
                if a in ("start", "restart", "sshx"):
                    link = await start(i)
            if link:
                ok = await dm_link(i, link)
                await itx.followup.send("📩 SSHX link sent to the owner's DM." if ok
                                        else "I couldn't DM the owner. Turn on DMs.", ephemeral=True)
            e, view = await panel(i)
            await itx.edit_original_response(embed=e, view=view)
            go_live(i, itx.message)
        except Exception as ex:
            print(f"{a} failed: {ex!r}", flush=True)
            await itx.followup.send(f"{a.title()} failed. Ask the admin to check the logs.", ephemeral=True)

class Wizard(discord.ui.View):
    """Node -> VPS type -> OS, then deploy."""
    def __init__(self, author, user, ram, cpu, disk, days, types):
        super().__init__(timeout=180)
        self.author, self.user, self.days, self.types = author, user, days, types
        self.ram, self.cpu, self.disk, self.type = ram, cpu, disk, None
        self.ask("Select a Node for the VPS",
                 {"local": f"Local - Available: {SLOTS - len(db)}"}, self.pick_node)

    def ask(self, placeholder, options, handler):
        self.clear_items()
        menu = discord.ui.Select(placeholder=placeholder, options=[
            discord.SelectOption(label=text, value=key) for key, text in options.items()])
        async def chosen(itx):
            await handler(itx, menu.values[0])
        menu.callback = chosen
        self.add_item(menu)

    async def interaction_check(self, itx):
        if itx.user.id == self.author and is_admin(itx.user.id):
            return True
        await itx.response.send_message("Only the admin who ran the command can choose.", ephemeral=True)
        return False

    async def pick_node(self, itx, _):
        self.ask("Select the VPS type", {t: TYPES[t] for t in self.types}, self.pick_type)
        await itx.response.edit_message(embed=card("Select Type", "Choose the VPS type."), view=self)

    async def pick_type(self, itx, value):
        self.type = value
        self.ask("Select an OS for the VPS", OSES, self.pick_os)
        await itx.response.edit_message(embed=card("Select OS", "Choose the OS."), view=self)

    async def pick_os(self, itx, key):
        self.stop()
        if len(db) >= SLOTS:
            return await itx.response.edit_message(embed=card("No free slots"), view=None)
        i = str(max([int(x) for x in db] + [0]) + 1)
        slug = re.sub(r"[^a-z0-9]", "", self.user.name.lower())[:12] or "user"
        db[i] = {"uid": 20000 + int(i), "owner": self.user.id, "type": self.type, "os": key,
                 "expires": time.time() + self.days * 86400, "ram": self.ram * 1024,
                 "cpu": self.cpu, "disk": self.disk, "host": f"vps-{slug}-{secrets.token_hex(4)}"}
        save(DB, db)
        await itx.response.edit_message(embed=card(
            "Creating VPS", f"Creating VPS for {self.user.mention}: deploying {OSES[key]}..."), view=None)
        async with lock(i):
            try:
                await build(i)
                link = await start(i)
            except Exception as ex:
                print(f"Create failed: {ex!r}", flush=True)
                await destroy(i)
                del db[i]
                save(DB, db)
                return await itx.channel.send(embed=card("Creation Failed", "Check the logs.", 0xE04040))
        done = card("VPS Created Successfully", color=0x00FF88)
        for name, value in [("Owner", self.user.mention), ("VPS ID", f"#{i}"),
                            ("Container", f"`{db[i]['host']}`"), ("Node", "Local"),
                            ("Resources", f"RAM: {self.ram}GB\nCPU: {self.cpu}\nDisk: {self.disk}GB"),
                            ("OS", OSES[key]),
                            ("Type", "Standard" if self.type == "proot" else TYPES[self.type])]:
            done.add_field(name=f"▸ {name}", value=value)
        await itx.channel.send(embed=done)
        try:
            await self.user.send(embed=done)
            await send_panel(self.user, i)
            await dm_link(i, link)
        except discord.HTTPException:
            await itx.channel.send("I couldn't DM the owner. Turn on DMs, then use `$manage` and SSHX.")

class Bot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="$", intents=intents, help_command=None,
                         allowed_mentions=discord.AllowedMentions.none())

    async def setup_hook(self):
        for i in list(db):
            await stop(i)
        self.add_dynamic_items(Button)
        await self.tree.sync()
        print("This server supports:", await detect(), flush=True)
        monitor.start()

    async def on_command_error(self, ctx, error):
        if isinstance(error, commands.CommandNotFound): return
        if isinstance(error, (commands.UserInputError, commands.CheckFailure)):
            return await ctx.send("Wrong usage or not allowed. Type `$help`.")
        print(f"Command error: {error!r}", flush=True)
        await ctx.send("Something went wrong. Check the logs.")

bot = Bot()

@tasks.loop(seconds=60)
async def monitor():
    for i in list(db):
        try:
            async with lock(i):
                if i not in db or not online(i): continue
                v = db[i]
                _, ram, disk = await usage(i)
                over = disk > spec(v)[2] or (kind(v) == "proot" and ram > spec(v)[0])
                if over or time.time() > v["expires"]:
                    await stop(i)
        except Exception as ex:
            print(f"Monitor error: {ex!r}", flush=True)

admin_only = commands.check(lambda ctx: is_admin(ctx.author.id))
main_only = commands.check(lambda ctx: is_main(ctx.author.id))
owner_only = commands.check(lambda ctx: ctx.author.id == OWNER)

@bot.command(name="help")
async def help_(ctx):
    e = card("Command Help")
    e.add_field(name="👤 User", inline=False, value="`$manage [number]` control your VPS\n"
                "`$myvps` list your VPS\n`$ping` bot latency\n`$uptime` host uptime")
    if is_admin(ctx.author.id):
        e.add_field(name="🛡️ Admin", inline=False, value="`$create <ramGB> <cpu> <diskGB> @user [days]`\n"
                    "`$manage @user`\n`$list`\n`$node`\n`$extend <number> <days>`\n"
                    "`$delete <number>`\n`$admins`")
    if is_main(ctx.author.id):
        e.add_field(name="👑 Main admin", inline=False,
                    value="`$admin-add @user` add an admin\n`$admin-remove @user`")
    if ctx.author.id == OWNER:
        e.add_field(name="⭐ Owner", inline=False, value="`$add-admin @user` add a main admin")
    await ctx.send(embed=e)

@bot.command()
@admin_only
async def create(ctx, ram: int, cpu: int, disk: int, user: discord.User, days: int = 30):
    if not (1 <= ram <= 1024 and 1 <= cpu <= len(CORES) and 1 <= disk <= 10000 and 1 <= days <= 365):
        return await ctx.send(f"Use RAM 1-1024, CPU 1-{len(CORES)}, disk 1-10000, days 1-365.")
    if len(db) >= SLOTS:
        return await ctx.send("No free slots.")
    types = [t for t in await detect() if t != "kvm" or disk >= 10]
    if not types:
        return await ctx.send("This server can't run any VPS type.")
    text = (f"Creating VPS for {user.mention} with {ram}GB RAM, {cpu} CPU cores, "
            f"{disk}GB disk.\nSelect node below.")
    await ctx.send(embed=card("VPS Creation", text),
                   view=Wizard(ctx.author.id, user, ram, cpu, disk, days, types))

@bot.command()
async def manage(ctx, target: Union[int, discord.User] = None):
    who, me = ctx.author.id, ctx.author.id
    if isinstance(target, int):
        ids = [str(target)] if str(target) in db and (db[str(target)]["owner"] == me or is_admin(me)) else []
    else:
        if target:
            if target.id != me and not is_admin(me):
                return await ctx.send("Only admins can manage other users.")
            who = target.id
        ids = [i for i, v in db.items() if v["owner"] == who]
    if not ids:
        return await ctx.send("No VPS found.")
    await send_panel(ctx, ids[0])
    if len(ids) > 1:
        await ctx.send("More VPS: " + ", ".join(f"`$manage {i}`" for i in ids[1:]))

def rows(items):
    text = "\n".join(f"{'🟢' if online(i) else '🔴'} **#{i}** <@{v['owner']}> "
                     f"{OSES.get(v.get('os', 'ubuntu:24.04'))}" for i, v in items)
    return text[:3900] or "No VPS yet."

@bot.command()
async def myvps(ctx):
    await ctx.send(embed=card("Your VPS", rows((i, v) for i, v in db.items() if v["owner"] == ctx.author.id)))

@bot.command(name="list")
@admin_only
async def list_(ctx):
    await ctx.send(embed=card("All VPS", rows(db.items())))

@bot.command()
async def ping(ctx):
    await ctx.send(f"🏓 {bot.latency * 1000:.0f} ms")

@bot.command()
async def uptime(ctx):
    seconds = int(time.time() - psutil.boot_time())
    await ctx.send(f"⏱️ Host uptime: {seconds // 86400}d {seconds % 86400 // 3600}h {seconds % 3600 // 60}m")

@bot.command()
@admin_only
async def node(ctx):
    types = ", ".join(TYPES[t] for t in await detect()) or "none"
    await ctx.send(embed=card("Node", f"Free slots: {SLOTS - len(db)}/{SLOTS}\nTypes: {types}\n"
                              f"CPU cores: {len(CORES)}\nRAM: {psutil.virtual_memory().total / 1e9:.1f} GB"))

@bot.command()
@admin_only
async def extend(ctx, number: int, days: int):
    i = str(number)
    if i not in db or not 1 <= days <= 365:
        return await ctx.send("Use `$extend <number> <days 1-365>`.")
    db[i]["expires"] = max(time.time(), db[i]["expires"]) + days * 86400
    save(DB, db)
    await ctx.send(f"VPS #{i} extended by {days} days.")

@bot.command()
@admin_only
async def delete(ctx, number: int):
    if str(number) not in db:
        return await ctx.send("No VPS with that number.")
    await wipe(str(number), "delete")
    await ctx.send(f"🗑️ VPS #{number} deleted.")

async def set_role(ctx, user, role):
    if user.id == OWNER:
        return await ctx.send("That is the owner.")
    if admins.get(str(user.id)) == "main" and ctx.author.id != OWNER:
        return await ctx.send("Only the owner can change a main admin.")
    if role:
        admins[str(user.id)] = role
    else:
        admins.pop(str(user.id), None)
    save(ADB, admins)
    await ctx.send(f"✅ {user.mention}: {role + ' admin' if role else 'admin removed'}.")

@bot.command(name="admin-add")
@main_only
async def admin_add(ctx, user: discord.User):
    await set_role(ctx, user, "normal")

@bot.command(name="add-admin")
@owner_only
async def add_main_admin(ctx, user: discord.User):
    await set_role(ctx, user, "main")

@bot.command(name="admin-remove")
@main_only
async def admin_remove(ctx, user: discord.User):
    await set_role(ctx, user, None)

@bot.command(name="admins")
@admin_only
async def admins_(ctx):
    text = f"⭐ <@{OWNER}> owner\n" + "\n".join(f"<@{k}> {r} admin" for k, r in admins.items())
    await ctx.send(embed=card("Admins", text))

bot.run(TOKEN)
