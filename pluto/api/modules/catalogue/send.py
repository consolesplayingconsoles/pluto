#!/usr/bin/env python3
"""
send.py -- copy games from the catalogue onto a node: one contract, a strategy per target.

    plan(root, system, target, sources, files=None, all_missing=False) -> Plan
    STRATEGIES[kind](plan, ctx) -> {"status": "command", "command": str} | {"status": "done", "lines": [...]}

The unit is a COPY of a game: one variant (original, a translation, a mod). A copy is skipped
when the target already holds that game with the same variant label. Otherwise it is taken
from the best other node that holds it (sources = preference order, lab first: it's local),
never from the target itself, and written under its canonical name (names.canonical_name),
never the source file's name.

Strategies, chosen from the target node (strategy_for):
  local    lab            this Mac's library, <ROMS_PATH>/<system>/roms
  batocera batocera       the box's /userdata/roms/<system>, over SSH
  sd       SD_LABEL +     a card in the Pi hub, under SD_ROMS_DIR; ROMs unpacked from .zip
                          (an archive we cannot open, .7z and friends, is skipped, not copied)
           SD_ROMS_DIR
  hdd      PS2_HDD_BYTES  the PS2's APA drive. On this Mac it is root only, so the answer is
                          the Terminal command (nodes/local/<node>/scripts/ps2hdd.py install);
                          on PS2_HDD_HOST (the Pi hub) Pluto runs ps2hdd-hub.py install itself
local, batocera and sd share _files: one file per game, or a disc folder for .gdi/.cue (the
descriptor as <name>.gdi plus the track files it lists, in <name>/), written
beside the target as .part, size-checked, renamed; then the target is rescanned. Arcade systems
keep the source file name (romsets are looked up by it).
  ftp   FTP_PATH        a PS3's webMAN FTP: ISOs into /dev_hdd0/PS3ISO, where webMAN
                          mounts them from (there is no shell on a PS3)
  gdemu SD_LAYOUT=gdemu a GDEMU card: a game per numbered slot after openMenu's 01, and
                          openMenu's game list (OPENMENU.INI in 01's image) rewritten in place
  netboot HOST_IP +     a board that loads one game into memory and boots it: nothing is
        scripts/netboot.py  stored, so nothing is rescanned. The node holding the copy runs
                          the target's netboot.py on its own file (ctx["boot"]); one game a send
The caller (the API) never branches on the kind: it hands the plan to STRATEGIES.

Pure stdlib, 3.6-safe, ASCII only.
"""
import hashlib
import os
import re
import threading

try:
    from . import names, service
except ImportError:
    import names
    import service


class NotAvailable(Exception):
    """This target (or source) can't take part in a send yet: the API's 400 message."""


class SourceUnavailable(NotAvailable):
    """One copy could not be read from its source node (the node is off, the file is gone).
    Non-blocking: _files skips that game with this reason and carries on with the rest."""


# A source read failing like this means the whole node is off, not just that one file:
# the rest of its copies are skipped at once instead of each waiting out the SSH timeout.
UNREACHABLE = ("ssh: connect to host", "Could not resolve hostname", "Connection refused",
               "Connection timed out", "Operation timed out", "No route to host")


ARCADE = {"mame", "fbneo", "neogeo", "naomi", "naomi2", "atomiswave", "cps1", "cps2", "cps3", "hikaru", "model2", "model3"}


def strategy_for(cfg, node=None):
    """Which strategy a node declares, or None when it can't take games."""
    if node == "lab":
        return "local" if (cfg.get("ROMS_PATH") or "").strip() else None
    if node == "batocera":
        return "batocera"
    if (cfg.get("PS2_HDD_BYTES") or "").strip():
        return "hdd"
    if (cfg.get("SD_LABEL") or "").strip() and (cfg.get("SD_ROMS_DIR") or "").strip():
        # a GDEMU card is numbered slots (01 = the menu), not a folder of games
        return "gdemu" if (cfg.get("SD_LAYOUT") or "").strip().lower() == "gdemu" else "sd"
    if (cfg.get("FTP_PATH") or "").strip():
        return "ftp"
    # the node's dir holds scripts/netboot.py (discover_nodes tags it) and its .env the board's address
    if cfg.get("_netboot") and (cfg.get("HOST_IP") or "").strip():
        return "netboot"
    return None


def _ours(f):
    """A copy WE made (a cpc translation or mod), as opposed to someone else's release.

    It matters for sending: a third-party ROM is immutable, so a target that has it needs
    nothing. Ours carries the same catalogue name from one build to the next while its BYTES
    change every time -- so "the target already has it" is never a reason to skip it."""
    return any((v.get("author") or "").strip().lower() == "cpc" for v in (f.get("variants") or []))


GAME_TOKEN = "<game>"        # in SD_SEND_DIRS: one folder per base game, e.g. Mods/<game>
_UNSAFE_NAME = re.compile(r'[/\\:*?"<>|]')


def _safe_name(text):
    """A title as a folder name a cart's file browser can hold (no path characters)."""
    return _UNSAFE_NAME.sub("-", text).strip().rstrip(".") or "Unnamed"


RANGE_TOKEN = "<range>"      # in SD_SEND_DIRS: split games into A-C / D-F ... folders


def pick_range(name, ranges):
    """Which of a card's letter-range folders a name belongs in ("Sonic..." -> "R-S").

    ranges are the folder names themselves, in order, each "<first>-<last>" or a single
    letter; "0-9-D" means digits through D. The last range takes anything after it, the
    first takes anything before, so a name can never fall outside the card's layout.
    """
    if not ranges:
        return ""
    ch = (name or "").strip()[:1].upper()
    ch = ch if ch.isalpha() else "0"
    for r in ranges:
        parts = r.split("-")
        lo, hi = parts[0][:1].upper(), parts[-1][:1].upper()
        lo = lo if lo.isalpha() else "0"
        hi = hi if hi.isalpha() else "0"
        if lo <= ch <= hi:
            return r
    return ranges[-1] if ch > "A" else ranges[0]


def kind_sub(sub, copy, ranges=None):
    """A kind's sub-folder for one copy, tokens filled in: "Mods/Sonic The Hedgehog", "R-S".

    A cart menu indexes one directory at a time -- the EverDrive-MD OS tops out near 200
    files, and past that the browser garbles and sorts at random -- so games split into
    letter-range folders and mods go in a folder per base game instead of all beside the
    games they patch.
    """
    if GAME_TOKEN in sub:
        sub = sub.replace(GAME_TOKEN, _safe_name(copy.get("title") or copy.get("game") or ""))
    if RANGE_TOKEN in sub:
        sub = sub.replace(RANGE_TOKEN, pick_range(copy.get("name") or copy.get("title") or "", ranges or []))
    return sub.strip("/")


def variant_file_name(copy, per_game_folder=False):
    """What a mod is CALLED on a card: "<game> [<mod> by <author> v<version>]".

    The only thing dropped is the REGION, which is what split a game's mods apart on the
    card -- one hack of Sonic 1 was filed "(USA, Europe)" while the rest said "(Japan, USA,
    Europe)", so they sorted nowhere near each other. Nothing else is touched: the mod's
    name is whatever the file says, word for word, capitals and all. It is not ours to
    rewrite, so "Michael-Jackson-Moonwalker-Thriller-Hack" stays exactly that.

    "by <author>" travels with it, because that is what tells a later send this copy is ours
    and a rebuild REPLACES it (_ours) -- and it is how homebrew names its builds, so the Lab
    file and the card copy read as the same thing.
    -> None when the copy is not a mod at all.
    """
    v = copy.get("variant") or {}
    name = (v.get("name") or "").strip()
    if not name:
        return None
    author = (v.get("author") or "").strip()
    if author and ("by " + author).lower() not in name.lower():
        name += " by " + author
    version = (v.get("version") or "").strip()
    if version and not name.lower().endswith(version.lower()):
        name += " v" + version.lstrip("vV")
    name = _safe_name(name)
    title = (copy.get("title") or "").strip()
    # A hack distributed under a bare file name carries the game in that name ("Streets of
    # Rage 2 - Looney Tunes Edition"), so "<game> [<mod>]" would say the game twice. Only a
    # DASHED whole-title prefix comes off, which is the file-name idiom: a pun keeps its
    # words ("Sonic & Knuckles + Sonic 3", "Super Mario 46", "Tokyo BS Guide").
    if title and name.lower().startswith(title.lower() + " - "):
        rest = name[len(title) + 3:].strip()
        if rest and rest[0].isalnum():
            name = rest
    if per_game_folder or not title:
        return "[%s]" % name if per_game_folder else name
    return "%s [%s]" % (_safe_name(title), name)


def kind_sub(sub, copy, ranges=None):
    """A kind's sub-folder for one copy, tokens filled in: "Mods/Sonic The Hedgehog", "R-S".

    A cart menu indexes one directory at a time -- the EverDrive-MD OS tops out near 200
    files, and past that the browser garbles and sorts at random -- so games split into
    letter-range folders and mods go in a folder per base game instead of all beside the
    games they patch.
    """
    if GAME_TOKEN in sub:
        sub = sub.replace(GAME_TOKEN, _safe_name(copy.get("title") or copy.get("game") or ""))
    if RANGE_TOKEN in sub:
        sub = sub.replace(RANGE_TOKEN, pick_range(copy.get("name") or copy.get("title") or "", ranges or []))
    return sub.strip("/")


def card_target(path, card, peers):
    """What a delete must actually remove on a node, given a catalogue copy's stored path.

    A copy on a card is stored with the CARD LABEL in front ("SAROO/<game>/<game>.cue"),
    because one node can own several cards. That label is not a folder on the card -- the
    node's write base already points inside it -- so it comes off first. With it in the
    path the target did not exist, and `rm -rf` on a missing path exits 0: the delete
    looked like it worked while the file stayed put and the next scan brought it back.

    A disc is a folder of tracks, so when no OTHER copy on the same card lives in the disc's
    own folder, that folder is the target: deleting only the .cue would leave the bins. Only
    a disc descriptor takes its folder, and only its OWN folder (the one it sits in): a ROM in
    a kind folder (Tools/, Mods/) is just the file -- taking the top folder deleted every
    other tool with it.

    path/card come from the copy; peers are the node's other copies (each {path, card}).
    -> the path to remove, relative to the node's ROM base.
    """
    card = (card or "").strip()
    if card and path.split("/")[0] == card:
        path = path[len(card) + 1:]
        peers = [dict(f, path=f["path"][len(card) + 1:]) for f in peers
                 if (f.get("card") or "").strip() == card and f["path"].startswith(card + "/")]
    else:
        peers = [f for f in peers if (f.get("card") or "").strip() == card]
    if "/" not in path or not path.lower().endswith(MULTI_FILE):
        return path
    folder = path.rsplit("/", 1)[0]
    others = [f for f in peers if f["path"] != path and f["path"].startswith(folder + "/")]
    return path if others else folder


def plan(root, system, target, sources, files=None, all_missing=False):
    """-> {"copies": [{game, name, source: {node, path}}], "skipped": [{game, why}]}.

    files = [{node, path}] picked copies (the drawer), or all_missing = every copy the target
    lacks. sources = node ids allowed as sources, in preference order."""
    view = service.system_view(root, system)
    copies, skipped = [], []
    rank = {n: i for i, n in enumerate(sources)}
    wanted = {(f["node"], f["path"]) for f in files or []}
    for g in view["games"]:
        present = [f for f in g["files"] if f["status"] == "present"]
        on_target = {(f["variant"], names.disc(f["tags"])) for f in present if f["node"] == target}
        by_variant = {}
        for f in present:
            if f["node"] == target or f["node"] not in rank:
                continue
            if not all_missing and (f["node"], f["path"]) not in wanted:
                continue
            by_variant.setdefault((f["variant"], names.disc(f["tags"])), []).append(f)
        for variant, candidates in sorted(by_variant.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
            best = min(candidates, key=lambda f: (rank[f["node"]], f["path"]))
            replace = variant in on_target
            if replace and not _ours(best):
                skipped.append({"game": g["title"], "why": "already on %s" % target})
                continue
            # Mod-ness belongs to the file (its [bracket] variant), while a kind like "tool"
            # belongs to the game. A copy with a variant is a mod copy, so it is filed with
            # the mods even though its game is the plain retail game.
            # ("game" is what the view calls a game with no kind of its own, so it is not a
            # kind to route by -- reading it as one filed every mod among the games.)
            own_kind = g.get("kind") if g.get("kind") not in (None, "", "game") else None
            kind = own_kind or ("mod" if best.get("variants") else "game")
            copies.append({"game": g["key"], "name": names.canonical_name(g["title"], best),
                           "kind": kind, "replace": replace,
                           # a card's layout needs the base game and the mod this copy is
                           "title": g["title"], "variant": (best.get("variants") or [{}])[0],
                           "source": {"node": best["node"], "path": best["path"], "inner": best.get("inner")}})
    return {"copies": copies, "skipped": skipped}


def _hdd(p, ctx):
    """The PS2 drive: one Terminal command, or, with ctx["run"] (the drive on the Pi hub, where
    Pluto has sudo), that same command run here with its output streamed. Each copy is
    `--game NAME SOURCE`; a source is a local path, or node:/path read over SSH.
    A copy whose source can't be reached from here (an SD card) is skipped, not fatal."""
    args, count = ["install"], 0
    for c in p["copies"]:
        src = ctx["locate"](c["source"])
        if src is None:
            p["skipped"].append({"game": c["name"], "why": "%s's copy can't be read from here yet" % c["source"]["node"]})
            continue
        args += ["--game", c["name"], src]
        count += 1
    if not count:
        return _nothing(ctx)
    if ctx.get("run"):
        rc, lines = ctx["run"](args)
        if rc != 0:
            why = [l.strip() for l in lines if l.strip().startswith(("FAILED", "ps2hdd"))] or lines[-1:]
            raise NotAvailable("the PS2 drive install failed: %s" % (why[-1] if why else "no output"))
        return {"status": "done", "count": count, "lines": lines}
    return {"status": "command", "command": ctx["command"](args), "count": count}


def _nothing(ctx):
    """Everything is already there: a send is idempotent, so that's a success, not an error."""
    line = "%s already has everything: nothing to copy" % ctx["target"]
    if ctx.get("emit"):
        ctx["emit"](line)
    return {"status": "done", "count": 0, "lines": [line]}


MULTI_FILE = (".cue", ".gdi", ".m3u", ".ccd", ".mds")
# Only .zip can be opened here (stdlib). A card target unpacks the ROM out of the archive, so
# any other archive would be copied in VERBATIM -- and a console that indexes its game folder
# then chokes on a file it cannot read: a .7z dropped in SAROO/ISO stopped the cart booting.
OPAQUE_ARCHIVES = (".7z", ".rar", ".gz", ".xz", ".tar")
DISC_FOLDER = (".gdi", ".cue")      # the multi-file formats a send can carry: descriptor + listed tracks


def disc_tracks(descriptor_text, ext):
    """File names a .gdi / .cue descriptor points at, in order, without duplicates.
    .gdi: first line = track count, then "<n> <lba> <type> <sector> <file> <offset>" where the
    file name may be quoted (spaces). .cue: FILE "<name>" <type> lines."""
    names = []
    if ext.lower() == ".gdi":
        for line in descriptor_text.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            quoted = re.search(r'"([^"]+)"', line)
            parts = line.split()
            name = quoted.group(1) if quoted else (parts[4] if len(parts) >= 5 else None)
            if name and name not in names:
                names.append(name)
    elif ext.lower() == ".cue":
        for m in re.finditer(r'^\s*FILE\s+"?([^"\n]+?)"?\s+\S+\s*$', descriptor_text, re.M | re.I):
            if m.group(1) not in names:
                names.append(m.group(1))
    return names


NINTENDO_GC_IMAGES = (".iso", ".gcm", ".ciso", ".cso")


def disc_id(read, src):
    """The 6-character game ID in a GameCube/Wii disc image's header (bytes 0-5), or None.
    read(src, offset, length) is the same reader the gdemu send uses (a local path or node:/path)."""
    try:
        raw = read(src, 0, 6)
    except Exception:
        return None
    text = raw.decode("ascii", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    return text if re.match(r"^[A-Z0-9]{6}$", text) else None


ID_TOKEN = "@ID@"        # a Wii name whose game ID is only known once the image is converted


def nintendo_copy(system, c, ext, src=None, read=None):
    """SD_LAYOUT=nintendo, a Wii/GameCube drive: -> (copy, ext, why-skipped or None).

    GameCube (Nintendont): games/<name>/game.iso, one folder per game; a CISO image keeps the
    name the drive's own ones wear, game.cso, and a .gcm is just an .iso renamed. The folder
    name is free, so it is the canonical game name, which is what the scan reads the title from.
    An .rvz (Dolphin's compressed image, which no loader reads) is converted to an ISO on the way.
    Wii (WBFS): wbfs/<Title> [ID6]/<ID6>.wbfs, the disc's 6-character ID in the folder and the file
    name. A plain .iso has its ID read from the header now; an .rvz or an unpacked archive only has
    one once converted, so its name carries ID_TOKEN until then (the strategy fills it in).
    Anything else the loaders cannot read is skipped with the reason."""
    e = ext.lower()
    if system == "gamecube":
        if e in OPAQUE_ARCHIVES:
            return c, ext, "%s can't be unpacked to a single image here (more than one file, or not on the lab)" % ext
        if e == ".rvz":
            return dict(c, name=c["name"] + "/game", convert="rvz"), ".iso", None
        if e not in NINTENDO_GC_IMAGES:
            return c, ext, "%s is not an image Nintendont reads: it has to be converted to .iso first" % ext
        return dict(c, name=c["name"] + "/game"), (".cso" if e in (".ciso", ".cso") else ".iso"), None
    if system == "wii":
        title = _safe_name(c.get("title") or c["name"])
        if e == ".rvz" or (e == ".iso" and (src or "").lower().endswith((".zip", ".7z"))):
            return dict(c, name="%s [%s]/%s" % (title, ID_TOKEN, ID_TOKEN), convert="wbfs",
                        from_rvz=(e == ".rvz")), ".wbfs", None
        if e != ".iso":
            return c, ext, "%s has to be converted to .iso first" % ext
        gid = disc_id(read, src) if (read and src) else None
        if not gid:
            return c, ext, "no game ID in the disc header (not a Wii disc)"
        # wbfs/<Title> [ID6]/<ID6>.wbfs: the ID in the folder and the file name is what the loader reads
        return dict(c, name="%s [%s]/%s" % (title, gid, gid), convert="wbfs"), ".wbfs", None
    return c, ext, "this drive only takes Wii and GameCube games"


def _files(p, ctx):
    """File-per-game targets (local, batocera, sd, ftp): copy each source to <dest>/<name><ext>,
    or <dest>/<sub>/<name><ext> when ctx["kind_dirs"] gives the game's kind a folder.
    ctx["card"] does the I/O (mount, exists, put, finish = release + rescan); ctx["unpack"]
    = write the ROM inside a .zip (cards) instead of the archive."""
    card, lines, copied = ctx["card"], [], 0
    kind_dirs = ctx.get("kind_dirs") or {}
    todo = []
    for c in p["copies"]:
        src = ctx["locate"](c["source"])
        ext = ctx["rom_ext"](c["source"]) if ctx.get("unpack") else "." + c["source"]["path"].rsplit(".", 1)[-1]
        if ctx.get("system") in ARCADE:
            c = dict(c, name=c["source"]["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0])
        if ctx.get("layout") == "nintendo":
            c, ext, why = nintendo_copy(ctx.get("system"), c, ext, src, ctx.get("read_src"))
            if why:
                p["skipped"].append({"game": c["name"], "why": why})
                continue
        # a kind with its own folder on the target (a card's Tools/, Mods/<game>/, A-C/)
        sub = kind_dirs.get(c.get("kind") or "game")
        if sub:
            sub = kind_sub(sub, c, ctx.get("ranges"))
            raw = kind_dirs.get(c.get("kind") or "game") or ""
            own = None if raw == RANGE_TOKEN else variant_file_name(c, GAME_TOKEN in raw)
            c = dict(c, name=sub + "/" + (own or c["name"]))
        if src is None:
            p["skipped"].append({"game": c["name"], "why": "%s's copy can't be read from here yet" % c["source"]["node"]})
        elif ctx.get("unpack") and ext.lower() in OPAQUE_ARCHIVES:
            p["skipped"].append({"game": c["name"],
                                 "why": "%s can't be unpacked here, and the console can't read an archive" % ext})
        elif ext.lower() in MULTI_FILE and not (ext.lower() in DISC_FOLDER and ctx.get("members")):
            p["skipped"].append({"game": c["name"], "why": "%s disc images can't be sent yet" % ext})
        else:
            todo.append((c, src, ext))
    if not todo:
        return _nothing(ctx)
    card["mount"]()
    down = {}                                   # source node -> why it can't be reached
    try:
        for c, src, ext in todo:
            node = c["source"]["node"]
            if node in down:
                p["skipped"].append({"game": c["name"], "why": down[node]})
                continue
            try:
                copied += _copy_one(c, src, ext, card, ctx, p, lines)
            except SourceUnavailable as e:
                p["skipped"].append({"game": c["name"], "why": str(e)})
                if any(u in str(e) for u in UNREACHABLE):
                    down[node] = "%s is off or unreachable" % node
                    (ctx.get("emit") or lines.append)("%s is unreachable: skipping its games" % node)
    finally:
        for line in card["finish"]():
            (ctx.get("emit") or lines.append)(line)
    (ctx.get("emit") or lines.append)("copied %d game%s" % (copied, "" if copied == 1 else "s"))
    return {"status": "done", "count": copied, "lines": lines}


def _copy_one(c, src, ext, card, ctx, p, lines):
    """Write one planned copy to the target -> 1 if written, 0 if it was already there."""
    verb = "replacing" if c.get("replace") else "copying"
    done = "replaced" if c.get("replace") else "copied"
    if ext.lower() in DISC_FOLDER:
        # a disc: its own folder, descriptor renamed to the game, tracks keep their names
        name = c["name"]
        if card["exists"](name) and not c.get("replace"):
            p["skipped"].append({"game": c["name"], "why": "already there as " + name + "/"})
            return 0
        members = ctx["members"](src, ext)
        (ctx.get("emit") or lines.append)("%s %s/ (%d files)" % (verb, name, len(members)))
        for member, filename, is_descriptor in members:
            card["put"](member, name + "/" + (name + ext if is_descriptor else filename))
        lines.append("%s %s/" % (done, name))
        return 1
    name = c["name"] + ext
    if card["exists"](name) and not c.get("replace"):
        p["skipped"].append({"game": c["name"], "why": "already there as " + name})
        return 0
    shown = name.split(" [" + ID_TOKEN)[0] if ID_TOKEN in name else name   # the ID is not known yet: the title alone
    (ctx.get("emit") or lines.append)("%s %s" % (verb, shown))
    if c.get("convert") == "wbfs":
        # an ISO (or an .rvz, converted first) written as WBFS, split at 4 GB, on the target;
        # False = the card already holds that game, which only the converted image's ID tells
        wrote = card["put_wbfs"](src, name, c.get("from_rvz"), c.get("replace"))
        if wrote is False:
            p["skipped"].append({"game": c["name"], "why": "already on the card"})
            return 0
        if isinstance(wrote, str):
            name = wrote                        # the real name, ID filled in
    elif c.get("convert") == "rvz":
        card["put_rvz"](src, name)          # an .rvz converted to the ISO the loader reads
    else:
        card["put"](src, name)
    lines.append("%s %s" % (done, name))
    return 1


# ---------------------------------------------------------------------------------------------
# GDEMU: a card of numbered slots. 01 is openMenu (its own disc image); a game is one slot,
# NN/disc.gdi + trackNN.<ext> (or NN/disc.cdi) + name.txt + serial.txt. openMenu only lists what
# OPENMENU.INI inside 01's image says, so a send also rewrites that list -- the same entries
# GDMENUCardManager writes (FillListText), in place in the space the file already has.
# ---------------------------------------------------------------------------------------------
GDEMU_MENU = "01"
GDEMU_MAX_SLOT = 99
# One GDEMU send at a time: each rewrites openMenu's whole list, so two at once (a send per game)
# each wrote the list as THEY saw the card and the last to finish dropped the other's game.
_GDEMU_LOCK = threading.Lock()


def ipbin_fields(ip):
    """openMenu's per-game fields from a Dreamcast IP.BIN (the 0x100-byte meta block), read the
    way GDMENUCardManager reads them: disc "1/1" unless the header numbers it, vga = the 6th
    peripherals character is '1', product = the serial without dashes, up to its first space."""
    if ip[:16] != b"SEGA SEGAKATANA ":
        raise ValueError("not a Dreamcast IP.BIN")
    # a field ends at its first NUL (DreamShell pads its serial with one): a NUL left in the text
    # ends OPENMENU.INI for openMenu's reader, and every entry after it vanishes from the menu
    txt = lambda a, n: ip[a:a + n].decode("ascii", "replace").split("\x00")[0].strip()
    no, total = ip[0x2B:0x2C], ip[0x2D:0x2E]
    disc = "1/1" if b" " in (no, total) else "%s/%s" % (no.decode("ascii", "replace"), total.decode("ascii", "replace"))
    serial = txt(0x40, 10)
    return {"name": txt(0x80, 128), "disc": disc, "vga": "1" if ip[0x38 + 5:0x38 + 6] == b"1" else "0",
            "region": txt(0x30, 8), "version": txt(0x4A, 6), "date": txt(0x50, 8),
            "serial": serial, "product": serial.replace("-", "").split(" ")[0]}


INI_KEYS = ("name", "disc", "vga", "region", "version", "date", "product")


def parse_openmenu_ini(text):
    """OPENMENU.INI -> {slot number: {field: value}}."""
    items = {}
    for line in text.splitlines():
        m = re.match(r"^(\d+)\.(\w+)=(.*)$", line.strip())
        if m:
            items.setdefault(int(m.group(1)), {})[m.group(2)] = m.group(3)
    return items


def openmenu_ini(items):
    """{slot: fields} -> OPENMENU.INI text, Card Manager's layout (LF, a blank line per item)."""
    out = ["[OPENMENU]", "num_items=%d" % len(items), "", "[ITEMS]"]
    for n in sorted(items):
        for k in INI_KEYS:
            out.append("%02d.%s=%s" % (n, k, items[n].get(k, "")))
        out.append("")
    return "\n".join(out) + "\n"


def gdemu_gdi(text, tracks):
    """Rewrite a .gdi for a GDEMU slot: its track files renamed trackNN.<ext> (no quotes, no
    spaces, which GDEMU's parser does not take). tracks = disc_tracks(text) order ->
    (new descriptor text, {old name: new name})."""
    rename = {t: "track%02d%s" % (i + 1, ("." + t.rsplit(".", 1)[-1].lower()) if "." in t else "")
              for i, t in enumerate(tracks)}
    lines = text.splitlines()
    out = [lines[0].strip()]
    for line in lines[1:]:
        if not line.strip():
            continue
        quoted = re.search(r'"([^"]+)"', line)
        parts = line.split()
        name = quoted.group(1) if quoted else parts[4]
        head = line[:quoted.start()].split() if quoted else parts[:4]
        tail = line[quoted.end():].split() if quoted else parts[5:]
        out.append(" ".join(head + [rename[name]] + tail))
    return "\r\n".join(out) + "\r\n", rename


def gdi_ipbin_track(text):
    """(track file, sector size) holding a GDI's IP.BIN: the first data track (type 4) of the
    high-density area (LBA >= 45000)."""
    for line in text.splitlines()[1:]:
        quoted = re.search(r'"([^"]+)"', line)
        parts = line.split()
        if len(parts) >= 5 and parts[2] == "4" and int(parts[1]) >= 45000:
            return (quoted.group(1) if quoted else parts[4]), int(parts[3])
    raise ValueError("no high-density data track in the .gdi")


def _iso_dir(read_lba, lba, length):
    """ISO9660 directory records: [(name, lba, length, is_dir, dir lba, offset in that dir)]."""
    out, data = [], b"".join(read_lba(lba + i) for i in range((length + 2047) // 2048))
    p = 0
    while p < len(data):
        n = data[p]
        if n == 0:
            p = (p // 2048 + 1) * 2048
            continue
        rec = data[p:p + n]
        name = rec[33:33 + rec[32]]
        if name not in (b"\0", b"\1"):
            out.append((name.decode("ascii", "replace").split(";")[0], int.from_bytes(rec[2:6], "little"),
                        int.from_bytes(rec[10:14], "little"), bool(rec[25] & 2), lba + p // 2048, p % 2048))
        p += n
    return out


def menu_ini_location(gdi_text, read_track):
    """Where OPENMENU.INI sits in a GDEMU menu image.

    gdi_text = 01's disc.gdi; read_track(file, offset, length) -> bytes from that track file.
    -> {file, offset, length, room, record: (file, offset), last, end: (file, offset, lba)} -- the
    INI's bytes, how many it may grow to without touching the next file on the disc, its directory
    record, whether it is the last file on the disc (then it may grow where it is), and the first
    sector after every file (where a list that outgrew its room goes: write_openmenu_ini)."""
    tracks = []
    for line in gdi_text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 5 and parts[2] == "4":
            tracks.append((int(parts[1]), parts[4]))
    tracks.sort()

    def where(lba):
        start, f = max(t for t in tracks if t[0] <= lba)
        return f, (lba - start) * 2048

    def read_lba(lba):
        f, off = where(lba)
        return read_track(f, off, 2048)
    hd = min(t[0] for t in tracks if t[0] >= 45000)
    pvd = read_lba(hd + 16)
    if pvd[1:6] != b"CD001":
        raise ValueError("01 is not an ISO9660 menu disc")
    root = pvd[156:190]
    entries, todo = [], [(int.from_bytes(root[2:6], "little"), int.from_bytes(root[10:14], "little"))]
    while todo:
        for e in _iso_dir(read_lba, *todo.pop()):
            entries.append(e)
            if e[3]:
                todo.append((e[1], e[2]))
    ini = [e for e in entries if e[0].upper() == "OPENMENU.INI"]
    if not ini:
        raise ValueError("01 has no OPENMENU.INI: is it openMenu?")
    _, lba, length, _, dlba, doff = ini[0]
    later = [e[1] for e in entries if e[1] > lba]
    after = later + [lba + (length + 2047) // 2048]
    f, off = where(lba)
    rf, roff = where(dlba)
    root_lba, root_len = int.from_bytes(root[2:6], "little"), int.from_bytes(root[10:14], "little")
    end = max([root_lba + (root_len + 2047) // 2048] + [e[1] + (e[2] + 2047) // 2048 for e in entries])
    ef, eoff = where(end)
    return {"file": f, "offset": off, "length": length, "room": (min(after) - lba) * 2048,
            "record": (rf, roff + doff), "last": not later, "end": (ef, eoff, end)}


def write_openmenu_ini(card, loc, ini):
    """Write openMenu's list (OPENMENU.INI's new bytes) into 01's image; loc = menu_ini_location's
    answer. While it fits the room it has, in place. Past that it no longer needs another tool to
    rebuild the menu: the last file on the disc grows where it is, and any other moves to the
    first sector after every file (the track file gets longer), its directory record repointed
    after the bytes are on the card. Read back from the card either way."""
    name = GDEMU_MENU + "/" + loc["file"]
    rf, roff = loc["record"]
    size = len(ini).to_bytes(4, "little") + len(ini).to_bytes(4, "big")
    if len(ini) <= loc["room"]:
        # the INI's bytes (zero-filled to the old length), then its directory record's size
        card["patch"](name, loc["offset"], ini + bytes(max(0, loc["length"] - len(ini))))
        card["patch"](GDEMU_MENU + "/" + rf, roff + 10, size)
        at = (name, loc["offset"])
    else:
        data = ini + bytes(-len(ini) % 2048)          # whole sectors
        if loc["last"]:
            at = (name, loc["offset"])
            card["patch"](at[0], at[1], data)
            card["patch"](GDEMU_MENU + "/" + rf, roff + 10, size)
        else:
            ef, eoff, lba = loc["end"]
            at = (GDEMU_MENU + "/" + ef, eoff)
            card["patch"](at[0], at[1], data)
            card["patch"](GDEMU_MENU + "/" + rf, roff + 2,
                          lba.to_bytes(4, "little") + lba.to_bytes(4, "big") + size)
    if card["read"](at[0], at[1], len(ini)) != ini:
        raise NotAvailable("openMenu's list did not read back as written: the card may be failing")


def card_slot_fields(read, exists, slot):
    """openMenu fields for a slot already on the card, from its own disc header: disc.gdi's
    high-density data track, or the IP.BIN signature inside disc.cdi. read(name, offset, length),
    exists(name) -- reading a file that is not on the card is an error, not an empty answer."""
    d = "%02d/" % slot
    name = read(d + "name.txt", 0, 512).decode("utf-8", "replace").strip() if exists(d + "name.txt") else ""
    if exists(d + "disc.gdi"):
        gdi = read(d + "disc.gdi", 0, 64 * 1024)
        track, sector = gdi_ipbin_track(gdi.decode("ascii", "replace"))
        ip = read(d + track, 16 if sector == 2352 else 0, 0x100)
    else:
        ip, off, sig = b"", 0, b"SEGA SEGAKATANA "
        while not ip:
            chunk = read(d + "disc.cdi", off, 4 << 20)
            if not chunk:
                raise NotAvailable("slot %02d has no disc.gdi and no Dreamcast header in disc.cdi" % slot)
            i = chunk.find(sig)
            ip = read(d + "disc.cdi", off + i, 0x100) if i >= 0 else b""
            off += len(chunk) - len(sig)
    return dict(ipbin_fields(ip), name=name or ipbin_fields(ip)["name"])


def _gdemu(p, ctx):
    """GDEMU card: each copy into the next slot after the highest, then openMenu's list rebuilt
    from the slots on the card. ctx["card"] adds read / patch / put_bytes to the usual words;
    ctx["read_src"](src, offset, length) reads a source file (its IP.BIN)."""
    card, lines, copied = ctx["card"], [], 0
    emit = ctx.get("emit") or lines.append
    if not p["copies"]:
        return _nothing(ctx)
    if not _GDEMU_LOCK.acquire(blocking=False):
        emit("another send to the GDEMU card is running: waiting for it to finish")
        _GDEMU_LOCK.acquire()
    try:
        return _gdemu_locked(p, ctx, card, lines, emit)
    finally:
        _GDEMU_LOCK.release()


def _gdemu_locked(p, ctx, card, lines, emit):
    copied = 0
    card["mount"]()
    try:
        slots = sorted({int(f.split("/")[0]) for f in card["files"]() if re.match(r"^\d\d/", f)})
        if GDEMU_MENU not in ["%02d" % s for s in slots]:
            raise NotAvailable("the card has no slot 01 (openMenu): set it up with GDMENUCardManager first")
        gaps = [n for n in range(1, max(slots) + 1) if n not in slots]
        if gaps:
            raise NotAvailable("slot %02d is missing, and GDEMU needs them in a row: renumber the card "
                               "with GDMENUCardManager first" % gaps[0])
        gdi01 = card["read"](GDEMU_MENU + "/disc.gdi", 0, 64 * 1024).decode("ascii", "replace")
        loc = menu_ini_location(gdi01, lambda f, o, n: card["read"](GDEMU_MENU + "/" + f, o, n))
        items = parse_openmenu_ini(card["read"](GDEMU_MENU + "/" + loc["file"], loc["offset"], loc["length"])
                                   .decode("latin-1"))
        # each slot's text name (name.txt, else openMenu's entry): what tells two copies of one game apart
        have = set(card["files"]())
        slot_names = {s: (card["read"]("%02d/name.txt" % s, 0, 512).decode("utf-8", "replace").strip()
                          if "%02d/name.txt" % s in have else (items.get(s) or {}).get("name", "")) for s in slots}
        dupes = []
        new = {}
        for c in p["copies"]:
            src = ctx["locate"](c["source"])
            if src is None:
                p["skipped"].append({"game": c["name"], "why": "%s's copy can't be read from here yet" % c["source"]["node"]})
                continue
            ext = "." + c["source"]["path"].rsplit(".", 1)[-1].lower()
            if ext not in (".gdi", ".cdi"):
                p["skipped"].append({"game": c["name"], "why": "GDEMU takes .gdi and .cdi, not %s" % ext})
                continue
            same = [s for s in slots if s != int(GDEMU_MENU) and gdemu_same_copy(c["name"], slot_names.get(s, ""))]
            replacing, keep = False, set()
            if same:
                slot = same[-1]                       # the newest of them keeps its number; the others go after the copy
                dupes.extend(s for s in same[:-1] if s not in dupes)
                emit("slot %02d already holds %s: replacing it" % (slot, slot_names[slot]))
                replacing = True                      # cleared below, once the new tracks are known
            else:
                slot = max(slots) + 1
                if slot > GDEMU_MAX_SLOT:
                    raise NotAvailable("the card is full (%d slots)" % GDEMU_MAX_SLOT)
            d = "%02d/" % slot
            emit("copying %s into slot %02d" % (c["name"], slot))
            if ext == ".gdi":
                members = ctx["members"](src, ext)
                text = ctx["read_src"](members[0][0], 0, 64 * 1024).decode("ascii", "replace")
                gdi, rename = gdemu_gdi(text, [m[1] for m in members[1:]])
                ip_file, sector = gdi_ipbin_track(text)
                ip_src = next(m[0] for m in members[1:] if m[1] == ip_file)
                ip = ctx["read_src"](ip_src, 16 if sector == 2352 else 0, 0x100)
                wanted = [(member, d + rename[filename]) for member, filename, _ in members[1:]]
            else:
                ip = ctx["find_ipbin"](src)
                wanted = [(src, d + "disc.cdi")]
            if replacing:
                # a track already on the card whose whole file hashes the same as the new one is left alone;
                # every other file of the slot goes, and what is written is written whole, never patched
                keep = _gdemu_unchanged(card, have, wanted, emit)
                card["clear"](slot, [n.rsplit("/", 1)[-1] for n in keep]) if keep else card["clear"](slot)
            for member, name in wanted:
                if name not in keep:
                    card["put"](member, name)
            if ext == ".gdi":
                card["put_bytes"](gdi.encode("ascii"), d + "disc.gdi")
            fields = ipbin_fields(ip)
            card["put_bytes"](c["name"].encode("utf-8"), d + "name.txt")
            card["put_bytes"](fields["serial"].encode("ascii"), d + "serial.txt")
            new[slot] = dict(fields, name=c["name"])
            slot_names[slot] = c["name"]
            if slot not in slots:
                slots.append(slot)
            copied += 1
            lines.append("copied %s into slot %02d" % (c["name"], slot))
        if new:
            # the list as the card is NOW: re-read it right before writing, keep entries for slots
            # that still exist, add the new ones, and read the header of any slot on the card the
            # list is missing (one written by another tool, or lost to an older send)
            items = parse_openmenu_ini(card["read"](GDEMU_MENU + "/" + loc["file"], loc["offset"], loc["length"])
                                       .decode("latin-1"))
            for s in slots:
                if s not in items and s not in new:
                    new[s] = card_slot_fields(card["read"], card["exists"], s)
                    emit("slot %02d was missing from openMenu's list: added from its disc header" % s)
            ini = openmenu_ini({s: new.get(s) or items[s] for s in slots}).encode("latin-1", "replace")
            write_openmenu_ini(card, loc, ini)
            emit("openMenu list rebuilt: %d items" % len(slots))
    finally:
        for line in card["finish"]():
            emit(line)
    if dupes:                                         # older slots of a copy just sent: deleted, the rest renumbered, the list rebuilt
        emit("deleting %d older cop%s of what was sent: slot%s %s" % (len(dupes), "y" if len(dupes) == 1 else "ies",
                                                                     "" if len(dupes) == 1 else "s", ", ".join("%02d" % s for s in dupes)))
        for line in _gdemu_drop(card, dupes):
            emit(line)
    emit("copied %d game%s" % (copied, "" if copied == 1 else "s"))
    return {"status": "done", "count": copied, "lines": lines}


def _md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _gdemu_unchanged(card, have, wanted, emit):
    """Of the files a send is about to write into a slot that already holds the game: the names
    whose copy on the card is byte-for-byte the new one (same size, same whole-file md5), which
    need not cross the network again. Only a source on this machine is compared; any doubt
    (no md5 word on the card, a name that is not there, a size that differs, an md5 that cannot
    be read) leaves the file to be written whole like any other."""
    if "md5" not in card:
        return set()
    same = set()
    for src, name in wanted:
        if name not in have or not os.path.isfile(src):
            continue
        size = os.path.getsize(src)
        try:
            on_card = card["md5"](name, size)
        except NotAvailable:
            on_card = None
        if on_card and on_card == _md5_file(src):
            emit("  %s is already on the card, unchanged: not sent again" % name.rsplit("/", 1)[-1])
            same.add(name)
    return same


def _gdemu_drop(card, slots):
    """Delete slots and close the gaps, with the card already held (the send's lock): Repair's steps on its own words."""
    out = []
    _repair_locked(card, out.append, slots)
    return out


def gdemu_busy():
    """True while a send or a Repair holds the GDEMU card."""
    return _GDEMU_LOCK.locked()


def gdemu_same_copy(a, b):
    """Whether two GDEMU slot names (name.txt) are the same copy. The disc serial cannot say: a mod or a translation carries
    the original game's product number. The same text is the same copy; so is the same base title with the same variant
    (mod or translation name, author) whatever its version tag, so a v2 replaces its v1."""
    if not a or not b:
        return False
    if a.strip().lower() == b.strip().lower():
        return True
    pa, pb = names.parse(a.strip() + ".gdi"), names.parse(b.strip() + ".gdi")
    va, vb = pa.get("variants") or [], pb.get("variants") or []
    if not va or not vb:
        return False                                  # an original game is matched by its exact text only
    key = lambda p, v: (names.key(p.get("title") or ""), [((x.get("name") or "").strip().lower(),
                                                            (x.get("author") or "").strip().lower()) for x in v])
    return key(pa, va) == key(pb, vb)


def gdemu_repair_plan(files, drop=()):
    """What Repair does to a GDEMU card, from its file list ("NN/name" paths): slot folders
    holding no disc.* (a send that died before writing its descriptor) are cleared, and the
    rest renumbered down so the slots run 01, 02, ... with no gap. 01 (openMenu) never moves.
    drop: slots to delete as well (duplicates a send found, a slot the operator deleted); 01 is never dropped.
    -> {"clear": [slot, ...], "moves": [(old, new), ...]} in the order to apply them."""
    slots, complete = set(), set()
    for f in files:
        m = re.match(r"^(\d\d)/(.+)$", f)
        if m:
            slots.add(int(m.group(1)))
            if re.match(r"^disc\.\w+$", m.group(2)):
                complete.add(int(m.group(1)))
    clear = sorted(s for s in slots if (s not in complete or s in set(drop)) and s != int(GDEMU_MENU))
    keep = sorted(s for s in slots if s not in clear)
    moves = [(old, new) for new, old in enumerate(keep, start=1) if old != new]
    return {"clear": clear, "moves": moves}


def gdemu_repair(card, emit, drop=()):
    """Repair a GDEMU card: delete what a Mac left on it, clear half-written slots (and the slots in drop), close the
    gaps, and rebuild openMenu's list from the slots that remain (each slot's own disc header).
    card adds clean_mac(), clear(slot) and move(old, new) to the send's words."""
    with _GDEMU_LOCK:
        return _repair_locked(card, emit, drop)


def _repair_locked(card, emit, drop=()):
    if True:
        card["mount"]()
        try:
            junk = card["clean_mac"]()
            if junk:
                emit("deleted %d macOS file%s: %s" % (len(junk), "" if len(junk) == 1 else "s", ", ".join(junk)))
                card["mount"]()
            files = card["files"]()
            gone = [s for s in drop if not any(f.startswith("%02d/" % s) for f in files)]
            if gone:
                raise NotAvailable("no slot %s on the card" % ", ".join("%02d" % s for s in gone))
            plan = gdemu_repair_plan(files, drop)
            for s in plan["clear"]:
                emit(("slot %02d: deleting it" if s in set(drop) else "slot %02d has no disc.gdi or disc.cdi: deleting it") % s)
                card["clear"](s)
            for old, new in plan["moves"]:
                emit("slot %02d -> %02d" % (old, new))
                card["move"](old, new)
            if plan["clear"] or plan["moves"]:
                card["mount"]()                       # the file list as the card is now
            files = card["files"]()
            slots = sorted({int(f[:2]) for f in files if re.match(r"^\d\d/", f)})
            if "%02d/disc.gdi" % int(GDEMU_MENU) not in files:
                raise NotAvailable("the card has no slot 01 (openMenu): set it up with GDMENUCardManager first")
            gdi01 = card["read"](GDEMU_MENU + "/disc.gdi", 0, 64 * 1024).decode("ascii", "replace")
            loc = menu_ini_location(gdi01, lambda f, o, n: card["read"](GDEMU_MENU + "/" + f, o, n))
            items = parse_openmenu_ini(card["read"](GDEMU_MENU + "/" + loc["file"], loc["offset"], loc["length"])
                                       .decode("latin-1"))
            # 01 keeps its own entry; every game slot is read from its disc, since a renumbered
            # slot's old entry sits under the wrong number
            fields = {s: items[s] if s == int(GDEMU_MENU) and s in items else
                      card_slot_fields(card["read"], card["exists"], s) for s in slots}
            ini = openmenu_ini(fields).encode("latin-1", "replace")
            write_openmenu_ini(card, loc, ini)
            for s in slots[1:]:
                emit("%02d  %s" % (s, fields[s].get("name", "")))
            emit("openMenu list rebuilt: %d items" % len(slots))
        finally:
            for line in card["finish"]():
                emit(line)


def _netboot(p, ctx):
    """A board that holds one game in memory: the send IS the boot. ctx["boot"](source) runs the
    target's netboot.py where the copy is and -> (returncode, lines); its last line says why it
    failed. The script unpacks a .zip/.7z and refuses anything but a .bin."""
    if not p["copies"]:
        return _nothing(ctx)
    if len(p["copies"]) > 1:
        raise NotAvailable("%s runs one game at a time: send a single game" % ctx["target"])
    c = p["copies"][0]
    rc, lines = ctx["boot"](c["source"])
    if rc != 0:
        why = [l.strip()[len("FAILED "):] for l in lines if l.strip().startswith("FAILED ")] or lines[-1:]
        raise NotAvailable("%s did not boot %s: %s" % (ctx["target"], c["name"], why[-1] if why else "no output"))
    return {"status": "done", "count": 1, "lines": lines}


def _not_built(kind):
    def run(p, ctx):
        raise NotAvailable("sending games to %s (%s) is not built yet" % (ctx["target"], kind))
    return run


# ftp joins _files: the API's card for it speaks the same mount/exists/put/finish words
# over FTP that the others speak over SSH, so the copy loop does not change.
STRATEGIES = {"local": _files, "batocera": _files, "sd": _files, "hdd": _hdd, "ftp": _files,
              "gdemu": _gdemu, "netboot": _netboot}
