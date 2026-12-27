import os, json, time, shutil, signal, asyncio, subprocess, secrets, re, hashlib, platform, urllib.request, threading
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
HOST_RAM = psutil.virtual_memory().total // 1048576
def spec(v): return min(v.get("ram", 1024), HOST_RAM), min(v.get("cpu", len(CORES)), len(CORES)), v.get("disk", 8)
NEVER = 10**11                    # VPSs do not expire
FREE_RAM, FREE_CPU, FREE_DISK = 4, 2, 20      # $deploy plan (GB, cores, GB)
for _v in db.values():
    _v["expires"] = NEVER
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

def proc_dir(i):
    return f"{DATA}/proc-{db[i]['host']}"

def write_proc(i, used=0):
    """RAM and CPU files that Docker/PRoot VPSs see as /proc/meminfo and /proc/cpuinfo."""
    ram, cpu, _ = spec(db[i])
    folder = proc_dir(i)
    os.makedirs(folder, exist_ok=True)
    os.chmod(folder, 0o755)
    total = ram * 1024
    free = max(0, total - int(used * 1024))
    mem = {"MemTotal": total, "MemFree": free, "MemAvailable": free, "Buffers": 0, "Cached": 0,
           "SwapCached": 0, "SwapTotal": 0, "SwapFree": 0, "Shmem": 0, "SReclaimable": 0}
    with open("/proc/cpuinfo") as src:
        blocks = [x for x in src.read().split("\n\n") if x.startswith("processor")]
    files = {"meminfo": "".join(f"{k}: {v} kB\n" for k, v in mem.items())}
    if blocks:
        files["cpuinfo"] = "\n\n".join(blocks[:cpu]) + "\n\n"
    for name, text in files.items():
        with open(f"{folder}/{name}", "w") as out:      # rewritten in place so mounts stay valid
            out.write(text)
        os.chmod(f"{folder}/{name}", 0o644)
    return [(f"{folder}/{name}", f"/proc/{name}") for name in files]

async def add_neofetch(i):
    """Copy the real neofetch in, using only the VPS's own rights."""
    source = shutil.which("neofetch", path="/usr/bin")
    if not source:
        return
    v = db[i]
    script = 'mkdir -p "$1" && rm -f "$1/neofetch" && cat > "$1/neofetch" && chmod 755 "$1/neofetch"'
    folder, opts = "/usr/local/bin", {}
    if kind(v) == "proot":
        cmd, folder = [], f"{DATA}/{i}/root/usr/local/bin"
        opts = dict(user=v["uid"], group=v["uid"], extra_groups=[])
    elif kind(v) == "docker":
        cmd = ["docker", "exec", "-i", v["host"]]
    else:
        cmd = ["lxc", "exec", v["host"], "--"]
    try:
        with open(source, "rb") as src:
            data = src.read()
        r = await asyncio.to_thread(subprocess.run, [*cmd, "sh", "-c", script, "x", folder],
                                    input=data, capture_output=True, timeout=30, **opts)
        if r.returncode:
            print(f"neofetch setup failed for VPS {i}: {r.stderr[-300:]}", flush=True)
    except (OSError, subprocess.TimeoutExpired) as ex:
        print(f"neofetch setup failed for VPS {i}: {ex!r}", flush=True)

FETCH_LOCK = threading.Lock()

def fetch_image(key):
    with FETCH_LOCK:
        return _fetch_image(key)

def _fetch_image(key):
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
        mounts = [x for src, dst in write_proc(i) for x in ("-v", f"{src}:{dst}:ro")]
        pin = ["--cpuset-cpus", ",".join(str(c) for c in CORES[:cpu])]
        base = ["docker", "run", "-d", "--name", host, "--hostname", host,
                "--memory", f"{ram}m", "--cpus", str(cpu)]
        for extra in (pin + mounts, mounts, []):    # fewer options if the server refuses one
            rc, out = await sh(*base, *extra, key, "sleep", "infinity")
            if not rc:
                break
            print(f"docker run retry for {host}: {out[-300:]}", flush=True)
            await sh("docker", "rm", "-f", host)
        if rc:
            raise RuntimeError(out[-500:])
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
    shutil.rmtree(proc_dir(i), ignore_errors=True)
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
               "-b", f"{home}/tmp:/tmp",
               *[x for src, dst in write_proc(i) for x in ("-b", f"{src}:{dst}")],
               "-w", "/root", *run]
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
        for _ in range(45):      # a new VPS needs a moment before DNS works
            if (await sh("lxc", "exec", host, "--", "getent", "ahosts", "sshx.io", timeout=10))[0] == 0:
                break
            await asyncio.sleep(2)
        else:
            print(f"VPS {i}: no network/DNS inside {host}. Check lxdbr0 and the firewall.", flush=True)
            raise RuntimeError("Your VPS has no network. Ask the admin to check the server.")
        cmd = ["lxc", "exec", host, "--env", "HOME=/root", "--env", "TERM=xterm-256color", "--", *run]
    await add_neofetch(i)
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
                        ("📅 Expires", "Never"), ("👤 Owner", f"<@{v['owner']}>")]:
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
            if a == "sshx" and link:
                ok = await dm_link(i, link, itx.user)
                await itx.followup.send("📩 SSHX link sent to your DM." if ok
                                        else "I couldn't DM you. Turn on DMs.", ephemeral=True)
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
        await itx.response.edit_message(embed=card(
            "Creating VPS", f"Creating VPS for {self.user.mention}: deploying {OSES[key]}..."), view=None)
        await create_vps(itx.channel, self.user, self.type, key, self.ram, self.cpu, self.disk)

async def create_vps(channel, user, vtype, key, ram, cpu, disk, free=False):
    if len(db) >= SLOTS:
        return await channel.send(embed=card("No free slots", color=0xE04040))
    i = str(max([int(x) for x in db] + [settings.get("last_id", 0)]) + 1)
    settings["last_id"] = int(i)
    save(SDB, settings)
    slug = re.sub(r"[^a-z0-9]", "", user.name.lower())[:12] or "user"
    cpu = min(cpu, len(CORES))
    most = HOST_RAM - (1024 if vtype == "kvm" else 0)     # a KVM VM must leave the host some RAM
    if vtype == "kvm":
        disk = max(disk, 10)                              # smallest disk a KVM VM can use
    db[i] = {"uid": 20000 + int(i), "owner": user.id, "type": vtype, "os": key, "expires": NEVER,
             "ram": min(ram * 1024, most), "cpu": cpu, "disk": disk, "free": free,
             "host": f"vps-{slug}-{secrets.token_hex(4)}"}   # saved before any await
    save(DB, db)
    async with lock(i):
        try:
            await build(i)
            await start(i)
        except Exception as ex:
            print(f"Create failed: {ex!r}", flush=True)
            try:
                await destroy(i)
            finally:
                del db[i]
                save(DB, db)
            return await channel.send(embed=card("Creation Failed", "Check the logs.", 0xE04040))
    done = card("VPS Created Successfully", color=0x00FF88)
    for name, value in [("Owner", user.mention), ("VPS ID", f"#{i}"), ("Container", f"`{db[i]['host']}`"),
                        ("Node", "Local"), ("Resources", f"RAM: {db[i]['ram'] / 1024:.0f}GB\nCPU: {cpu}\nDisk: {disk}GB"),
                        ("OS", OSES[key]), ("Type", "Standard" if vtype == "proot" else TYPES[vtype])]:
        done.add_field(name=f"▸ {name}", value=value)
    await channel.send(embed=done)
    try:
        await user.send(embed=done)
        await send_panel(user, i)
    except discord.HTTPException:
        await channel.send(f"I couldn't DM the owner. Turn on DMs, then use `{P()}manage` and SSHX.")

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

bot = Bot()

@tasks.loop(seconds=60)
async def monitor():
    for i in list(db):
        try:
            async with lock(i):
                if i not in db or not online(i): continue
                v = db[i]
                _, ram, disk = await usage(i)
                over = (kind(v) in ("proot", "docker") and disk > spec(v)[2]) or (kind(v) == "proot" and ram > spec(v)[0])
                if over or time.time() > v["expires"]:
                    await stop(i)
        except Exception as ex:
            print(f"Monitor error: {ex!r}", flush=True)

admin_only = commands.check(lambda ctx: is_admin(ctx.author.id))
main_only = commands.check(lambda ctx: is_main(ctx.author.id))
owner_only = commands.check(lambda ctx: ctx.author.id == OWNER)

@bot.command()
@admin_only
async def create(ctx, ram: int, cpu: int, disk: int, user: discord.User):
    if min(ram, cpu, disk) < 1 or max(ram, cpu, disk) > 1_000_000:
        return await ctx.send("Use whole numbers of 1 or more.")
    if len(db) >= SLOTS:
        return await ctx.send("No free slots.")
    types = await detect()
    if not types:
        return await ctx.send("This server can't run any VPS type.")
    used = min(cpu, len(CORES))
    text = f"Creating VPS for {user.mention} with {ram}GB RAM, {used} CPU cores, {disk}GB disk."
    if cpu > used:
        text += f"\nThis server has {len(CORES)} CPU cores, so the VPS gets {used}."
    if ram * 1024 > HOST_RAM:
        text += f"\nThis server has {HOST_RAM / 1024:.0f}GB RAM, so the VPS gets {HOST_RAM / 1024:.0f}GB."
    if disk < 10 and "kvm" in types:
        text += "\nKVM needs at least 10GB disk, so a KVM VPS gets 10GB."
    await ctx.send(embed=card("VPS Creation", text + "\nSelect node below."),
                   view=Wizard(ctx.author.id, user, ram, used, disk, 0, types))

def rows(items):
    text = "\n".join(f"{'🟢' if online(i) else '🔴'} **#{i}** <@{v['owner']}> "
                     f"{OSES.get(v.get('os', 'ubuntu:24.04'))}" for i, v in items)
    return text[:3900] or "No VPS yet."

@bot.command()
@admin_only
async def node(ctx):
    types = ", ".join(TYPES[t] for t in await detect()) or "none"
    await ctx.send(embed=card("Node", f"Free slots: {SLOTS - len(db)}/{SLOTS}\nTypes: {types}\n"
                              f"CPU cores: {len(CORES)}\nRAM: {psutil.virtual_memory().total / 1e9:.1f} GB"))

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

# ===== Messages, help, delete, prefix and status =====
SDB = f"{APP}/settings.json"
settings = load(SDB)
bot.command_prefix = settings.get("prefix", "$")
for key, v in db.items():            # fixes VPSs made by older versions
    v.setdefault("host", f"vps-{key}")

def P():
    return bot.command_prefix

def card(title, text="", color=0x3498DB):
    e = discord.Embed(title=f"🌟 {title}", description=text, color=color, timestamp=discord.utils.utcnow())
    icon = bot.user.display_avatar.url if bot.user else None
    if icon:
        e.set_thumbnail(url=icon)
    e.set_footer(text=f"✨ {NAME} VPS Bot", icon_url=icon)
    return e

async def dm_link(i, link, user):
    e = discord.Embed(title=f"{NAME} • VPS", color=0x8BE000, timestamp=discord.utils.utcnow(),
                      description=f"### ◈ SSHX Session • VPS {db[i]['host'].rsplit('-', 1)[-1]}\n{link}\n\n"
                                  "For a brand-new session, press **Restart**, then **SSHX**. Don't share this link.")
    e.set_footer(text=f"{NAME} • Cloud VPS")
    try:
        await user.send(embed=e)      # whoever pressed SSHX
        return True
    except discord.HTTPException:
        return False

async def set_role(ctx, user, role):
    if user.id == OWNER:
        return await ctx.send(embed=card("Not Allowed", "That is the owner.", 0xE74C3C))
    if admins.get(str(user.id)) == "main" and ctx.author.id != OWNER:
        return await ctx.send(embed=card("Not Allowed", "Only the owner can change a main admin.", 0xE74C3C))
    if role:
        admins[str(user.id)] = role
        title, text = "Admin Added", f"{user.mention} is now {'a main' if role == 'main' else 'an'} admin!"
    else:
        admins.pop(str(user.id), None)
        title, text = "Admin Removed", f"{user.mention} is no longer an admin!"
    save(ADB, admins)
    await ctx.send(embed=card(title, text, 0x2ECC71))

for old in ("help", "ping", "uptime", "manage", "myvps", "delete"):
    bot.remove_command(old)

@bot.command()
async def ping(ctx):
    await ctx.send(embed=card("Pong!", f"{NAME} Bot latency: {bot.latency * 1000:.0f}ms", 0x2ECC71))

@bot.command()
async def uptime(ctx):
    await ctx.send(embed=card("Host Uptime", (await sh("uptime"))[1].strip()))

def no_vps(other):
    e = card("❌ No VPS Found", f"No **{NAME} VPS** here yet.", 0xE74C3C)
    e.add_field(name="➤ Quick Actions", value=f"• `{P()}{other}`\n• Contact an admin to request a VPS")
    return e

class VPSPicker(discord.ui.View):
    """Dropdown shown when there are two or more VPSs (25 per menu)."""
    def __init__(self, author, ids):
        super().__init__(timeout=300)
        self.author = author
        for start_at in range(0, min(len(ids), 100), 25):
            menu = discord.ui.Select(placeholder="Select a VPS to manage", options=[
                discord.SelectOption(label=f"VPS {n} (#{i})", description=db[i]["host"][:100], value=i)
                for n, i in enumerate(ids[start_at:start_at + 25], start_at + 1)])
            menu.callback = self.chosen
            self.add_item(menu)

    async def interaction_check(self, itx):
        if itx.user.id == self.author:
            return True
        await itx.response.send_message(f"Run `{P()}manage` yourself to use this.", ephemeral=True)
        return False

    async def chosen(self, itx):
        i = itx.data["values"][0]
        v = db.get(i)
        if not v or (v["owner"] != itx.user.id and not is_admin(itx.user.id)):
            return await itx.response.send_message("That VPS is no longer available.", ephemeral=True)
        self.stop()
        await itx.response.defer()
        try:
            e, view = await panel(i)
            await itx.edit_original_response(embed=e, view=view)
            go_live(i, itx.message)
        except (KeyError, discord.HTTPException) as ex:
            print(f"Panel failed: {ex!r}", flush=True)
            await itx.followup.send(f"Could not open it. Run `{P()}manage` again.", ephemeral=True)

@bot.command()
async def manage(ctx, target: Union[int, discord.User] = None):
    me = ctx.author.id
    if isinstance(target, int):
        v = db.get(str(target))
        ids = [str(target)] if v and (v["owner"] == me or is_admin(me)) else []
    else:
        if target and target.id != me and not is_admin(me):
            return await ctx.send(embed=card("Not Allowed", "Only admins can manage other users.", 0xE74C3C))
        who = target.id if target else me
        ids = [i for i, v in db.items() if v["owner"] == who]
    if not ids:
        return await ctx.send(embed=no_vps("myvps"))
    if len(ids) == 1:
        return await send_panel(ctx, ids[0])
    lines = [f"**VPS {n}:** `{db[i]['host']}` - Status: `{'RUNNING' if online(i) else 'STOPPED'}`"
             for n, i in enumerate(ids, 1)]
    text = "Select a VPS from the dropdown menu below.\n\n**➤ Available VPS**\n" + "\n".join(lines[:40])
    if len(ids) > 40:
        text += f"\n...and {len(ids) - 40} more in the dropdowns."
    await ctx.send(embed=card("VPS Management", text), view=VPSPicker(me, ids))

@bot.command()
async def myvps(ctx):
    mine = [(i, v) for i, v in db.items() if v["owner"] == ctx.author.id]
    await ctx.send(embed=card("Your VPS", rows(mine)) if mine else no_vps("manage"))

class ConfirmDelete(discord.ui.View):
    def __init__(self, author, i, reason):
        super().__init__(timeout=60)
        self.author, self.i, self.reason, self.host = author, i, reason, db[i]["host"]

    async def interaction_check(self, itx):
        if itx.user.id == self.author and is_admin(itx.user.id):
            return True
        await itx.response.send_message("Only the admin who ran this can use it.", ephemeral=True)
        return False

    @discord.ui.button(label="Confirm Delete", emoji="✅", style=discord.ButtonStyle.danger)
    async def yes(self, itx, button):
        self.stop()
        await itx.response.edit_message(view=None)
        i = self.i
        if i not in db or db[i]["host"] != self.host:
            return await itx.channel.send(embed=card("Already Deleted", color=0xE74C3C))
        owner = f"<@{db[i]['owner']}>"
        await itx.channel.send(embed=card("🗑️ Deleting VPS", f"Removing VPS #{i} for {owner}..."))
        try:
            await wipe(i, "delete")
        except Exception as ex:
            print(f"Delete failed: {ex!r}", flush=True)
            return await itx.channel.send(embed=card("Delete Failed", "Check the logs.", 0xE74C3C))
        e = card("✅ VPS Deleted Successfully", color=0x2ECC71)
        for name, value in [("VPS ID", f"#{i}"), ("Owner", owner), ("Container", self.host),
                            ("Reason", self.reason)]:
            e.add_field(name=f"➤ {name}", value=value, inline=name in ("VPS ID", "Owner"))
        await itx.channel.send(embed=e)

    @discord.ui.button(label="Cancel", emoji="❌", style=discord.ButtonStyle.secondary)
    async def no(self, itx, button):
        self.stop()
        await itx.response.edit_message(embed=card("Cancelled", "Nothing was deleted."), view=None)

@bot.command(name="delete-vps")
@admin_only
async def delete_vps(ctx, user: discord.User, number: str, *, reason: str = "No reason"):
    mine = [k for k, v in db.items() if v["owner"] == user.id]
    i = None
    if number.startswith("#"):
        i = number[1:] if number[1:] in mine else None
    elif number.isdecimal() and 1 <= int(number) <= len(mine):
        i = mine[int(number) - 1]
    if i is None:
        have = "\n".join(f"**{n}.** `{db[k]['host']}` (ID #{k})" for n, k in enumerate(mine, 1))
        text = f"{user.mention} has no VPS `{number[:20]}`.\n" + (have[:3500] or "They have no VPS at all.")
        return await ctx.send(embed=card("❌ No VPS Found", text, 0xE74C3C))
    ram, cpu, disk = spec(db[i])
    text = ("Are you sure you want to delete this VPS?\n\n**➤ VPS Details**\n"
            f"**VPS ID:** #{i}\n**Container:** `{db[i]['host']}`\n**Owner:** {user.mention}\n"
            f"**Config:** {ram / 1024:g}GB RAM / {cpu} CPU / {disk}GB Disk\n"
            f"**Status:** {'RUNNING' if online(i) else 'STOPPED'}\n\n**➤ Reason**\n{reason[:500]}")
    await ctx.send(embed=card("⚠️ Confirm VPS Deletion", text, 0xFF2D55),
                   view=ConfirmDelete(ctx.author.id, i, reason[:500]))

@bot.command()
async def prefix(ctx):
    await ctx.send(embed=card("⌨️ Command Prefix", f"Current prefix: `{P()}`\nExample: `{P()}help`"))

@bot.command(name="set-prefix")
@admin_only
async def set_prefix(ctx, new: str):
    if len(new) > 3 or new.startswith("/"):
        return await ctx.send(embed=card("Invalid Prefix", "Use 1-3 characters, not starting with /.", 0xE74C3C))
    bot.command_prefix = settings["prefix"] = new
    save(SDB, settings)
    await prefix(ctx)

STATUS = {"playing": discord.ActivityType.playing, "watching": discord.ActivityType.watching,
          "listening": discord.ActivityType.listening, "competing": discord.ActivityType.competing}

async def apply_status():
    if "status" in settings:
        kind_, name = settings["status"]
    else:
        up = sum(online(i) for i in db)
        old = sum(time.time() > v["expires"] for v in db.values())
        kind_, name = "watching", f"🖥️ {len(db)}/{SLOTS} VPS | 🟢 {up} Running | 🔴 {old} Expired"
    await bot.change_presence(activity=discord.Activity(type=STATUS[kind_], name=name))

@tasks.loop(seconds=30)
async def status_loop():
    try:
        await apply_status()
    except Exception as ex:
        print(f"Status error: {ex!r}", flush=True)

@tasks.loop(seconds=10)
async def memory_loop():
    """Keeps used RAM current for Docker and PRoot VPSs."""
    try:
        docker = {}
        if any(kind(v) == "docker" and online(i) for i, v in db.items()):
            out = await must("docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}")
            docker = dict(line.split("|", 1) for line in out.splitlines() if "|" in line)
        for i, v in list(db.items()):
            if i not in db or not online(i):
                continue
            if kind(v) == "docker":
                write_proc(i, mb(docker.get(v["host"], "")))
            elif kind(v) == "proot":
                used = 0
                for p in procs(v["uid"]):
                    try: used += p.memory_info().rss
                    except psutil.NoSuchProcess: pass
                write_proc(i, used / 1048576)
    except Exception as ex:
        print(f"Memory update error: {ex!r}", flush=True)

async def start_loops():
    for loop in (status_loop, memory_loop):
        if not loop.is_running():
            loop.start()

bot.add_listener(start_loops, "on_ready")

@bot.command(name="set-status")
@admin_only
async def set_status(ctx, type_: str, *, name: str = ""):
    if type_.lower() == "auto":
        settings.pop("status", None)
        save(SDB, settings)
        await apply_status()
        return await ctx.send(embed=card("Status Updated", "Showing VPS counts.", 0x2ECC71))
    if type_.lower() not in STATUS or not name:
        return await ctx.send(embed=card("Invalid Type", ", ".join(STATUS), 0xE74C3C))
    settings["status"] = [type_.lower(), name[:100]]
    save(SDB, settings)
    await apply_status()
    await ctx.send(embed=card("Status Updated", f"{type_.lower()} {name[:100]}", 0x2ECC71))

def help_pages(uid):
    pages = {"👤 User Commands": ["manage [number] - Control your VPS", "myvps - List your VPS",
                               f"deploy - Get a free {FREE_RAM} GB VPS"],
             "🤖 Bot Control": ["help - This menu", "ping - Bot latency", "uptime - Host uptime",
                               "prefix - Show prefix"]}
    if is_admin(uid):
        pages["🛡️ Admin Commands"] = [
            "create <ramGB> <cpu> <diskGB> @user - Create VPS", "manage @user - Manage a user's VPS",
            "delete-vps @user <number> [reason] - Delete their 1st, 2nd... VPS (or #ID)", "vps-list - All VPS and their status", "node - Node info",
            "admins - List admins",
            "set-prefix <prefix> - Change prefix", "set-status <type> <name> - Bot status (or: set-status auto)"]
    if is_main(uid):
        pages["👑 Admin Roles"] = ["admin-add @user - Add admin", "admin-remove @user - Remove admin",
                                 "auto-deploy enable/disable - Free VPS"]
    if uid == OWNER:
        pages["👑 Admin Roles"].append("add-admin @user - Add main admin")
    return pages

def help_card(pages, name):
    lines = []
    for item in pages[name]:
        command, about = item.split(" - ", 1)
        lines.append(f"**{P()}{command}** - {about}")
    return card(f"📚 {NAME} Help - {name}", "Use the dropdown below to switch categories.\n\n"
                "**➤ Commands**\n" + "\n".join(lines), 0x9B59B6)

@bot.command(name="help")
async def help_menu(ctx):
    pages = help_pages(ctx.author.id)
    view = discord.ui.View(timeout=180)
    menu = discord.ui.Select(placeholder="Select Category",
                             options=[discord.SelectOption(label=n) for n in pages])
    async def chosen(itx):
        if itx.user.id != ctx.author.id:
            return await itx.response.send_message("Run help yourself to use this.", ephemeral=True)
        await itx.response.edit_message(embed=help_card(pages, menu.values[0]))
    menu.callback = chosen
    view.add_item(menu)
    await ctx.send(embed=help_card(pages, next(iter(pages))), view=view)

async def command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound): return
    if isinstance(error, (commands.UserInputError, commands.CheckFailure)):
        return await ctx.send(embed=card("Wrong Usage", f"Wrong usage or not allowed. Type `{P()}help`.", 0xE74C3C))
    print(f"Command error: {error!r}", flush=True)
    await ctx.send(embed=card("Error", "Something went wrong. Check the logs.", 0xE74C3C))

bot.on_command_error = command_error

@bot.command(name="auto-deploy")
@main_only
async def auto_deploy(ctx, mode: str):
    if mode.lower() not in ("enable", "disable"):
        return await ctx.send(f"Use `{P()}auto-deploy enable` or `{P()}auto-deploy disable`.")
    settings["auto_deploy"] = mode.lower() == "enable"
    save(SDB, settings)
    await ctx.send(embed=card("Auto Deploy", f"Free VPS deployment {mode.lower()}d.", 0x2ECC71))

def free_problem(uid):
    if not settings.get("auto_deploy"):
        return "Free deployment is off. A main admin has to enable it."
    if any(v.get("free") and v["owner"] == uid for v in db.values()):
        return f"You already have a free VPS. Use `{P()}manage`."
    if len(db) >= SLOTS:
        return "No free slots."

class DeployView(discord.ui.View):
    def __init__(self, author):
        super().__init__(timeout=120)
        self.author, self.used = author, False

    async def interaction_check(self, itx):
        if itx.user.id == self.author:
            return True
        await itx.response.send_message(f"Type `{P()}deploy` to get your own.", ephemeral=True)
        return False

    @discord.ui.button(label="Deploy", emoji="🚀", style=discord.ButtonStyle.success)
    async def go(self, itx, button):
        if self.used:
            return await itx.response.defer()
        self.used = True          # set before any await, so a double click does nothing
        self.stop()
        await itx.response.edit_message(embed=card("Creating VPS", f"Deploying your free {FREE_RAM} GB VPS..."),
                                        view=None)
        types = await detect()
        best = next((t for t in ("lxc", "docker", "proot") if t in types), None)
        problem = free_problem(itx.user.id) or (None if best else "This server can't deploy right now.")
        if problem:
            return await itx.channel.send(embed=card("Cannot Deploy", problem, 0xE74C3C))
        await create_vps(itx.channel, itx.user, best, "ubuntu:24.04", FREE_RAM, FREE_CPU, FREE_DISK, free=True)

@bot.command()
async def deploy(ctx):
    problem = free_problem(ctx.author.id)
    if problem:
        return await ctx.send(embed=card("Cannot Deploy", problem, 0xE74C3C))
    text = (f"**RAM:** {FREE_RAM} GB\n**CPU:** up to {min(FREE_CPU, len(CORES))} cores\n"
            f"**Disk:** {FREE_DISK} GB\n**OS:** Ubuntu 24.04\n\nPress **Deploy** to create it.")
    await ctx.send(embed=card("🚀 Free VPS", text), view=DeployView(ctx.author.id))

PER_PAGE = 6

async def user_name(uid):
    try:
        return (bot.get_user(uid) or await bot.fetch_user(uid)).name
    except discord.HTTPException:
        return str(uid)

async def list_page(page):
    items = list(db.items())
    pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    page = max(0, min(page, pages - 1))
    lines = []
    for i, v in items[page * PER_PAGE:(page + 1) * PER_PAGE]:
        ram, cpu, disk = spec(v)
        up = online(i)
        name = discord.utils.escape_markdown(await user_name(v["owner"]))
        lines.append(f"{'🟢' if up else '🔴'} **#{i}** {name} • `{v['host']}`\n"
                     f"{'RUNNING' if up else 'STOPPED'} | {ram / 1024:g}GB RAM / {cpu} CPU / {disk}GB Disk")
    running_now = sum(online(i) for i in db)
    text = (f"**Total:** {len(items)} | **Running:** {running_now} | **Stopped:** {len(items) - running_now}"
            "\n\n**➤ VPS List**\n" + ("\n".join(lines) or "No VPS yet."))
    return card(f"🖥️ VPS Dashboard - Local Node (Page {page + 1}/{pages})", text, 0x2ECC71), page, pages

class ListView(discord.ui.View):
    def __init__(self, author, pages):
        super().__init__(timeout=300)
        self.author, self.page = author, 0
        self.update(pages)

    def update(self, pages):
        self.prev.disabled = self.page <= 0
        self.next.disabled = self.page >= pages - 1

    async def interaction_check(self, itx):
        if itx.user.id == self.author and is_admin(itx.user.id):
            return True
        await itx.response.send_message("Only the admin who ran this can use it.", ephemeral=True)
        return False

    async def show(self, itx, page):
        await itx.response.defer()
        e, self.page, pages = await list_page(page)
        self.update(pages)
        await itx.edit_original_response(embed=e, view=self)

    @discord.ui.button(label="Previous", emoji="◀️")
    async def prev(self, itx, button):
        await self.show(itx, self.page - 1)

    @discord.ui.button(label="Refresh", emoji="🔃")
    async def refresh(self, itx, button):
        await self.show(itx, self.page)

    @discord.ui.button(label="Next", emoji="▶️")
    async def next(self, itx, button):
        await self.show(itx, self.page + 1)

@bot.command(name="vps-list", aliases=["list"])
@admin_only
async def vps_list(ctx):
    e, _, pages = await list_page(0)
    await ctx.send(embed=e, view=ListView(ctx.author.id, pages))

bot.run(TOKEN)
