"""PY Host 24/7 — user panel + bot hosting in ONE server (Railway-ready).
  /  (or /app)  user panel          /api/*  backend
"""
import os, io, sys, stat, time, json, base64, shutil, zipfile, secrets, signal, threading, subprocess
from functools import wraps
from pathlib import Path
from flask import Flask, request, jsonify, send_file, abort
try: import psutil
except ImportError: psutil = None

BASE = Path(__file__).parent; WEB = BASE / "web"
_envf = next((f for f in (BASE / ".env", BASE / "server.env") if f.exists()), None)      # optional local settings file
if _envf:
    for _l in _envf.read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _v = _l.split("=", 1); os.environ.setdefault(_k.strip(), _v.split(" #")[0].strip().strip("\"'"))
E = os.environ.get
VOLUME = E("DATA_DIR") or E("RAILWAY_VOLUME_MOUNT_PATH") or ""
ON_RAILWAY = bool(E("RAILWAY_ENVIRONMENT") or E("RAILWAY_PROJECT_ID"))
DATA = Path(VOLUME or BASE / "data"); BOTS, BAK = DATA / "bots", DATA / "backups"
for d in (BOTS, BAK): d.mkdir(parents=True, exist_ok=True)
RUN_AS = os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0     # root -> every bot runs as its own unprivileged user
ISO_WARN = ""
def _probe():                                   # can we really run a process as another user here?
    t = BOTS / ".probe"
    try:
        t.mkdir(exist_ok=True); os.chown(t, 2999999, 2999999); os.chmod(t, 0o700)
        r = subprocess.run([sys.executable, "-c", "import os;print(os.getuid())"], cwd=t, env={"PATH": E("PATH", "")}, user=2999999, group=2999999, extra_groups=[], capture_output=True, text=True, timeout=20)
        return r.returncode == 0 and r.stdout.strip() == "2999999"
    except Exception: return False
    finally: shutil.rmtree(t, ignore_errors=True)
if RUN_AS:
    for d, m in ((DATA, 0o755), (BOTS, 0o755), (BAK, 0o700)): os.chmod(d, m)
    if not _probe():
        RUN_AS = False; ISO_WARN = "Bots cannot be isolated from each other on this host (running without per-bot users)."; print("WARNING:", ISO_WARN, flush=True)
PIDS = DATA / "pids"; PIDS.mkdir(parents=True, exist_ok=True)
if os.name == "posix": os.chmod(PIDS, 0o700)
BOT_RAM_MB, MAX_BOTS, BOT_NPROC = int(E("BOT_RAM_MB", "512")), int(E("MAX_BOTS", "5")), int(E("BOT_NPROC", "512"))
FREE_MB, FREE_DAYS, SIGNUP_OPEN = int(E("FREE_MB", "512")), int(E("FREE_DAYS", "0")), E("SIGNUP_OPEN", "1") != "0"   # FREE_DAYS=0 -> accounts never expire

# ------------------------------------------------------------------ firebase (never crash: show a clear message instead)
FB_OK, FB_ISSUE, fa, rdb = False, "", None, None
try:
    import firebase_admin
    from firebase_admin import credentials, auth as fa, db as rdb
    raw = (E("FIREBASE_KEY_JSON") or "").strip()
    if not raw and E("FIREBASE_KEY_B64"): raw = base64.b64decode(E("FIREBASE_KEY_B64")).decode()
    kf = E("FIREBASE_KEY_FILE", str(BASE / "serviceAccountKey.json"))
    if raw: cred = credentials.Certificate(json.loads(raw))
    elif Path(kf).exists(): cred = credentials.Certificate(kf)
    else: raise RuntimeError("Variable FIREBASE_KEY_JSON is missing. In Railway → Variables, add it and paste the whole text of your Firebase serviceAccountKey.json.")
    firebase_admin.initialize_app(cred, {"databaseURL": E("FIREBASE_DB_URL", "https://py-host-default-rtdb.firebaseio.com")})
    FB_OK = True
except Exception as e:
    FB_ISSUE = (str(e) or e.__class__.__name__)[:300]; print("FIREBASE NOT READY:", FB_ISSUE, flush=True)

app = Flask(__name__); app.config["MAX_CONTENT_LENGTH"] = 60 * 1024 * 1024
ref = lambda p: rdb.reference(p)
now = time.time
bearer = lambda: request.headers.get("Authorization", "")[7:] if request.headers.get("Authorization", "").startswith("Bearer ") else ""
HIDE = ("libs", "out.log")
def cfg(): return {"free_mb": FREE_MB, "free_days": FREE_DAYS, "signup": SIGNUP_OPEN, "maint": False}

@app.errorhandler(404)
def _404(e): return jsonify(error="not found"), 404
@app.errorhandler(413)
def _413(e): return jsonify(error="Upload too large (max 60 MB)"), 413
@app.errorhandler(400)
def _400(e): return jsonify(error="bad request"), 400
@app.errorhandler(405)
def _405(e): return jsonify(error="method not allowed"), 405

@app.before_request
def need_firebase():
    if not FB_OK and request.path.startswith("/api/") and request.path != "/api/ping" and request.method != "OPTIONS":
        return jsonify(error="Server is not set up yet: " + FB_ISSUE), 503

@app.after_request
def headers(r):
    if r.mimetype == "text/html":
        r.headers.update({"X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-cache"})
    return r

# ------------------------------------------------------------------ bot isolation (each bot = its own Linux user when running as root)
bdir = lambda bid: BOTS / bid
buid = lambda bid: 100000 + int(bid)
def _chown(p, u):
    try: os.chown(p, u, u, follow_symlinks=False)
    except OSError: pass
def chown_tree(path, u):
    _chown(path, u)
    if os.path.isdir(path) and not os.path.islink(path):
        for r, ds, fs in os.walk(path):
            for n in ds + fs: _chown(os.path.join(r, n), u)
def prep(bid):
    if RUN_AS: chown_tree(bdir(bid), buid(bid)); os.chmod(bdir(bid), 0o700)
def prep_path(bid, p):
    if not RUN_AS: return
    u, d, q = buid(bid), bdir(bid).resolve(), Path(p)
    chown_tree(q, u); q = q.parent
    while q != d and d in q.parents: _chown(q, u); q = q.parent
def _nproc():
    import resource; resource.setrlimit(resource.RLIMIT_NPROC, (BOT_NPROC, BOT_NPROC))
def run_as(bid): return {"user": buid(bid), "group": buid(bid), "extra_groups": [], "preexec_fn": _nproc} if RUN_AS else {}
def benv(bid):
    d = bdir(bid); env = {"PATH": E("PATH", ""), "PYTHONPATH": str(d / "libs"), "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "HOME": str(d), "TMPDIR": str(d)}
    env.update({k: v for k, v in os.environ.items() if k in ("PIP_RETRIES", "PIP_TIMEOUT")}); return env

# ------------------------------------------------------------------ bot runner
want, procs, last, started, loops = set(), {}, {}, {}, {}
def log(bid, msg):
    with open(bdir(bid) / "out.log", "a") as f: f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
def alive(bid): p = procs.get(bid); return bool(p and p.poll() is None)
def status(bid):
    if alive(bid): return "running"
    if bid in want: return "restarting"
    return "error" if last.get(bid) not in (None, 0) else "stopped"

def loop(bid):
    d = bdir(bid)
    while bid in want:
        lg = d / "out.log"
        if lg.exists() and lg.stat().st_size > 3_000_000: lg.write_text("")
        if not (d / "bot.py").exists():
            log(bid, "bot.py not found — create it in Files."); last[bid] = 1; want.discard(bid); break
        prep(bid); log(bid, "Starting bot.py...")
        try:
            with open(lg, "ab") as f:
                p = subprocess.Popen([sys.executable, "bot.py"], cwd=d, env=benv(bid), stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     start_new_session=(os.name == "posix"), **run_as(bid))
                procs[bid] = p; started[bid] = now(); (PIDS / bid).write_text(str(p.pid)); code = p.wait()
        except Exception as e:
            log(bid, f"Could not start: {e}"); code = 1
        last[bid] = code; started.pop(bid, None); (PIDS / bid).unlink(missing_ok=True)
        if bid not in want: log(bid, "Bot stopped."); break
        log(bid, f"Bot stopped (exit code {code}). Restarting in 10 seconds.")
        for _ in range(10):
            if bid not in want: break
            time.sleep(1)

def start_bot(bid):
    t = loops.get(bid)
    if t and t.is_alive() and bid in want: return
    want.add(bid); last[bid] = None; ref(f"bots/{bid}/run").set(True)
    loops[bid] = threading.Thread(target=loop, args=(bid,), daemon=True); loops[bid].start()

def stop_bot(bid, persist=True):
    want.discard(bid)
    if persist:
        try: ref(f"bots/{bid}/run").set(False)
        except Exception: pass
    p = procs.get(bid)
    if p and p.poll() is None:
        try: os.killpg(p.pid, signal.SIGTERM) if os.name == "posix" else p.terminate()
        except Exception: p.terminate()
        def hard():
            if p.poll() is None:
                try: os.killpg(p.pid, signal.SIGKILL) if os.name == "posix" else p.kill()
                except Exception: p.kill()
        threading.Timer(5, hard).start()

def restart_bot(bid):
    stop_bot(bid)
    for _ in range(80):
        t = loops.get(bid)
        if not t or not t.is_alive(): break
        time.sleep(.1)
    start_bot(bid)

def reap_orphans():                             # after a server restart, make sure no old bot process is still running
    if not psutil: return
    for f in PIDS.glob("*"):
        try:
            pid = int(f.read_text()); p = psutil.Process(pid)
            if "bot.py" in " ".join(p.cmdline()): os.killpg(pid, signal.SIGKILL) if os.name == "posix" else p.kill()
        except Exception: pass
        f.unlink(missing_ok=True)
    if RUN_AS:
        for p in psutil.process_iter(["pid", "uids"]):
            try:
                if 100000 <= p.info["uids"].real < 2000000: p.kill()
            except Exception: pass

def dir_mb(bid):
    t = 0
    for r, ds, fs in os.walk(bdir(bid)):
        for n in fs:
            try: st = os.lstat(os.path.join(r, n)); t += st.st_size if stat.S_ISREG(st.st_mode) else 0
            except OSError: pass
    return t / 1048576
def user_bots(uid): return {k: v for k, v in (ref("bots").get() or {}).items() if v.get("owner") == uid}
def user_used(uid): return sum(dir_mb(b) for b in user_bots(uid))
def listed(bid):
    d, out = bdir(bid), {}
    for r, ds, fs in os.walk(d):
        rel = Path(r).relative_to(d)
        if rel == Path("."): ds[:] = [x for x in ds if x != "libs"]
        for n in fs:
            if rel == Path(".") and n == "out.log": continue
            try: st = os.lstat(os.path.join(r, n))
            except OSError: continue
            if stat.S_ISREG(st.st_mode): out[(rel / n).as_posix()] = st.st_size
    return out
def safe(bid, name):
    d = bdir(bid).resolve(); p = (d / name).resolve()
    if p != d and d not in p.parents: abort(400)
    return p
def planname(mb): return "Free" if mb <= cfg()["free_mb"] else "Premium"
def ago(t):
    s = int(now() - t)
    for n, u in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if s >= n: return f"{s // n} {u}{'s' if s // n > 1 else ''} ago"
    return "Just now"

def watch():                                    # RAM / log size / disk limits for running bots
    tick = 0
    while True:
        time.sleep(15); tick += 1
        for bid in list(procs):
            if not alive(bid): continue
            try:
                lg = bdir(bid) / "out.log"
                if lg.exists() and lg.stat().st_size > 5_000_000:
                    with open(lg, "r+") as f: f.truncate(0)
                if psutil:
                    pr = psutil.Process(procs[bid].pid); mb = sum(x.memory_info().rss for x in [pr] + pr.children(recursive=True)) / 1048576
                    if mb > BOT_RAM_MB * 1.2: log(bid, f"Stopped: used {int(mb)} MB RAM (limit {BOT_RAM_MB} MB)."); last[bid] = 137; stop_bot(bid); continue
                if tick % 4 == 0:
                    b = ref(f"bots/{bid}").get() or {}; u = ref(f"users/{b.get('owner')}").get() or {}
                    if u and user_used(b["owner"]) > u.get("plan_mb", 512) * 1.5: log(bid, "Stopped: storage limit exceeded."); last[bid] = 1; stop_bot(bid)
            except Exception: pass

def sweep():                                    # stop bots of banned / expired users
    while True:
        time.sleep(60)
        try:
            users, bots = ref("users").get() or {}, ref("bots").get() or {}
            for bid, b in bots.items():
                u = users.get(b.get("owner"))
                if bid in want and (not u or u.get("banned") or u.get("expires", 0) < now()):
                    stop_bot(bid); log(bid, "Stopped: plan expired or account disabled.")
        except Exception as e: print("sweep error", e, flush=True)

# ------------------------------------------------------------------ users
def new_profile(uid, email, first, last, prov):
    c = cfg(); p = {"first": first, "last": last, "email": email, "plan_mb": c["free_mb"], "expires": now() + (c["free_days"] or 3650) * 86400,
                    "banned": False, "created": now(), "provider": prov}
    ref(f"users/{uid}").set(p); return p

def user_req(f):
    @wraps(f)
    def w(*a, **k):
        try: uid = fa.verify_id_token(bearer())["uid"]
        except Exception: return jsonify(error="login required"), 401
        p = ref(f"users/{uid}").get()
        if not p or p.get("banned"): return jsonify(error="login required"), 401
        request.uid, request.profile = uid, p
        return f(*a, **k)
    return w

def own(bid):
    b = ref(f"bots/{bid}").get()
    if not b or b.get("owner") != request.uid: abort(404)
    return b

# ------------------------------------------------------------------ pages
def page(name): return send_file(WEB / name, mimetype="text/html")
@app.get("/")
@app.get("/app", strict_slashes=False)
def user_page(): return page("user.html")
@app.get("/api/ping")
def ping():
    w = []
    if ON_RAILWAY and not VOLUME: w.append("No Volume is attached, so bot files are erased on every deploy. Add a Volume in Railway (mount path /data).")
    if ISO_WARN: w.append(ISO_WARN)
    return jsonify(ok=True, configured=FB_OK, issue=FB_ISSUE, warnings=w)

# ------------------------------------------------------------------ user API
@app.post("/api/session")
def make_session():
    j = request.json or {}
    try: t = fa.verify_id_token(j.get("idToken", "") or bearer(), check_revoked=True)
    except Exception: return jsonify(error="Login expired. Try again."), 401
    uid = t["uid"]; p = ref(f"users/{uid}").get()
    if not p:
        if not SIGNUP_OPEN: return jsonify(error="New signups are closed right now."), 403
        prov = t.get("firebase", {}).get("sign_in_provider", "password")
        if prov == "password" and j.get("first"): first, last = j["first"].strip()[:40], j.get("last", "").strip()[:40]
        else:
            n = (t.get("name") or t.get("email", "User").split("@")[0]).split(" ", 1); first, last = n[0][:40], (n[1] if len(n) > 1 else "")[:40]
        p = new_profile(uid, t.get("email", ""), first, last, prov)
    if p.get("banned"): return jsonify(error="This account is banned"), 403
    return jsonify(ok=True)

@app.post("/api/logout")
def logout(): return jsonify(ok=True)

@app.get("/api/state")
@user_req
def state():
    uid, p = request.uid, request.profile
    bots = [{"id": k, "name": v["name"], "tag": v.get("tag", "Python"), "st": status(k)} for k, v in sorted(user_bots(uid).items(), key=lambda x: x[1].get("created", 0))]
    ups = [now() - started[b["id"]] for b in bots if b["id"] in started and alive(b["id"])]
    notes, reads, out = ref("notes").get() or {}, ref(f"reads/{uid}").get() or {}, []
    prem = p["plan_mb"] > cfg()["free_mb"]
    for k, n in sorted(notes.items(), key=lambda x: -x[1].get("time", 0))[:30]:
        if n["aud"] == "all" or (n["aud"] == "prem") == prem:
            out.append({"id": k, "title": n["title"], "body": n["body"], "t": n["type"], "time": ago(n["time"]), "read": bool(reads.get(k))})
    return jsonify(user=dict(p, plan=planname(p["plan_mb"])), bots=bots, up=int(max(ups)) if ups else 0, notes=out,
                   usage={"used_mb": round(user_used(uid), 2), "quota_mb": p["plan_mb"]})

@app.post("/api/notes/read")
@user_req
def notes_read():
    j = request.json or {}; ids = list((ref("notes").get() or {}).keys()) if j.get("all") else [j.get("id")]
    ref(f"reads/{request.uid}").update({i: True for i in ids if i}); return jsonify(ok=True)

@app.post("/api/profile")
@user_req
def profile():
    j = request.json or {}; first, last, email = j.get("first", "").strip()[:40], j.get("last", "").strip()[:40], j.get("email", "").strip().lower()
    if not first or "@" not in email: return jsonify(error="Enter your name and a valid email"), 400
    if email != request.profile["email"]:
        if request.profile.get("provider") == "google.com": return jsonify(error="Email is managed by Google"), 400
        try: fa.update_user(request.uid, email=email)
        except Exception: return jsonify(error="That email is already in use"), 400
    ref(f"users/{request.uid}").update({"first": first, "last": last, "email": email}); return jsonify(ok=True)

@app.post("/api/bots")
@user_req
def create_bot():
    j = request.json or {}; name = j.get("name", "").strip()[:40]
    if not name: return jsonify(error="Enter a bot name"), 400
    if len(user_bots(request.uid)) >= MAX_BOTS: return jsonify(error=f"Bot limit reached ({MAX_BOTS})"), 400
    bid = str(secrets.randbelow(900000) + 100000)
    (bdir(bid) / "libs").mkdir(parents=True)
    (bdir(bid) / "bot.py").write_text(f'print("Hello from {name.replace(chr(34), "")}")\nimport time\nwhile True:\n    time.sleep(60)\n')
    (bdir(bid) / "requirements.txt").write_text(""); prep(bid)
    ref(f"bots/{bid}").set({"owner": request.uid, "name": name, "tag": j.get("tag", "Python")[:20], "created": now(), "run": False})
    return jsonify(id=bid)

@app.post("/api/bots/<bid>/<act>")
@user_req
def bot_action(bid, act):
    own(bid)
    if act in ("start", "restart"):
        if request.profile["expires"] < now(): return jsonify(error="Your plan has expired. Contact support to renew."), 402
        restart_bot(bid) if act == "restart" else start_bot(bid)
    elif act == "stop": stop_bot(bid)
    elif act == "delete":
        stop_bot(bid, False); ref(f"bots/{bid}").delete(); shutil.rmtree(bdir(bid), ignore_errors=True); shutil.rmtree(BAK / bid, ignore_errors=True)
    elif act == "clearlogs": (bdir(bid) / "out.log").write_text("")
    else: abort(404)
    return jsonify(ok=True)

@app.get("/api/bots/<bid>/logs")
@user_req
def logs(bid):
    own(bid); p = bdir(bid) / "out.log"
    lines = p.read_text(errors="replace").splitlines()[-300:] if p.exists() else []
    return jsonify(lines=lines, st=status(bid))

@app.post("/api/bots/<bid>/install")
@user_req
def install(bid):
    own(bid); pkg = (request.json or {}).get("package", "").strip(); d = bdir(bid)
    cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", "--no-input", "--target", str(d / "libs")]
    if pkg:
        if any(c in pkg for c in ";|&`$<>\n"): return jsonify(error="Invalid package name"), 400
        if any(t.startswith("-") for t in pkg.split()): return jsonify(error="Only package names are allowed (e.g. aiogram==3.0.0)"), 400
        cmd += pkg.split()
    elif (d / "requirements.txt").exists() and (d / "requirements.txt").read_text().strip(): cmd += ["-r", "requirements.txt"]
    else: return jsonify(error="requirements.txt is empty"), 400
    uid, quota = request.uid, request.profile["plan_mb"]
    def work():
        prep(bid); log(bid, "pip install " + (pkg or "-r requirements.txt"))
        try: r = subprocess.run(cmd, cwd=d, env=benv(bid), capture_output=True, text=True, timeout=900, **run_as(bid)); out, ok = (r.stdout + r.stderr)[-1500:], r.returncode == 0
        except Exception as e: out, ok = str(e), False
        if ok and user_used(uid) > quota: shutil.rmtree(d / "libs", ignore_errors=True); (d / "libs").mkdir(); out, ok = "Storage limit exceeded — packages removed.", False
        prep(bid); log(bid, out + ("\nInstall OK ✔" if ok else "\nInstall FAILED"))
    threading.Thread(target=work, daemon=True).start(); return jsonify(ok=True)

@app.get("/api/bots/<bid>/files")
@user_req
def files(bid): own(bid); return jsonify(files=listed(bid))

@app.route("/api/bots/<bid>/file", methods=["GET", "PUT", "DELETE"])
@user_req
def file(bid):
    own(bid); p = safe(bid, request.args.get("name", ""))
    if request.method == "GET":
        if not p.exists() or not p.is_file(): return jsonify(content="")
        if p.stat().st_size > 1_000_000: return jsonify(error="File too large to edit here"), 400
        return jsonify(content=p.read_text(errors="replace"))
    if request.method == "DELETE":
        shutil.rmtree(p) if p.is_dir() else p.unlink(missing_ok=True); return jsonify(ok=True)
    c = (request.json or {}).get("content", "")
    if user_used(request.uid) + len(c.encode()) / 1048576 > request.profile["plan_mb"]: return jsonify(error="Storage limit reached"), 413
    p.parent.mkdir(parents=True, exist_ok=True); p.write_text(c); prep_path(bid, p); return jsonify(ok=True)

@app.post("/api/bots/<bid>/rename")
@user_req
def rename(bid):
    own(bid); j = request.json or {}; a, b = safe(bid, j.get("from", "")), safe(bid, j.get("to", ""))
    if not a.exists() or b.exists(): return jsonify(error="Cannot rename"), 400
    b.parent.mkdir(parents=True, exist_ok=True); a.rename(b); prep_path(bid, b); return jsonify(ok=True)

@app.post("/api/bots/<bid>/upload")
@user_req
def upload(bid):
    own(bid); pre = request.args.get("dir", ""); room = (request.profile["plan_mb"] - user_used(request.uid)) * 1048576; n = 0
    for f in request.files.getlist("files"):
        name, data = os.path.basename(f.filename or ""), f.read()
        if name.lower().endswith(".zip"):
            try: z = zipfile.ZipFile(io.BytesIO(data))
            except zipfile.BadZipFile: return jsonify(error="Bad ZIP file"), 400
            tot = sum(m.file_size for m in z.infolist())
            if tot > room or tot > 300 * 1048576: return jsonify(error="Storage limit reached"), 413
            for m in z.infolist():
                if m.is_dir(): continue
                t = safe(bid, f"{pre}/{m.filename}".lstrip("/")); t.parent.mkdir(parents=True, exist_ok=True); t.write_bytes(z.read(m)); prep_path(bid, t); n += 1
            room -= tot
        elif name:
            if len(data) > room: return jsonify(error="Storage limit reached"), 413
            t = safe(bid, f"{pre}/{name}".lstrip("/")); t.parent.mkdir(parents=True, exist_ok=True); t.write_bytes(data); prep_path(bid, t); room -= len(data); n += 1
    return jsonify(ok=True, count=n)

@app.route("/api/bots/<bid>/backups", methods=["GET", "POST"])
@user_req
def backups(bid):
    own(bid); d = BAK / bid; d.mkdir(parents=True, exist_ok=True)
    if request.method == "POST":
        with zipfile.ZipFile(d / f"{time.strftime('%Y%m%d-%H%M%S')}.zip", "w", zipfile.ZIP_DEFLATED) as z:
            for r in listed(bid): z.write(bdir(bid) / r, r)
        for old in sorted(d.glob("*.zip"))[:-3]: old.unlink()
    return jsonify(list=[p.name for p in sorted(d.glob("*.zip"), reverse=True)])

@app.post("/api/bots/<bid>/restore")
@user_req
def restore(bid):
    own(bid); z = BAK / bid / os.path.basename((request.json or {}).get("name", ""))
    if not z.exists(): abort(404)
    for r in listed(bid): (bdir(bid) / r).unlink()
    with zipfile.ZipFile(z) as zf:
        for m in zf.infolist():
            if not m.is_dir(): t = safe(bid, m.filename); t.parent.mkdir(parents=True, exist_ok=True); t.write_bytes(zf.read(m))
    prep(bid); return jsonify(ok=True)

@app.get("/api/resources")
@user_req
def resources():
    ram = cpu = run = 0
    for b in user_bots(request.uid):
        if alive(b):
            run += 1
            if psutil:
                try:
                    pr = psutil.Process(procs[b].pid); ps = [pr] + pr.children(recursive=True)
                    ram += sum(x.memory_info().rss for x in ps) / 1048576; cpu += sum(x.cpu_percent(None) for x in ps)
                except Exception: pass
    return jsonify(used_mb=round(user_used(request.uid), 2), quota_mb=request.profile["plan_mb"], ram_mb=round(ram), ram_limit=BOT_RAM_MB * max(run, 1), cpu=round(cpu), running=run,
                   expires=request.profile["expires"])

# ------------------------------------------------------------------ boot
def boot():
    if not FB_OK: return
    try:
        reap_orphans()
        for bid, b in (ref("bots").get() or {}).items():
            if b.get("run") and bdir(bid).exists(): start_bot(bid)
    except Exception as e: print("startup error:", e, flush=True)
    threading.Thread(target=sweep, daemon=True).start(); threading.Thread(target=watch, daemon=True).start()
boot()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(E("PORT", 8080)), threaded=True)
