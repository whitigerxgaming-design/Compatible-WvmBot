import os, json, time, shutil, signal, asyncio, subprocess, secrets, re
import discord, psutil
from discord.ext import commands, tasks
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
live = {}      # vps id -> task that auto-updates the panel
locks = {}
CORES = sorted(os.sched_getaffinity(0))

def spec(v):
    return v.get("ram", RAM_MB), v.get("cpu", len(CORES)), v.get("disk", DISK_GB)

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
    host = db[i].get("host", f"vps-{i}")
    with open(f"{root}/root/.bashrc", "a") as f:
        f.write(f"\nPS1='root@{host}:\\w# '\n")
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
    n = min(spec(v)[1], len(CORES))
    cpus = ",".join(str(CORES[(int(i) + k) % len(CORES)]) for k in range(n))
    cmd = ["taskset", "-c", cpus, "prlimit", "--nproc=300", "--",
           "proot", "-0", "-r", f"{home}/root",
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
    return used

async def ping():
    t = time.perf_counter()
    try:
        async with asyncio.timeout(2):
            _, w = await asyncio.open_connection("1.1.1.1", 443)
        w.close()
        return f"{(time.perf_counter() - t) * 1000:.0f} ms"
    except (OSError, TimeoutError):
        return "n/a"

def bar(percent):
    n = max(0, min(12, round(12 * percent / 100)))
    if percent > 0: n = max(1, n)
    return "■" * n + "□" * (12 - n)

def online(i):
    return i in running and running[i][0].returncode is None

def age(seconds):
    d, r = divmod(int(seconds), 86400)
    h, r = divmod(r, 3600)
    m, sec = divmod(r, 60)
    return (f"{d}d " if d else "") + (f"{h}h " if h else "") + f"{m}m {sec}s"

async def panel(i):
    v = dict(db[i])
    ram_max, cores, disk_max = spec(v)
    on = online(i)
    ram, disk = ram_mb(v["uid"]), await asyncio.to_thread(disk_gb, i)
    used, net = await asyncio.gather(cpu_percent(v["uid"]), ping())
    cpu = min(100.0, 100 * used / cores)
    h = history[i] = (history.get(i, []) + [cpu])[-24:]
    graph = "".join("▁▂▃▄▅▆▇█"[min(7, int(x / 12.5))] for x in h)
    rp, dp = 100 * ram / ram_max, 100 * disk / disk_max
    host = v.get("host", f"vps-{i}")
    state = "🟢 **ONLINE**  🔵 **LIVE** `5s`" if on else "🔴 **OFFLINE**"
    e = discord.Embed(
        title=f"{NAME} • VPS PANEL", color=0x8BE000 if on else 0xE04040,
        timestamp=discord.utils.utcnow(),
        description=f"### VPS #{i} • {host.rsplit('-', 1)[-1]}\n{state}\n"
                    f"```CPU  {bar(cpu)}  {cpu:.1f}%\nRAM  {bar(rp)}  {rp:.1f}%\n"
                    f"DISK {bar(dp)}  {dp:.1f}%\n{'─' * 26}\nCPU▸ {graph}```")
    fields = [("🐧 System", "`Ubuntu 24.04`"), ("🏷️ Hostname", f"`{host}`"), ("🖥️ Node", "`Local`"),
              ("🧠 Memory", f"`{ram:.0f} / {ram_max} MB`"),
              ("💿 Disk (soft)", f"`{disk:.1f} / {disk_max} GB`"),
              ("⚙️ CPU", f"`{cores} cores`"),
              ("⏱️ Uptime", f"`{age(time.time() - running[i][2])}`" if on and i in running else "`-`"),
              ("📅 Expires", f"<t:{int(v['expires'])}:R>"), ("👤 Owner", f"<@{v['owner']}>")]
    for name, value in fields:
        e.add_field(name=name, value=value)
    e.add_field(name="📶 Latency", inline=False,
                value=f"Bot `{bot.latency * 1000:.0f} ms` • VPS→Internet `{net}`")
    e.set_footer(text=f"{NAME} • Cloud VPS")
    if bot.user:
        e.set_thumbnail(url=bot.user.display_avatar.url)
    view = discord.ui.View(timeout=None)
    for a in ACTIONS:
        view.add_item(Button(a, i))
    return e, view

def go_live(i, message):
    """Update the newest panel of a VPS every 5 seconds for 5 minutes."""
    if i in live:
        live[i].cancel()
    async def loop():
        for _ in range(60):
            await asyncio.sleep(5)
            if i not in db: return
            was_on = online(i)
            try:
                e, view = await panel(i)
                await message.edit(embed=e, view=view)
            except (discord.HTTPException, KeyError):
                return
            if not was_on: return
    live[i] = asyncio.create_task(loop())

async def send_panel(where, i):
    e, view = await panel(i)
    go_live(i, await where.send(embed=e, view=view))

async def dm_link(i, link):
    """The terminal link only ever goes to the owner's DM."""
    try:
        owner = await bot.fetch_user(db[i]["owner"])
        await owner.send(f"🔐 SSHX link for VPS #{i} (don't share it):\n<{link}>")
        return True
    except discord.HTTPException:
        return False

ACTIONS = {"start": ("▶️", discord.ButtonStyle.success), "stop": ("⏹️", discord.ButtonStyle.danger),
           "restart": ("🔄", discord.ButtonStyle.primary), "refresh": ("🔃", discord.ButtonStyle.secondary),
           "sshx": ("💻", discord.ButtonStyle.secondary), "reinstall": ("💿", discord.ButtonStyle.secondary),
           "delete": ("🗑️", discord.ButtonStyle.danger)}

class Button(discord.ui.DynamicItem[discord.ui.Button], template=r"vps:(?P<a>\w+):(?P<i>\d+)"):
    def __init__(self, a, i):
        emoji, style = ACTIONS[a]
        super().__init__(discord.ui.Button(label=a.upper() if a == "sshx" else a.title(),
                         emoji=emoji, style=style, custom_id=f"vps:{a}:{i}",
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
        if i in live:
            live[i].cancel()
        try:
            link = None
            async with lock(i):
                if i not in db: return
                if a in ("stop", "restart"):
                    await asyncio.to_thread(stop, i)
                if a in ("start", "restart", "sshx"):
                    link = await start(i)
            if link:
                ok = await dm_link(i, link)
                await itx.followup.send("📩 SSHX link sent to the owner's DM." if ok else
                                        "I couldn't DM the owner. Turn on DMs, then press SSHX.",
                                        ephemeral=True)
            e, view = await panel(i)
            await itx.edit_original_response(embed=e, view=view)
            go_live(i, itx.message)
        except Exception as ex:
            await itx.followup.send(f"Error: {ex}"[:1900], ephemeral=True)

class Bot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="$", intents=intents, help_command=None,
                         allowed_mentions=discord.AllowedMentions.none())

    async def setup_hook(self):
        for i in db: stop(i)        # clear leftovers from a previous run
        self.add_dynamic_items(Button)
        await self.tree.sync()      # removes the old slash commands
        monitor.start()

    async def on_command_error(self, ctx, error):
        if isinstance(error, commands.CommandNotFound): return
        if isinstance(error, (commands.UserInputError, commands.CheckFailure)):
            return await ctx.send("Wrong usage or not allowed. Type `$help`.")
        print(f"Command error: {error!r}", flush=True)
        await ctx.send("Something went wrong. Ask the admin to check the logs.")

bot = Bot()

@tasks.loop(seconds=30)
async def monitor():
    for i in list(db):
        async with lock(i):
            if i in db and i in running:
                v = db[i]
                ram_max, _, disk_max = spec(v)
                if (time.time() > v["expires"] or ram_mb(v["uid"]) > ram_max
                        or await asyncio.to_thread(disk_gb, i) > disk_max):
                    await asyncio.to_thread(stop, i)

def is_admin(ctx):
    return ctx.author.id == ADMIN

@bot.command(name="help")
async def help_(ctx):
    text = ("`$help` - show commands\n`$manage` - open your VPS panel\n"
            "`$manage <number>` - open a certain VPS\n`$list` - list your VPSs")
    if is_admin(ctx):
        text += ("\n\n**Admin**\n`$create <ramGB> <cpu> <diskGB> @user [days]`\n"
                 "Example: `$create 2 2 20 @user 30`\nDelete with the button in `$manage <number>`.")
    await ctx.send(embed=discord.Embed(title=f"{NAME} commands", description=text, color=0x8BE000))

@bot.command()
@commands.check(is_admin)
async def create(ctx, ram: int, cpu: int, disk: int, user: discord.User, days: int = 30):
    if not (1 <= ram <= 1024 and 1 <= cpu <= len(CORES) and 1 <= disk <= 10000 and 1 <= days <= 365):
        return await ctx.send(f"Use RAM 1-1024 GB, CPU 1-{len(CORES)}, disk 1-10000 GB, days 1-365.")
    if len(db) >= MAX_VPS:
        return await ctx.send("VPS limit reached.")
    n = max([v["uid"] for v in db.values()] + [20000]) + 1
    i = str(n - 20000)
    slug = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())[:12]
    host = f"{slug(NAME) or 'vps'}-{slug(user.name) or 'user'}-{secrets.token_hex(4)}"
    await ctx.send(f"⏳ Creating VPS #{i}...")
    async with lock(i):
        db[i] = {"uid": n, "owner": user.id, "expires": time.time() + days * 86400,
                 "ram": ram * 1024, "cpu": cpu, "disk": disk, "host": host}
        save()
        try:
            await asyncio.to_thread(build, i)
        except Exception as ex:
            del db[i]; save()
            print(f"Create failed: {ex!r}", flush=True)
            return await ctx.send("Create failed. Check the logs.")
        try:
            link = await start(i)
        except Exception as ex:
            return await ctx.send(f"VPS #{i} was created but did not start: {ex}")
    try:
        await user.send(f"🎉 Your VPS #{i} is ready and running. Type `$help` here to manage it.")
        await send_panel(user, i)
    except discord.HTTPException:
        return await ctx.send(f"VPS #{i} is running, but I couldn't DM {user.mention}. "
                              "They should turn on DMs, then use `$manage` and press SSHX.")
    await dm_link(i, link)
    await ctx.send(f"✅ VPS #{i} created for {user.mention}. Details sent by DM.")

@bot.command()
async def manage(ctx, number: int = 0):
    mine = [i for i, v in db.items() if ctx.author.id in (v["owner"], ADMIN)]
    i = str(number) if number else next((x for x in mine if db[x]["owner"] == ctx.author.id), None)
    if i not in mine:
        return await ctx.send(f"Use `$manage <number>`. Available to you: {', '.join(mine) or 'none'}")
    await send_panel(ctx, i)

@bot.command(name="list")
async def list_(ctx):
    rows = [f"**#{i}** <@{v['owner']}> {'🟢' if online(i) else '🔴'}"
            for i, v in db.items() if ctx.author.id in (v["owner"], ADMIN)]
    await ctx.send("\n".join(rows)[:1900] or "No VPS yet.")

bot.run(TOKEN)
