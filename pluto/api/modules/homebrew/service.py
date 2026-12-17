"""Homebrew: discover buildable projects by path convention and run their scripts.

Convention (one naming, scripts are free to differ):
    nodes/local/<node>/homebrew/mods/<game>/<mod>/build.sh    -> kind "mods"
    nodes/local/<node>/homebrew/games/<game>/build.sh         -> kind "games"
    nodes/local/<node>/homebrew/tools/<tool>/build.sh         -> kind "tools"
    nodes/local/<node>/homebrew/ports/<game>/<port>/build.sh  -> kind "ports"

A folder is an item when it has build.sh, except a game's vanilla/ (the original game rebuilt) and
its decomp (mods/<game>/<x>-decomp/): the plain game lives in the Media catalogue, so Pluto lists
only real mods. Both still build from a terminal. Parameters are the keys of the gitignored .env
files (this machine's values): a mod gets its game's (mods/<game>/.env, shared by every mod of
that game, e.g. the base ROM path) plus its own (<mod>/.env); a mod's own key wins over a game
key of the same name. An item's constant config (the same on every machine) is its committed
config.json: {"name": its display name, "noRelease": why it can never be published,
"decomp": the decomp or disassembly folder it is built on, always its sibling}. The item's own .env may add
MOD_NAME_SUFFIX, put after the name (a mod built once per place: "OSM Trafalgar Square").

A port is the one kind whose game and whose output live on different systems: a Sega Pico
game converted to run on a Mega Drive is still that Pico game (its title, its cover, its
Media link), while the ROM it builds is a Mega Drive ROM. So for a port CATALOGUE names the
game on its ORIGIN system and the port's own node is its target, which is why it sits under
the node whose hardware runs the build. A port targeting something other than its node says
so in a TARGET file (one line, a system name).

A game folder (mods/<game>/) can carry a CATALOGUE file: one line "<system> <game-key>",
the game's identity in the Media catalogue (catalogue/<system>/digital.json). It gives the
real title, the cover and the Media link, and tells deploy which system the builds are.
A game made from scratch (games/<name>/) can carry its own.

A build announces what it produced with a "##OUTPUT:<path>" line (like deploy.sh's
##STEP:). The last output per item is kept (outputs file, set by the API), so Deploy can
publish it into the Lab library as a catalogue file and send it on to other nodes.

A released item has a RELEASE file: one line "<owner>/<repo> <tag-prefix>" pointing at its
GitHub releases (the distribution repo, e.g. game-mods). The newest stable release whose
tag starts with the prefix is shown; if there is none, the newest pre-release. Its download
counts come with it: per release (the sum of its assets' download_count) and in total, as of
the last fetch (cached _RELEASES_TTL; refresh_releases() drops the cache). Items whose RELEASE
files name the same repo and prefix ship as one bundle, so the counts are shared; each lists
the others (bundledWith).

A mod names what it is built on in config.json's "decomp" (a folder name, always the mod's
sibling: mods/<game>/<name>, e.g. crazy-taxi-decomp, s1disasm); the item carries the name.
decomp_levels() gives one such folder's levels by its path: its tools/progress.py's printout as
it is, cached until the folder's commit changes or _DECOMP_TTL passes.
"""
import os
import re

try:
    from ..catalogue import names as catalogue_names
except (ImportError, ValueError):
    from catalogue import names as catalogue_names
import signal
import subprocess
import sys
import threading
import time
import json
from urllib.request import urlopen, Request

KINDS = ("mods", "games", "tools")
ACTIONS = ("build",)                  # sending is the catalogue job, never a per-item script
_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")

_STAGE = re.compile(r"(alpha|beta|rc|pre)", re.I)
_VERSION = re.compile(r"v?(\d+(?:\.\d+)*(?:-[A-Za-z0-9.]+)?)$")
_releases_cache = {}           # "owner/repo" -> (fetched_at, releases list or None)
_RELEASES_TTL = 600            # GitHub unauthenticated API allows 60 calls/hour
_DECOMP_TTL = 24 * 3600        # a decomp's levels move with its commits: kept a day unless HEAD moves
_decomp_cache = {}             # decomp folder -> (HEAD, time, entry)

_titles_cache = {}             # system -> (mtime, {game-key: title})

_outputs_path = None           # set by the API: <pluto>/logs/homebrew-outputs.json
_outputs_lock = threading.Lock()

_procs = {}                    # item id -> Popen of the running action
_procs_lock = threading.Lock()

_jobs = {}                     # item id -> the build/send job: its events so far, kept for re-attaching
_jobs_lock = threading.Lock()


class Job:
    """A build or send that runs on its own thread, whoever is watching. Its events are kept,
    so a reloaded page (or a second tab) re-attaches and replays the console from the start."""

    def __init__(self, item_id, node):
        self.item_id, self.node = item_id, node or None
        self.events = []                       # [(event, data)]
        self.done = False
        self.cond = threading.Condition()

    def emit(self, event, data):
        with self.cond:
            self.events.append((event, str(data)))
            if event == "done":
                self.done = True
            self.cond.notify_all()

    def follow(self, timeout=15):
        """Yield every event from the first, then new ones as they come; None now and then
        (every `timeout` s) so the caller can keep the connection alive. Ends after 'done'."""
        i = 0
        while True:
            with self.cond:
                if i >= len(self.events) and not self.done:
                    self.cond.wait(timeout)
                batch = self.events[i:]
                finished = self.done
            if not batch:
                if finished:
                    return
                yield None
                continue
            for ev in batch:
                yield ev
            i += len(batch)
            if finished and i >= len(self.events):
                return


def job(item_id):
    """The item's running job, or None."""
    with _jobs_lock:
        j = _jobs.get(item_id)
        return j if j and not j.done else None


def new_job(item_id, node):
    """Register a new job; RuntimeError if one is already running for this item."""
    with _jobs_lock:
        j = _jobs.get(item_id)
        if j and not j.done:
            raise RuntimeError("%s is already running" % item_id)
        j = _jobs[item_id] = Job(item_id, node)
        return j


def forget_job(item_id):
    """Drop the item's finished job (its kept console); a running one stays. -> dropped?"""
    with _jobs_lock:
        j = _jobs.get(item_id)
        if j and j.done:
            del _jobs[item_id]
            return True
        return False


def _orphan(folder, action):
    """PID of a <folder>/<action>.sh still running from before an API restart (its job died
    with the old API, the script did not), or None."""
    script = os.path.join(folder, action + ".sh")
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True).stdout
    except OSError:
        return None
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if cmd.strip() in ("bash " + script, "/bin/bash " + script) or cmd.strip().endswith(" " + script):
            return int(pid)
    return None


def is_running(item_id):
    """Whether an action is still going. A process that has exited counts as finished even
    if nobody cleaned up after it: without this an interrupted run leaves the item stuck
    on "building" and refusing to start again."""
    with _procs_lock:
        proc = _procs.get(item_id)
        if proc is None:
            return False
        if proc.poll() is None:
            return True
        _procs.pop(item_id, None)
        return False


def _nodash(text):
    """No em or en dashes in the UI: a spaced dash used as a pause becomes a colon, any
    other one a comma (titles and descriptions come from READMEs and GitHub, not us)."""
    if not text:
        return text
    text = re.sub(r"\s+[\u2014\u2013]\s+", ": ", text)
    return re.sub(r"\s*[\u2014\u2013]\s*", ", ", text)


def _unquote(raw):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        inner = raw[1:-1]
        if raw[0] == "'":
            return inner
        return re.sub(r'\\(["\\$`])', r"\1", inner)   # undo _quote's escapes
    return raw


def _parse_env(path):
    """KEY -> value, last one wins. Missing file -> {}."""
    values = {}
    if not os.path.isfile(path):
        return values
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = _KEY.match(line.strip())
            if m:
                values[m.group(1)] = _unquote(m.group(2))
    return values


def _parse_params(path):
    """Ordered params from a .env: key, value, and the comment lines directly above it as its help;
    a blank line ends a comment block (so a file's header comment is not a param's help)."""
    params, notes = [], []
    with open(path, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s:
                notes = []
            elif s.startswith("#"):
                notes.append(s.lstrip("#").strip())
            else:
                m = _KEY.match(s)
                if m:
                    params.append({"key": m.group(1), "value": _unquote(m.group(2)), "default": "",
                                   "help": " ".join(notes)})
                notes = []
    return params


def _config(folder):
    """The item's constant config (config.json, committed): {} when it has none."""
    try:
        with open(os.path.join(folder, "config.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _mod_name(folder):
    """The item's display name: config.json's "name". It used to be scraped from the README's
    first heading, which made documentation double as metadata: with no README a build went out
    named after its folder ("sonic-infinite-jump").
    """
    name = _config(folder).get("name")
    if not name or not name.strip():
        return None
    # MOD_NAME_SUFFIX in the item's own .env (this machine's value) is added after the name: a mod built once per place (OSM) is
    # "OSM Trafalgar Square", so each place's build is a file of its own (the name is also the ROM's file name, lab_filename).
    suffix = (_parse_env(os.path.join(folder, ".env")).get("MOD_NAME_SUFFIX") or "").strip()
    return _nodash(("%s %s" % (name.strip(), suffix)) if suffix else name.strip())


def _public(folder):
    """PUBLIC in the item's own .env (this machine's value): the build that goes out, as opposed to the mod it is
    made from. The list shows it under that mod (same name, same console), with a badge, and sorts the mods that
    have one first. Any value but empty, 0, no or false is on."""
    value = (_parse_env(os.path.join(folder, ".env")).get("PUBLIC") or "").strip().lower()
    return value not in ("", "0", "no", "false")


def _unreleasable(folder):
    """Why this is never going out, from config.json's "noRelease" -- the value IS the reason
    ("Nintendo IP", "uses art from another game"). Some mods cannot be published whatever state
    they are in, so "Unreleased" is the wrong thing to say about them: it reads as pending.
    Empty or missing = a normal mod.
    """
    why = _config(folder).get("noRelease")
    return _nodash(why.strip()) if why and why.strip() else None


def _plain(text):
    """Markdown inline syntax out of a README line: [label](url) -> label, **bold**/`code` -> bare."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\*\*|__|`", "", text).strip()


def _readme(folder):
    """The first paragraph of README.md as a description, or None. The README is docs; an image-only
    line (a badge) is not text, and the markdown in the prose is shown as plain words."""
    path = os.path.join(folder, "README.md")
    if not os.path.isfile(path):
        return None
    para, lines = [], open(path, encoding="utf-8").read().splitlines()
    for line in lines:
        s = line.strip()
        if not s:
            if para:
                break
            continue
        if s.startswith(("#", "```", "|", "-", "* ", ">")) and not para:
            continue
        s = _plain(s)
        if not s:
            continue
        para.append(s)
    text = _nodash(" ".join(para))
    return (text[:400] + "...") if len(text) > 400 else (text or None)


def _node_name(repo_root, node):
    """The node's display name (NODE_NAME in its .env, else .env.sample), e.g. "Mega Drive"."""
    for f in (".env", ".env.sample"):
        name = _parse_env(os.path.join(repo_root, "nodes", "local", node, f)).get("NODE_NAME")
        if name:
            return name
    return node


def _releases(repo):
    now = time.time()
    hit = _releases_cache.get(repo)
    if hit and now - hit[0] < _RELEASES_TTL:
        return hit[1]
    try:
        req = Request("https://api.github.com/repos/%s/releases?per_page=100" % repo,
                      headers={"Accept": "application/vnd.github+json", "User-Agent": "pluto-homebrew"})
        with urlopen(req, timeout=4) as r:
            data = json.load(r)
    except Exception:
        data = None                                   # offline / rate limited: no links, retry later
    _releases_cache[repo] = (now, data)
    return data


def _git_head(folder):
    """The commit a git folder is at (its .git/HEAD resolved; a submodule's .git file points at its
    git dir), or None."""
    git = os.path.join(folder, ".git")
    try:
        if os.path.isfile(git):                       # "gitdir: <path>"
            line = open(git, encoding="utf-8").read().strip()
            git = os.path.normpath(os.path.join(folder, line.split(":", 1)[1].strip()))
        head = open(os.path.join(git, "HEAD"), encoding="utf-8").read().strip()
        if not head.startswith("ref: "):
            return head
        ref = head[5:]
        path = os.path.join(git, ref)
        if os.path.isfile(path):
            return open(path, encoding="utf-8").read().strip()
        for line in open(os.path.join(git, "packed-refs"), encoding="utf-8"):
            if line.endswith(" " + ref + "\n"):
                return line.split()[0]
    except OSError:
        pass
    return None


def badge_file(repo_root, path):
    """The progress badge (badges/progress.svg) of a decomp, by its repo-relative folder, as a file path.
    ValueError when the folder is not under nodes/local/<node>/homebrew/ or has no badge."""
    homebrew_root = os.path.realpath(os.path.join(repo_root, "nodes", "local"))
    folder = os.path.realpath(os.path.join(repo_root, path or ""))
    if not path or not folder.startswith(homebrew_root + os.sep) or "/homebrew/" not in folder:
        raise ValueError("no homebrew folder %s" % path)
    badge = os.path.join(folder, "badges", "progress.svg")
    if not os.path.isfile(badge):
        raise ValueError("no badge in %s" % path)
    return badge


def decomp_levels(repo_root, path, refresh=False):
    """One decomp's levels, by its repo-relative folder (a mod's sibling, named in its config.json
    "decomp"): {name, path, commit, progress (tools/progress.py's printout as it is, or null when
    the folder has none, e.g. a disassembly), updated (epoch seconds of that run, or null),
    error}. Cached until the folder's commit changes or _DECOMP_TTL passes; refresh runs it again.
    ValueError when the path is not a folder under nodes/local/<node>/homebrew/."""
    homebrew_root = os.path.realpath(os.path.join(repo_root, "nodes", "local"))
    folder = os.path.realpath(os.path.join(repo_root, path or ""))
    if not path or not folder.startswith(homebrew_root + os.sep) or "/homebrew/" not in folder \
            or not os.path.isdir(folder):
        raise ValueError("no homebrew folder %s" % path)
    head, now = _git_head(folder), time.time()
    entry = {"name": os.path.basename(folder), "path": os.path.relpath(folder, repo_root),
             "commit": head, "progress": None, "updated": None, "error": None}
    if not os.path.isfile(os.path.join(folder, "tools", "progress.py")):
        return entry                                  # a disassembly: no levels
    hit = _decomp_cache.get(folder)
    if not refresh and hit and hit[0] == head and now - hit[1] < _DECOMP_TTL:
        return hit[2]
    try:
        run = subprocess.run([sys.executable, "tools/progress.py"], cwd=folder, capture_output=True,
                             text=True, timeout=30)
        text = run.stdout.rstrip("\n")
        error = None if run.returncode == 0 else (run.stderr.strip() or "exit %d" % run.returncode)
    except (OSError, subprocess.TimeoutExpired) as e:
        text, error = "", str(e)
    if error or not text:                             # not set up on this machine (no 1ST_READ.BIN to measure):
        committed = _readme_progress(folder)          # the report committed in its README, a 0 shown as 0
        if committed:
            text, error = committed, None
    entry = dict(entry, progress=text, updated=int(now), error=error)
    _decomp_cache[folder] = (head, now, entry)
    return entry


def _readme_progress(folder):
    """The Progress block committed in a decomp's README (between <!-- progress --> and <!-- /progress -->,
    the fences stripped): what tools/progress.py printed at the last commit, for a checkout that cannot run
    it. None when there is none."""
    try:
        with open(os.path.join(folder, "README.md"), encoding="utf-8") as f:
            readme = f.read()
    except OSError:
        return None
    m = re.search(r"<!-- progress -->\s*```\n(.*?)```\s*<!-- /progress -->", readme, re.S)
    return m.group(1).rstrip("\n") if m else None


def refresh_releases():
    """Forget the cached GitHub releases: the next listing fetches them (and their counts) again."""
    _releases_cache.clear()


def _downloads(releases, prefix, fetched_at):
    """Download counts of the releases whose tag starts with prefix: per release, newest first,
    and the total. A release's count is the sum of its assets' download_count."""
    versions = []
    for r in releases:
        version = _VERSION.search(r["tag_name"])
        versions.append({"version": version.group(1) if version else r["tag_name"][len(prefix):],
                         "name": _nodash(r.get("name") or r["tag_name"]), "url": r.get("html_url"),
                         "prerelease": bool(r.get("prerelease")),
                         "count": sum(a.get("download_count") or 0 for a in r.get("assets") or [])})
    return {"total": sum(v["count"] for v in versions), "versions": versions,
            "checked": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(fetched_at))}


def _release(folder):
    path = os.path.join(folder, "RELEASE")
    if not os.path.isfile(path):
        return None
    ref = next((l.split() for l in open(path, encoding="utf-8") if l.strip() and not l.startswith("#")), [])
    if len(ref) != 2:
        return None
    repo, prefix = ref
    matches = [r for r in (_releases(repo) or [])
               if not r.get("draft") and r.get("tag_name", "").startswith(prefix)]
    if not matches:
        return None
    matches.sort(key=lambda r: r.get("published_at") or "", reverse=True)
    stable = [r for r in matches if not r.get("prerelease") and not _STAGE.search(r["tag_name"][len(prefix):])]
    pick = (stable or matches)[0]
    version = _VERSION.search(pick["tag_name"])
    return {"url": pick.get("html_url"), "name": _nodash(pick.get("name") or pick["tag_name"]),
            "version": version.group(1) if version else None, "stable": bool(stable),
            "downloads": _downloads(matches, prefix, _releases_cache[repo][0]),
            "source": "%s %s" % (repo, prefix), "bundledWith": []}


def _catalogue_game(repo_root, folder):
    """{system, key, title} from the CATALOGUE file in folder, or None. Title from the
    catalogue's digital.json (cached by mtime); the key itself if the game isn't listed."""
    path = os.path.join(folder, "CATALOGUE")
    if not os.path.isfile(path):
        return None
    ref = next((l.split() for l in open(path, encoding="utf-8") if l.strip() and not l.startswith("#")), [])
    if len(ref) != 2:
        return None
    system, key = ref
    digital = os.path.join(repo_root, "catalogue", system, "digital.json")
    titles = {}
    try:
        mtime = os.path.getmtime(digital)
        hit = _titles_cache.get(system)
        if hit and hit[0] == mtime:
            titles = hit[1]
        else:
            with open(digital, encoding="utf-8") as f:
                games = json.load(f).get("games", {})
            titles = {k: (v.get("title") if isinstance(v, dict) else None) for k, v in games.items()}
            _titles_cache[system] = (mtime, titles)
    except (OSError, ValueError):
        pass
    return {"system": system, "key": key, "title": _nodash(titles.get(key) or key), "listed": key in titles}


def game_env(repo_root, system, key):
    """The settings of the homebrew game folder whose CATALOGUE is "<system> <key>": its
    .env. {} when no folder claims the game. Lets a
    game carry how it should be played (e.g. FLYCAST_SINGLE_THREADED) next to how it's built."""
    local = os.path.join(repo_root, "nodes", "local")
    for node in _dirs(local):
        hb = os.path.join(local, node, "homebrew")
        for folder in ([os.path.join(hb, "mods", g) for g in _dirs(os.path.join(hb, "mods"))] +
                       [os.path.join(hb, "games", g) for g in _dirs(os.path.join(hb, "games"))]):
            game = _catalogue_game(repo_root, folder)
            if game and game["system"] == system and game["key"] == key:
                return _parse_env(os.path.join(folder, ".env"))
    return {}


def _param_scopes(folder, group):
    """[(scope, env_path)] for an item: its game's .env first (mods only), then its own."""
    scopes = []
    if group:
        scopes.append(("game", os.path.join(os.path.dirname(folder), ".env")))
    scopes.append(("item", os.path.join(folder, ".env")))
    return [(sc, p) for sc, p in scopes if os.path.isfile(p)]


def _target(folder):
    """The system a port's build is for, from its TARGET file, or None.

    Only a port needs it, and only when that system is not the node it is built on.
    """
    path = os.path.join(folder, "TARGET")
    if not os.path.isfile(path):
        return None
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#"):
            return line.split()[0]
    return None


def _item(repo_root, node, kind, group, name, folder):
    scopes = _param_scopes(folder, group)
    own = set()
    for sc, env_path in scopes:
        if sc == "item":
            own = {p["key"] for p in _parse_params(env_path)}
    params, env_paths = [], []
    for sc, env_path in scopes:
        env_paths.append(os.path.relpath(env_path, repo_root))
        for p in _parse_params(env_path):
            if sc == "game" and p["key"] in own:
                continue
            p["scope"] = sc
            params.append(p)
    title, description = _mod_name(folder), _readme(folder)
    item_id = "/".join(x for x in (node, kind, group, name) if x)
    game = _catalogue_game(repo_root, os.path.dirname(folder) if group else folder)
    # A homebrew ROM's system is its own -- its homebrew node (nodes/local/<node>/homebrew),
    # e.g. megadrive -- with an optional CATALOGUE override. It does NOT need to match a game
    # in the retail catalogue: a tool or an original game is sendable on its own terms.
    #
    # A port is the exception: its CATALOGUE names the game on the system it came FROM, which
    # must not decide where the build goes. A Pico game converted to a Mega Drive ROM belongs
    # in the megadrive library and on megadrive cards, so a port takes its TARGET, else its
    # node, and never the origin game's system.
    target = _target(folder)
    if kind == "ports":
        system = target or node
    else:
        system = target or (game or {}).get("system") or node
    return {
        "id": item_id, "node": node, "nodeName": _node_name(repo_root, node),
        "kind": kind, "group": group, "name": name,
        # no MOD_NAME: the folder is shown as it is, never a name made up from it
        "title": title or name, "named": bool(title), "description": description,
        "path": os.path.relpath(folder, repo_root),
        "actions": [a for a in ACTIONS if os.path.isfile(os.path.join(folder, a + ".sh"))],
        "params": params,
        "paramsPaths": env_paths,
        "running": is_running(item_id) or job(item_id) is not None,
        "runningSend": (job(item_id) or Job(None, None)).node,   # where the running job sends (null = a build)
        "release": _release(folder),
        # never publishable (IP that is not ours), with the reason: not the same as unreleased
        "noRelease": _unreleasable(folder),
        "public": _public(folder),
        "output": last_output(item_id),
        "system": system,
        "game": game,
        # the system a port came FROM, so the UI can say "Pico -> Mega Drive" (None otherwise).
        # Its name is the node's when that system has one; a system with no node of its own
        # (there is no Pico node) keeps its catalogue key, which is honest rather than invented.
        "origin": (game or {}).get("system") if kind == "ports" else None,
        "originName": (_node_name(repo_root, (game or {}).get("system"))
                       if kind == "ports" and (game or {}).get("system") else None),
        # config.json's "decomp": the folder name of what it is built on (its sibling), else None
        "decomp": _config(folder).get("decomp"),
    }


def _is_decomp(name):
    """A decomp, disassembly or recomp folder next to a game's mods: <game>-decomp, s1disasm, dbzbr-disasm,
    <game>-recomp (a static recompilation: a game repository of the satrecomp / cps2recomp kind)."""
    return name.endswith("-decomp") or name.endswith("-recomp") or "disasm" in name


def _kickoff(folder):
    """Whether a decomp is a kick-off one (the dc-decomp-kickoff skill's layout): its KICKOFF file, or the
    template's `disc` target. It is listed whoever committed last."""
    return os.path.isfile(os.path.join(folder, "KICKOFF")) or _decomp_buildable(folder)


def _mine(repo_root, folder):
    """Whether a decomp is ours: its last commit's author is this checkout's git user. Others'
    decomps (sonicretro's disassemblies) measure progress their own way, so they are not tracked."""
    def git(*args, cwd):
        try:
            return subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True,
                                  timeout=5).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""
    me = git("config", "user.email", cwd=repo_root)
    return bool(me) and git("log", "-1", "--format=%ae", cwd=folder) == me


def _is_recomp(name):
    return name.endswith("-recomp")


def _recomp_buildable(folder):
    """Whether a recomp can build and run: its own build.sh (what Build runs) and run.sh (what Play runs)."""
    return os.path.isfile(os.path.join(folder, "build.sh")) and os.path.isfile(os.path.join(folder, "run.sh"))


def _decomp_item(repo_root, node, game, name, folder):
    """A disassembly, decomp or recomp as an item of its own (the Disasm / Decomp / Recomp sub-tab), mod or no mod:
    its levels, and a Build (then Send) when it can make a disc (_decomp_buildable): the game built
    from the decomp's C, put into a copy of the player's own disc. Nothing to release. It names itself
    as its decomp, so the detail asks /homebrew/decomp for its own folder."""
    it = _item(repo_root, node, "decomps", game, name, folder)
    recomp = _is_recomp(name)
    buildable = _recomp_buildable(folder) if recomp else _decomp_buildable(folder)
    # (a recomp's actions are the scripts it has, as for any other item: its build.sh)
    it.update(actions=it["actions"] if recomp else ["build"] if buildable else [], release=None, noRelease=None,
              flavour="recomp" if recomp else "disasm" if "disasm" in name else "decomp",
              decomp=name, hasProgress=os.path.isfile(os.path.join(folder, "tools", "progress.py")),
              recomp=recomp)
    if not buildable:
        it.update(params=[], paramsPaths=[], output=None)
    return it


# A decomp's Build: the C build and a disc image of it, patched into a copy of the player's own disc
# (GDI in the decomp's gitignored .env, next to SDK_PATH: this machine's value, never committed).
# The decomp's own build.sh is the byte-for-byte assembly check, not this. make disc is the
# skill template's target; the image it writes is announced like any other build's output.
_DECOMP_BUILD = """set -eu
[ -f .env ] && . ./.env
: "${GDI:?GDI is not set: put GDI=\\"/path/to/your original .gdi\\" in the .env of this decomp (%(env)s)}"
echo "##STEP:build"
make disc GDI="$GDI"
echo "##OUTPUT:$PWD/build/disc-cbuild/$(basename "$GDI")"
"""


# The same for an arcade decomp, whose game is a cart image and not a disc (the NAOMI Crazy Taxi): its Makefile has a `cart`
# target in place of `disc`, and CART in its .env names the player's own cart image.
_CART_BUILD = """set -eu
[ -f .env ] && . ./.env
: "${CART:?CART is not set: put CART=\\"/path/to/your original cart image\\" in the .env of this decomp (%(env)s)}"
echo "##STEP:build"
make cart CART="$CART"
echo "##OUTPUT:$PWD/build/cart-cbuild/$(basename "$CART")"
"""


# A decomp's native port (the Virtua Tennis way: port/runtime/ and the step-10 tools): the game's C
# built into a Linux program in the decomp's build container (PORT_IMAGE in its .env), then every
# file of the player's own disc (GDI) into the folder the program reads. Pluto then copies both to
# the Batocera box (the API's _port_ship), where Play starts it.
_PORT_BUILD = """set -eu
[ -f .env ] && . ./.env
: "${GDI:?GDI is not set: put GDI=\\"/path/to/your original .gdi\\" in the .env of this decomp (%(env)s)}"
: "${PORT_IMAGE:?PORT_IMAGE is not set: put PORT_IMAGE=\\"<the port build container>\\" in the .env of this decomp (%(env)s)}"
echo "##STEP:build"
set -o pipefail
# --keep-objects: only the files changed since the last build are compiled again (a full build: the same line without it,
# from a terminal)
# the program is named after your disc image (GDI; native_build.py's last line: link: build/native/<its name>)
docker run --rm -v "$PWD":/work -w /work "$PORT_IMAGE" python3 tools/10-port/native_build.py --keep-objects 2>&1 | while IFS= read -r l; do
    echo "$l"
    case "$l" in "link: "*) echo "##OUTPUT:$PWD/${l#link: }" ;; esac
done
echo "##STEP:data"
python3 tools/10-port/extract_disc.py "$GDI"
"""


def _port_buildable(folder):
    """Whether a decomp has a native port: its port/runtime/ and the step-10 build tool."""
    return (os.path.isdir(os.path.join(folder, "port", "runtime"))
            and os.path.isfile(os.path.join(folder, "tools", "10-port", "native_build.py")))


def _port_item(repo_root, node, game, name, folder):
    """A decomp's native port as an item of its own, next to its decomp: Build (build it, copy it to
    Batocera), Play (start it there), Stop. Its id is the decomp's plus /port."""
    it = _decomp_item(repo_root, node, game, name, folder)
    it.update(id=it["id"] + "/port", name="port", title="port", named=False, flavour="port", port=True,
              actions=["build"], hasProgress=False, system=None, game=it.get("game"))
    it["running"] = is_running(it["id"]) or job(it["id"]) is not None
    it["runningSend"] = (job(it["id"]) or Job(None, None)).node
    it["output"] = last_output(it["id"])
    return it


def _decomp_target(folder):
    """What a decomp's Build makes: "disc" (its Makefile has the template's `disc` target), "cart" (a `cart` target, an arcade
    decomp) or None. A Makefile with both builds the disc."""
    try:
        with open(os.path.join(folder, "Makefile"), encoding="utf-8", errors="replace") as f:
            starts = {line.split(":", 1)[0] for line in f if ":" in line}
    except OSError:
        return None
    return "disc" if "disc" in starts else "cart" if "cart" in starts else None


def _decomp_buildable(folder):
    """Whether a decomp can make a disc or a cart image (_decomp_target)."""
    return _decomp_target(folder) is not None


def _dirs(parent):
    if not os.path.isdir(parent):
        return []
    return sorted(d for d in os.listdir(parent)
                  if not d.startswith(".") and os.path.isdir(os.path.join(parent, d)))


def discover(repo_root):
    items = []
    local = os.path.join(repo_root, "nodes", "local")
    for node in _dirs(local):
        hb = os.path.join(local, node, "homebrew")
        for game in _dirs(os.path.join(hb, "mods")):
            for mod in _dirs(os.path.join(hb, "mods", game)):
                folder = os.path.join(hb, "mods", game, mod)
                if _is_decomp(mod):
                    if _kickoff(folder) or _mine(repo_root, folder):   # a kick-off decomp, or our own; others' disassemblies are not tracked
                        items.append(_decomp_item(repo_root, node, game, mod, folder))
                        if _port_buildable(folder):
                            items.append(_port_item(repo_root, node, game, mod, folder))
                    continue
                if mod == "vanilla":
                    continue
                if os.path.isfile(os.path.join(folder, "build.sh")):
                    items.append(_item(repo_root, node, "mods", game, mod, folder))
        for game in _dirs(os.path.join(hb, "ports")):
            for port in _dirs(os.path.join(hb, "ports", game)):
                if port == "vanilla" or port.endswith("-decomp"):
                    continue
                folder = os.path.join(hb, "ports", game, port)
                if os.path.isfile(os.path.join(folder, "build.sh")):
                    items.append(_item(repo_root, node, "ports", game, port, folder))
        for kind in ("games", "tools"):
            for name in _dirs(os.path.join(hb, kind)):
                folder = os.path.join(hb, kind, name)
                if os.path.isfile(os.path.join(folder, "build.sh")):
                    items.append(_item(repo_root, node, kind, None, name, folder))
    # Items whose RELEASE files point at the same releases ship as one bundle (e.g. both
    # languages of a translation): the counts are the bundle's, so each names the others.
    for it in items:
        rel = it.get("release")
        if rel:
            rel["bundledWith"] = [o["title"] for o in items if o is not it and o.get("release")
                                  and o["release"]["source"] == rel["source"]]
    return items


def find(repo_root, item_id):
    """The item with this id, re-discovered (never trust a client-supplied path)."""
    return next((i for i in discover(repo_root) if i["id"] == item_id), None)


def _quote(value):
    return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def save_params(repo_root, item, values):
    """Write each .env the item's params come from (game, then own), in place: a key gets the
    submitted value (or keeps its current one); comments and order stay."""
    folder = os.path.join(repo_root, item["path"])
    scopes = _param_scopes(folder, item["group"])
    if not scopes:
        raise ValueError("this item has no parameters")
    owners = {p["key"]: p["scope"] for p in item["params"]}
    for sc, env_path in scopes:
        _write_env(env_path, {k: v for k, v in values.items() if owners.get(k) == sc})


def _write_env(env_path, values):
    out = []
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            m = _KEY.match(line.strip())
            if m and m.group(1) in values:
                out.append("%s=%s\n" % (m.group(1), _quote(str(values[m.group(1)]))))
            else:
                out.append(line if line.endswith("\n") else line + "\n")
    tmp = env_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(out)
    os.replace(tmp, env_path)


def start(repo_root, item, action):
    """Start an action; returns the Popen (stdout = merged output) or raises RuntimeError."""
    if action not in item["actions"]:
        raise RuntimeError("no %s for %s" % (("build (a recomp needs build.sh and run.sh)" if item.get("recomp") else "build (no disc or cart target in its Makefile)") if item["kind"] == "decomps" else action + ".sh", item["id"]))
    folder = os.path.join(repo_root, item["path"])
    env = os.environ.copy()
    env["PATH"] = "/usr/local/bin:/opt/homebrew/bin:" + env.get("PATH", "")   # docker/colima when launched outside a login shell
    env["PYTHONUNBUFFERED"] = "1"
    if is_running(item["id"]):
        raise RuntimeError("%s is already running" % item["id"])
    if item.get("port"):                                       # the native port's build above
        cmd = ["bash", "-c", _PORT_BUILD % {"env": os.path.join(item["path"], ".env")}]
    elif item["kind"] == "decomps" and not item.get("recomp"):   # no build.sh of its own: the disc build above
        script = _CART_BUILD if _decomp_target(folder) == "cart" else _DECOMP_BUILD
        cmd = ["bash", "-c", script % {"env": os.path.join(item["path"], ".env")}]
    else:
        pid = _orphan(folder, action)
        if pid:
            raise RuntimeError("%s.sh is still running from before (pid %d): wait for it, or kill it" % (action, pid))
        cmd = ["bash", os.path.join(folder, action + ".sh")]
    with _procs_lock:
        proc = subprocess.Popen(cmd, cwd=folder, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", start_new_session=True)
        _procs[item["id"]] = proc
    return proc


def set_outputs_file(path):
    global _outputs_path
    _outputs_path = path


def _load_outputs():
    try:
        with open(_outputs_path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return {}


def record_output(item_id, path):
    """Remember an item's latest build output (from a ##OUTPUT: line)."""
    if not _outputs_path:
        return
    with _outputs_lock:
        data = _load_outputs()
        data[item_id] = {"path": path, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        os.makedirs(os.path.dirname(_outputs_path), exist_ok=True)
        tmp = _outputs_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, _outputs_path)


def last_output(item_id):
    """{path, at} of the item's last build output if the file still exists, else None."""
    out = _load_outputs().get(item_id)
    return out if out and os.path.isfile(out.get("path", "")) else None


_UNSAFE = re.compile(r'[\\/:*?"<>|]+')


def lab_filename(item, output_path):
    """The name a build gets in the Lab library, in the catalogue's naming (names.py):
    "<game title> [<mod> v<version>]<ext>". The bracket makes it a variant of the game, so it
    groups with the game but never replaces the original file. A standalone homebrew (a tool or an
    original game, no CATALOGUE) has no base game to be a variant of, so it is just its title."""
    ext = os.path.splitext(output_path)[1].lower()
    game = item.get("game")
    if not game:
        return "%s%s" % (_UNSAFE.sub(" ", item["title"]).strip(), ext)
    title = _UNSAFE.sub(" ", game.get("title") or item["name"]).strip()
    mod = "Decomp" if item["kind"] == "decomps" else item["title"]
    version = (item.get("release") or {}).get("version")
    # "by cpc" is what marks the file as ours, so a send replaces it on a node instead of
    # skipping it: our bytes change from build to build under the same catalogue name.
    tag = _UNSAFE.sub(" ", "%s by cpc v%s" % (mod, version) if version else "%s by cpc" % mod)
    tag = tag.replace("[", "(").replace("]", ")").strip()
    return "%s [%s]%s" % (title, tag, ext)


def finish(item_id):
    with _procs_lock:
        _procs.pop(item_id, None)


def stop(item_id):
    """Terminate the running action's whole process group (build containers, Flycast...)."""
    with _procs_lock:
        proc = _procs.get(item_id)
    if not proc:
        return False
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    return True
