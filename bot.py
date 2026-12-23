import os, json, time, shutil, signal, asyncio, subprocess
import discord, psutil
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

APP = os.path.dirname(os.path.abspath(__file__))
load_dotenv(f"{APP}/.env")
TOKEN = os.environ["DISCORD_TOKEN"]
ADMIN = int(os.environ["MAIN_ADMIN_ID"])
NAME = os.getenv("BOT_NAME", "Wexor")
RAM_MB = int(os.getenv("VPS_RAM_MB", "1024"))
DISK_GB = int(os.getenv("VPS_DISK_GB", "8"))
MAX_VPS = int(os.getenv("MAX_VPS", "10"))
BASE, DATA, DB = f"{APP}/base.tar.gz", "/srv/vps", f"{APP}/vps.json"

db = json.load(open(DB)) if os.path.exists(DB) else {}
running = {}   # vps id -> (process, sshx link, start time)
history = {}   # vps id -> recent CPU values
locks = {}

def save():
    with open(DB + ".tmp", "w") as f:
        json.dump(db, f, indent=2)
    os.replace(DB + ".tmp", DB)

def lock(i):
    return locks.setdefault(i, asyncio.Lock())

def procs(uid):
    out = []
    for p in psutil.process_iter(["uids"]):
        if p.info["uids"] and p.info["uids"].real == uid:
            out.append(p)
    return out

def stop(i):
    for _ in range(3):
        for p in procs(db[i]["uid"]):
            try: p.send_signal(signal.SIGKILL)
            except psutil.NoSuchProcess: pass
        time.sleep(0.2)
    running.pop(i, None)

def build(i):
    """Fresh Ubuntu filesystem. Root only writes here BEFORE the user can touch it."""
    home, root, uid = f"{DATA}/{i}", f"{DATA}/{i}/root", db[i]["uid"]
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(root)
    subprocess.run(["tar", "-xzf", BASE, "-C", root], check=True)
    for src, dst in [("/etc/resolv.conf", "etc/resolv.conf"),
                     ("/etc/ssl/certs/ca-certificates.crt", "etc/ssl/certs/ca-certificates.crt"),
                     (shutil.which("sshx"), "usr/local/bin/sshx")]:
        path = f"{root}/{dst}"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.lexists(path): os.remove(path)
        shutil.copy(src, path)
    with open(f"{root}/etc/apt/apt.conf.d/99proot", "w") as f:
        f.write('APT::Sandbox::User "root";\n')
    os.makedirs(f"{home}/tmp")
    subprocess.run(["chown", "-hR", f"{uid}:{uid}", home], check=True)
    os.chmod(home, 0o700)

async def start(i):
    if i in running and running[i][0].returncode is None:
        return running[i][1]
    stop(i)
    v, home = db[i], f"{DATA}/{i}"
    if time.time() > v["expires"]:
        raise RuntimeError("This VPS has expired.")
    cmd = ["prlimit", "--nproc=300", "--", "proot", "-0", "-r", f"{home}/root",
           "-b", "/dev", "-b", "/proc", "-b", "/sys",
           "-b", f"{home}/tmp:/tmp", "-w", "/root",
           "/usr/local/bin/sshx", "--quiet", "--shell", "/bin/bash"]
    env = {"HOME": "/root", "USER": "root", "TERM": "xterm-256color", "LANG": "C.UTF-8",
           "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
           "PROOT_TMP_DIR": f"{home}/tmp"}   # clean env: the bot token is never passed on
    p = await asyncio.create_subprocess_exec(
        *cmd, env=env, user=v["uid"], group=v["uid"], extra_groups=[], cwd=home,
        start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    seen = ""
    try:
        async with asyncio.timeout(40):
            while line := (await p.stdout.readline()).decode(errors="replace"):
                seen += line
                if "https://sshx.io/" in line:
                    link = line[line.index("https://"):].split()[0]
                    running[i] = (p, link, time.time())
                    return link
    except TimeoutError:
        pass
    stop(i)
    print(f"VPS {i} start failed: {seen[-1000:]}", flush=True)
    raise RuntimeError("Your VPS could not start. Ask the admin to check the logs.")

def disk_gb(i):
    r = subprocess.run(["du", "-sk", f"{DATA}/{i}"], capture_output=True, text=True)
    return int(r.stdout.split()[0]) / 1048576 if r.stdout else 0

def ram_mb(uid):
    total = 0
    for p in procs(uid):
        try: total += p.memory_info().rss
        except psutil.NoSuchProcess: pass
    return total / 1048576

async def cpu_percent(uid):
    def total():
        out = {}
        for p in procs(uid):
            try:
                t = p.cpu_times()
                out[p.pid] = t.user + t.system
            except psutil.NoSuchProcess: pass
        return out
    a = total()
    await asyncio.sleep(1)
    used = sum(t - a[pid] for pid, t in total().items() if pid in a)
    return min(100.0, 100 * used / (os.cpu_count() or 1))

async def ping():
    t = time.perf_counter()
    try:
        async with asyncio.timeout(2):
            _, w = await asyncio.open_connection("1.1.1.1", 443)
        w.close()
        return f"{(time.perf_counter() - t) * 1000:.0f} ms"
    except (OSError, TimeoutError):
        return "n/a"

def bar(used, limit):
    n = min(12, round(12 * used / limit))
    return "■" * n + "□" * (12 - n)

async def panel(i):
    v = db[i]
    on = i in running and running[i][0].returncode is None
    ram, disk = ram_mb(v["uid"]), await asyncio.to_thread(disk_gb, i)
    cpu, net = await asyncio.gather(cpu_percent(v["uid"]), ping())
    h = history[i] = (history.get(i, []) + [cpu])[-20:]
    graph = "".join("▁▂▃▄▅▆▇█"[min(7, int(x / 12.5))] for x in h)
    e = discord.Embed(title=f"{NAME} • VPS PANEL", color=0x8BE000 if on else 0xE04040,
                      description=f"### VPS #{i}\n{'🟢 **ONLINE**' if on else '🔴 **OFFLINE**'}\n"
                      f"```CPU  {bar(cpu, 100)}  {cpu:.1f}%\n"
                      f"RAM  {bar(ram, RAM_MB)}  {100 * ram / RAM_MB:.1f}%\n"
                      f"DISK {bar(disk, DISK_GB)}  {100 * disk / DISK_GB:.1f}%\n\n"
                      f"CPU▸ {graph}```")
    e.add_field(name="🐧 System", value="`Ubuntu 24.04`")
    e.add_field(name="👤 Owner", value=f"<@{v['owner']}>")
    e.add_field(name="🖥️ Node", value="`Local`")
    e.add_field(name="🧠 Memory", value=f"`{ram:.0f} / {RAM_MB} MB`")
    e.add_field(name="💿 Disk (soft)", value=f"`{disk:.1f} / {DISK_GB} GB`")
    e.add_field(name="⚙️ CPU", value=f"`{os.cpu_count()} cores (shared)`")
    e.add_field(name="⏱️ Uptime", value=f"<t:{int(running[i][2])}:R>" if on else "`-`")
    e.add_field(name="📅 Expires", value=f"<t:{int(v['expires'])}:R>")
    e.add_field(name="📶 Latency", value=f"Bot `{bot.latency * 1000:.0f} ms` • Net `{net}`")
    view = discord.ui.View(timeout=None)
    for a in ACTIONS:
        view.add_item(Button(a, i))
    return e, view

ACTIONS = {"start": "🟢", "stop": "🔴", "restart": "🔁", "refresh": "🔄",
           "sshx": "💻", "reinstall": "💿", "delete": "🗑"}

class Button(discord.ui.DynamicItem[discord.ui.Button], template=r"vps:(?P<a>\w+):(?P<i>\d+)"):
    def __init__(self, a, i):
        style = discord.ButtonStyle.danger if a in ("stop", "delete") else discord.ButtonStyle.secondary
        super().__init__(discord.ui.Button(label=a.upper() if a == "sshx" else a.title(),
                         emoji=ACTIONS[a], style=style, custom_id=f"vps:{a}:{i}",
                         row=0 if a in list(ACTIONS)[:4] else 1))
        self.a, self.i = a, i

    @classmethod
    async def from_custom_id(cls, itx, item, m):
        return cls(m["a"], m["i"])

    async def callback(self, itx):
        a, i, v = self.a, self.i, db.get(self.i)
        if not v or itx.user.id not in (v["owner"], ADMIN):
            return await itx.response.send_message("That VPS is not yours.", ephemeral=True)
        if a == "delete" and itx.user.id != ADMIN:
            return await itx.response.send_message("Only the admin can delete.", ephemeral=True)
        if a in ("delete", "reinstall"):
            view = discord.ui.View(timeout=60)
            yes = discord.ui.Button(label=f"Yes, {a} (erases all files)", style=discord.ButtonStyle.danger)
            async def confirm(c):
                await c.response.defer(ephemeral=True, thinking=True)
                async with lock(i):
                    if i not in db: return await c.followup.send("Already deleted.", ephemeral=True)
                    await asyncio.to_thread(stop, i)
                    if a == "delete":
                        await asyncio.to_thread(shutil.rmtree, f"{DATA}/{i}", True)
                        del db[i]; save()
                    else:
                        await asyncio.to_thread(build, i)
                await c.followup.send(f"VPS #{i}: {a} done.", ephemeral=True)
            yes.callback = confirm
            view.add_item(yes)
            return await itx.response.send_message("Are you sure?", view=view, ephemeral=True)
        await itx.response.defer()
        try:
            async with lock(i):
                if i not in db: return
                if a in ("stop", "restart"):
                    await asyncio.to_thread(stop, i)
                if a in ("start", "restart", "sshx"):
                    link = await start(i)
                    await itx.followup.send(f"Your private terminal link (don't share it):\n{link}", ephemeral=True)
                e, view = await panel(i)
            await itx.edit_original_response(embed=e, view=view)
        except Exception as ex:
            await itx.followup.send(f"Error: {ex}"[:1900], ephemeral=True)

class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        for i in db: stop(i)        # clear leftovers from a previous run
        self.add_dynamic_items(Button)
        await self.tree.sync()
        monitor.start()

bot = Bot()

@tasks.loop(seconds=30)
async def monitor():
    for i in list(db):
        async with lock(i):
            if i in db and i in running:
                v = db[i]
                if (time.time() > v["expires"] or ram_mb(v["uid"]) > RAM_MB
                        or await asyncio.to_thread(disk_gb, i) > DISK_GB):
                    await asyncio.to_thread(stop, i)

@bot.tree.command(description="Admin: give a user a VPS")
async def create(itx: discord.Interaction, user: discord.User, days: app_commands.Range[int, 1, 365] = 30):
    if itx.user.id != ADMIN:
        return await itx.response.send_message("Admin only.", ephemeral=True)
    await itx.response.defer(ephemeral=True, thinking=True)
    if len(db) >= MAX_VPS:
        return await itx.followup.send("VPS limit reached.")
    n = max([v["uid"] for v in db.values()] + [20000]) + 1
    i = str(n - 20000)
    async with lock(i):
        db[i] = {"uid": n, "owner": user.id, "expires": time.time() + days * 86400}
        save()
        try:
            await asyncio.to_thread(build, i)
        except Exception as ex:
            del db[i]; save()
            return await itx.followup.send(f"Failed: {ex}")
    await itx.followup.send(f"Created VPS #{i} for {user.mention}. They can use /manage.")

@bot.tree.command(description="Manage your VPS")
async def manage(itx: discord.Interaction, number: int = 0):
    mine = [i for i, v in db.items() if itx.user.id in (v["owner"], ADMIN)]
    i = str(number) if number else next((x for x in mine if db[x]["owner"] == itx.user.id), None)
    if i not in mine:
        ids = ", ".join(mine) or "none"
        return await itx.response.send_message(f"Pick a number. Available to you: {ids}", ephemeral=True)
    await itx.response.defer(ephemeral=True, thinking=True)
    e, view = await panel(i)
    await itx.followup.send(embed=e, view=view, ephemeral=True)

bot.run(TOKEN)
