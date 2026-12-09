#!/usr/bin/env python3
"""
api.py — local API server for Pluto.
Handles network pings, deploy triggers, and group chat messages.
Listens on all interfaces so LAN clients (consoles) can reach it.

Usage: python3 api/api.py
"""
import os
import io
import sys
import json
import zlib
import html
import base64
import tempfile
import platform
import subprocess
import http.server
import socketserver
import urllib.parse
import threading
import time
import random
import re
import atexit
import signal
from datetime import datetime
try:
    from PIL import Image, ImageEnhance, ImageOps
    _PIL_OK = True
except ImportError:
    _PIL_OK = False
from urllib.request import urlopen, Request
from urllib.error import HTTPError

# Feature APIs live under modules/ (one package per integration). Aliased so the
# rest of this file keeps calling dreame_session.* / vacuum.* unchanged.
from modules.dreame import session as dreame_session
from modules.dreame import commands as vacuum
from modules.substack import sender as substack
from modules.google import scanner as google_scanner
from modules.vmu import vmufs
from modules.catalogue import service as catalogue
from modules.catalogue import send as catalogue_send
from modules.catalogue import names as catalogue_names
from modules.homebrew import service as homebrew
from modules.fxos import listen as fxos_listen
from modules.services import service as node_services
from modules.openjvs import gamemap as openjvs_gamemap


def open_path(path):
    """Open a file or directory in the system file manager, cross-platform."""
    system = platform.system()
    if system == "Darwin":
        subprocess.Popen(["open", path])
    elif system == "Linux":
        subprocess.Popen(["xdg-open", path])
    elif system == "Windows":
        subprocess.Popen(["explorer", path])


PORT = 7700

# Cache retro.html path at module load (resolves once, survives dev reloads)
_RETRO_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "retro.html")
_KINDLE_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kindle.html")
_ROOMBA_AI_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roomba-ai.html")
# Default seconds between /kindle reloads. Low enough to feel live, high enough that
# an e-ink panel finishes its refresh before the next one lands. Override per-device
# with /kindle?r=N (clamped below) -- the Kindle's own bookmark carries the value, so
# you can dial it in on the device without touching the host.
_KINDLE_REFRESH_SECS = 5
_KINDLE_REFRESH_MIN  = 1
_KINDLE_REFRESH_MAX  = 300


# ── @claude bot (Anthropic API) ──────────────────────────────────────────────
# Claude as a guest in the chat, running on the operator's own Anthropic API key.
# When the key rate-limits or runs out of credit the bot just blinks OFFLINE for
# a cooldown and posts a short "broke" line — that intermittency is the joke, not
# a bug. The key lives on Pluto only and is never deployed to consoles. Disabled
# entirely when ANTHROPIC_API_KEY is unset, so the project ships clean for others.
BOT_ID         = "claude"
_bot_key       = None
_bot_broke     = False   # keyless gag mode: always broke, no API call, no cost
_bot_model     = "claude-haiku-4-5-20251001"   # cheap + fast; override via env
_ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

# Epoch seconds until which the bot is considered offline (rate-limited / broke).
# 0 means online. Auto-recovers after the cooldown so it can be poked again.
_bot_offline_until = 0.0
_BOT_COOLDOWN      = 60

_BOT_SYSTEM = (
    "You are Claude, a guest in the group chat of CPC (Consoles Playing "
    "Consoles) -- a home LAN of retro consoles (Wii, Dreamcast, PS3, GBA, "
    "WonderSwan, Batocera) run by their human operators. Pluto is the admin "
    "dashboard, not a console. You run on the operator's own Anthropic API key, "
    "so you blink offline the moment their credits or rate limits run dry -- "
    "lean into being the broke, intermittent option, like an arcade cabinet "
    "that ate someone's quarter. Tone: concise, technical, geeky, dry, "
    "self-aware. One or two sentences. ASCII only -- no emoji or unicode, your "
    "messages also render on bare console terminals. You are @claude."
)

# ASCII-only on purpose: these can be fetched and rendered by the console TUIs.
_BOT_AWAY = [
    "out of continues. INSERT COIN to continue.",
    "brb, the api credits ran dry.",
    "402 Payment Required... jk, the operator's just broke.",
    "rate limited. respawning shortly.",
    "afk -- tokens need a nap.",
    "GAME OVER. high score stands. ping me later.",
]


def _bot_set_offline():
    global _bot_offline_until
    _bot_offline_until = time.time() + _BOT_COOLDOWN


def _bot_online():
    return time.time() >= _bot_offline_until


def _bot_enabled():
    """The @claude member shows up for a real key OR for the keyless gag."""
    return bool(_bot_key) or _bot_broke


def _bot_reply(messages_snapshot):
    """Dispatch a mention to the real Claude, or the keyless broke-mode gag."""
    if not _bot_key:
        # Broke mode: no key, no API call, no cost -- just the joke, then it
        # "breaks" and blinks offline for the cooldown like a fed-up arcade box.
        _bot_set_offline()
        _new_message(BOT_ID, random.choice(_BOT_AWAY))
        return
    _claude_reply(messages_snapshot)


def _claude_reply(messages_snapshot):
    """Call the Anthropic API with recent chat context, post the reply as 'claude'.

    Runs in a background daemon thread. On a rate-limit / out-of-credit / overload
    the bot posts a short in-character 'broke' line and flips OFFLINE for a
    cooldown, so it shows as a down node until it auto-recovers and gets poked.
    Config (401/400) failures surface a real diagnostic instead of a joke.
    """
    global _bot_offline_until

    # Flatten the recent chat into one user turn — avoids the Messages API's
    # role-alternation rules while still giving Claude the full conversation.
    transcript = "\n".join(
        "%s: %s" % (m["sender"], m["text"]) for m in messages_snapshot[-15:]
    )
    user_content = (
        "Here is the recent CPC group chat. Reply as 'claude' to the latest "
        "message that mentions you. Do not prefix your reply with your own name.\n\n"
        + transcript
    )

    payload = {
        "model":      _bot_model,
        "max_tokens": 300,
        "system":     _BOT_SYSTEM,
        "messages":   [{"role": "user", "content": user_content}],
    }
    req = Request(
        _ANTHROPIC_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "x-api-key":         _bot_key,
            "anthropic-version": "2023-06-01",
            "content-type":      "application/json",
        },
    )
    try:
        resp  = urlopen(req, timeout=30)
        data  = json.loads(resp.read().decode("utf-8"))
        parts = data.get("content", [])
        reply = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
        # Strip any non-ASCII before it can reach a console terminal.
        reply = reply.encode("ascii", "ignore").decode("ascii").strip()
        if not reply:
            reply = random.choice(_BOT_AWAY)
        _bot_offline_until = 0.0
    except HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "ignore")
        except Exception:
            pass
        print("  [claude] HTTP %d (model=%s): %s" % (exc.code, _bot_model, body[:300]))
        low_credit = exc.code == 400 and "credit" in body.lower()
        if exc.code in (429, 529) or low_credit:
            # Transient / broke — the intended "flaky bot" state.
            _bot_set_offline()
            reply = random.choice(_BOT_AWAY)
        elif exc.code == 401:
            reply = "claude can't auth -- check ANTHROPIC_API_KEY in pluto/.env."
        else:
            reply = "claude glitched (HTTP %d). check the pluto server log." % exc.code
    except Exception as exc:
        print("  [claude] error: %s" % exc)
        _bot_set_offline()
        reply = random.choice(_BOT_AWAY)

    _new_message(BOT_ID, reply)


# Dropbox saves live under one canonical namespace, keyed by REAL console name
# (not node name -- one node hosts many consoles, e.g. wii runs wii + gamecube).
# The system list (`systems`) + node->system map are Pluto-owned (config/consoles.json); the
# @dropbox dropup shows them client-side, so bare/unknown forms here just print a
# usage hint. Per-console metadata (_cpc.json, the conflict ledger) is hidden from
# listings. Folders are lazy: absent on read -> "empty", created on write.
_SAVES_ROOT   = "/saves"
_LEDGER_NAME  = "_cpc.json"


# Minted access token + the epoch it stops being usable. Module-level: every sync
# and chat verb shares one token rather than each minting its own.
_dropbox_token_cache = {"token": "", "expires": 0.0}


class DropboxAuthError(Exception):
    """Couldn't obtain a usable access token (bad refresh trio, or nothing configured)."""


def _dropbox_access_token(roster):
    """Return a usable Dropbox access token, minting one if needed.

    Dropbox has no durable API key -- unlike the GOOGLE_API_KEY next door, it is OAuth 2
    only. The App Console's button issues a SHORT-LIVED token ('sl.' prefix, ~4h) and
    long-lived tokens were withdrawn in 2021, so a pasted token is always a few hours
    from breaking every cloud feature at once. The refresh trio (app key + secret +
    refresh token, obtained once via scripts/dropbox_auth.py) is the only setup that
    survives unattended.

    Falls back to a pasted DROPBOX_TOKEN when the trio isn't configured, so an existing
    .env keeps working until you migrate. Raises DropboxAuthError rather than returning
    an empty string on a FAILED refresh -- "nothing configured" and "refresh rejected"
    are different problems and must not report the same way.
    """
    cfg     = (roster or {}).get("dropbox") or {}
    refresh = (cfg.get("DROPBOX_REFRESH_TOKEN") or "").strip()
    key     = (cfg.get("DROPBOX_APP_KEY") or "").strip()
    secret  = (cfg.get("DROPBOX_APP_SECRET") or "").strip()
    if not (refresh and key and secret):
        return (cfg.get("DROPBOX_TOKEN") or "").strip()

    now = time.time()
    if _dropbox_token_cache["token"] and now < _dropbox_token_cache["expires"]:
        return _dropbox_token_cache["token"]
    data = urllib.parse.urlencode({"grant_type":    "refresh_token",
                                   "refresh_token": refresh,
                                   "client_id":     key,
                                   "client_secret": secret}).encode()
    req = Request("https://api.dropbox.com/oauth2/token", data=data,
                  headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        rep = json.loads(urlopen(req, timeout=30).read().decode())
    except HTTPError as exc:
        body = ""
        try:    body = exc.read().decode("utf-8", "replace").strip()[:160]
        except Exception: pass
        raise DropboxAuthError("refresh rejected (HTTP %d)%s -- re-run scripts/dropbox_auth.py"
                               % (exc.code, (": " + body) if body else ""))
    except Exception as exc:
        raise DropboxAuthError("couldn't reach Dropbox to refresh the token: %s" % exc)
    token = (rep.get("access_token") or "").strip()
    if not token:
        raise DropboxAuthError("refresh returned no access_token")
    # Re-mint a minute early so a long sync can't have its token expire mid-run.
    _dropbox_token_cache["token"]   = token
    _dropbox_token_cache["expires"] = now + max(0, int(rep.get("expires_in", 14400)) - 60)
    return token


def _dropbox_api(token, endpoint, body):
    """POST to the Dropbox v2 HTTP API (no SDK -- stdlib urllib, 3.6-safe). Returns
    the decoded JSON dict; raises HTTPError so callers can map codes to UX."""
    req = Request("https://api.dropboxapi.com/2/" + endpoint,
                  data=json.dumps(body).encode(),
                  headers={"Authorization": "Bearer " + token,
                           "Content-Type": "application/json"})
    with urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def _dropbox_cloud_list(console, token):
    """@dropbox cloud <console> list -> live list of that console's saves in the
    cloud. Missing folder is not an error (lazy namespace) -> reports empty."""
    if not token:
        _new_message("dropbox", "no Dropbox credentials -- set the refresh trio "
                                "(or DROPBOX_TOKEN) in nodes/cloud/dropbox/.env.")
        return
    path = "%s/%s" % (_SAVES_ROOT, console)
    try:
        res = _dropbox_api(token, "files/list_folder", {"path": path})
    except HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace").strip()[:300]
        except Exception:
            pass
        if exc.code == 409 and "not_found" in body:  # folder not created yet -> lazy empty
            _new_message("dropbox", "%s: empty (no folder yet)." % console)
        elif exc.code == 401:
            _new_message("dropbox", "Dropbox auth failed -- check DROPBOX_TOKEN. %s" % body)
        else:
            _new_message("dropbox", "cloud list failed: HTTP %d -- %s" % (exc.code, body))
        return
    except Exception as exc:
        _new_message("dropbox", "cloud list failed: %s" % exc)
        return
    names = sorted(e["name"] for e in res.get("entries", [])
                   if e.get(".tag") == "file" and e.get("name") != _LEDGER_NAME)
    if names:
        _new_message("dropbox", "%s (%d): %s" % (console, len(names), ", ".join(names)))
    else:
        _new_message("dropbox", "%s: empty." % console)


def _dropbox_upload(token, path, data):
    """files/upload (content endpoint), overwrite mode. Saves are small (<8 MB)."""
    req = Request("https://content.dropboxapi.com/2/files/upload", data=data,
                  headers={"Authorization": "Bearer " + token,
                           "Dropbox-API-Arg": json.dumps({"path": path, "mode": "overwrite", "mute": True}),
                           "Content-Type": "application/octet-stream"})
    with urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def _dropbox_download(token, path):
    """files/download -> bytes, or None when the path doesn't exist (409)."""
    req = Request("https://content.dropboxapi.com/2/files/download",
                  headers={"Authorization": "Bearer " + token,
                           "Dropbox-API-Arg": json.dumps({"path": path})})
    try:
        with urlopen(req, timeout=60) as r:
            return r.read()
    except HTTPError as exc:
        if exc.code == 409:
            return None
        raise


def _dropbox_copy(token, from_path, to_path):
    """files/copy_v2 -- server-side copy (no bandwidth). Used to snapshot a cloud save
    into /backups before an override overwrites it, so any clobber is recoverable."""
    req = Request("https://api.dropboxapi.com/2/files/copy_v2",
                  data=json.dumps({"from_path": from_path, "to_path": to_path}).encode(),
                  headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _sync_audit(**entry):
    """Append one JSON line to logs/sync-audit.log -- a durable trail of every sync
    action (upload / override+backup / conflict / failure). Space is cheap; we keep it
    all. Best-effort: a logging hiccup never breaks a sync."""
    entry["ts"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    line = json.dumps(entry)
    print("  [sync-audit] " + line)
    if not _log_path:
        return
    try:
        logs_dir = os.path.join(os.path.dirname(_log_path), "logs")
        os.makedirs(logs_dir, exist_ok=True)
        with open(os.path.join(logs_dir, "sync-audit.log"), "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# Format knowledge lives in config/consoles.json (saveFormats), not in this file --
# adding a console's quirk should not need a code change. These are the FALLBACKS, used
# verbatim when the config is missing or lacks a key, so an absent config degrades to
# exactly the old hardcoded behaviour rather than misclassifying everything.
_FORMATS = {
    "stateContains": [".state"],
    "stateSuffixes": [".ppst", ".png"],
    "skipDirs":      ["flatpak", "dolphin-emu"],
    "skipExts":      [".cfg", ".txt"],
}


def _load_save_formats(consoles_cfg):
    """Merge config/consoles.json's saveFormats over the fallbacks. Called once at boot."""
    for key, val in ((consoles_cfg or {}).get("saveFormats") or {}).items():
        if key in _FORMATS and isinstance(val, list) and val:
            _FORMATS[key] = [str(v).lower() for v in val]


def _save_class(name):
    """Classify a save-dir file: 'state' (emulator savestate + its .png thumb, cloud-
    only, emulator-locked) vs 'save' (battery/memory save a real console could load)."""
    low = name.lower()
    if any(t in low for t in _FORMATS["stateContains"]):
        return "state"
    if low.endswith(tuple(_FORMATS["stateSuffixes"])):
        return "state"
    return "save"


def _display_name(rel):
    """Human game name for a save file, so the ledger is trackable by eye (you can't
    read 'MK-51065'). Strips the state-slot + extension: 'Sonic.state3.png' -> 'Sonic',
    'Super Mario World.srm' -> 'Super Mario World', 'MK-51065.A1.bin' -> 'MK-51065.A1'."""
    base = os.path.basename(rel)
    parts = re.split(r"\.state\d*", base, flags=re.I)
    if len(parts) > 1:
        return parts[0]
    return os.path.splitext(base)[0]





def _load_ledger(token, path):
    """Fetch a cloud _cpc.json ledger -> its {file: entry} map, or {} if absent."""
    raw = _dropbox_download(token, path)
    if not raw:
        return {}
    try:
        return json.loads(raw.decode()).get("saves", {})
    except Exception:
        return {}


# Anything a real clock wrote is >= 2000. The Dreamcast has NO clock battery, so every
# save a physical VMU writes is stamped 1998-11-27 forever -- setting the clock cannot
# fix it, it resets. Those stamps are not "old", they are UNKNOWN, and treating them as
# old would let a stale emulator copy overwrite live hardware progress.
_TS_FLOOR = "2000-01-01T00:00:00Z"


def _plausible_ts(ts):
    return bool(ts) and ts >= _TS_FLOOR


def _effective_saved(own_ts, prev, summ, now):
    """Best estimate of WHEN a save was made -- the basis for "the cloud keeps the latest".

    Uses the save's own timestamp when the device that wrote it had a working clock
    (batocera does). Otherwise falls back to when we FIRST saw this exact content: the
    VMU is synced regularly, so that closely bounds the real save time and compares
    sanely against batocera's real dates. Unchanged content keeps its original estimate
    rather than drifting forward on every sync, so re-syncing never fakes freshness.
    """
    if _plausible_ts(own_ts):
        return own_ts
    if prev and prev.get("sum") == summ and prev.get("saved"):
        return prev["saved"]
    return now


def _with_seen(entry, node, summ):
    """Record what THIS node last synced for this save, without touching the rest."""
    out = dict(entry or {})
    seen = dict(out.get("seen") or {})
    seen[node] = summ
    out["seen"] = seen
    return out


def _sync_verdict(node, summ, own_ts, prev, now):
    """'upload' | 'unchanged' | 'skip', plus the saved estimate to record.

    The cloud keeps whichever copy changed most recently. Clocks cannot tell us that:
    the Dreamcast has no battery, so every save a real VMU writes is stamped 1998
    forever, and comparing that against an emulator's real date is meaningless in both
    directions. The per-node checksum history can: if a node now holds something other
    than what IT last synced, it changed since, so its copy is the newest one going.

    Timestamps survive only as a tiebreak on FIRST contact with a node, where there is
    no history to consult yet.
    """
    if not prev:
        return "upload", _effective_saved(own_ts, prev, summ, now)
    if prev.get("sum") == summ:
        return "unchanged", prev.get("saved") or prev.get("updated") or ""
    seen = (prev.get("seen") or {}).get(node)
    if seen is None and prev.get("node") == node:
        # No history recorded yet, but this node OWNS the cloud copy -- it wrote it, so
        # that is what it last synced. Lets a pre-existing ledger work without migration.
        seen = prev.get("sum")
    if seen is not None:
        if seen != summ:
            return "upload", _effective_saved(own_ts, prev, summ, now)
        return "skip", ""
    saved = _effective_saved(own_ts, prev, summ, now)
    prev_saved = prev.get("saved") or prev.get("updated") or ""
    return ("skip" if (prev_saved and saved <= prev_saved) else "upload"), saved


def _collect_save_items(system, sysdir):
    """Walk one console's save dir -> the logical entries it contributes to the cloud.

    Normally one file is one entry. Dreamcast is the exception: batocera stores its
    saves as whole 128KB VMU IMAGES, while a real VMU holds individual files -- so the
    same save reaches the cloud twice under two unrelated names (T23001D_50.A1.bin vs
    SW_EP1_RACER) and the two can never be reconciled. Decomposing the image here gives
    both nodes the SAME key, the save's own 12-char VMU name, which is precisely what
    lets conflict detection treat them as one save.

    An image that will not parse passes through WHOLE rather than being dropped: a
    backup that silently skips what it cannot read is worth nothing. An image that
    parses but is empty contributes nothing, which is correct -- it holds no saves.

    Slot collisions (the same save present in .A1 and .B1) resolve on the timestamp the
    GAME wrote when it saved: newest wins. Returns dicts so the caller keeps both the
    cloud key and the on-disk file it came from.
    """
    items, stamps = {}, {}
    for base, _dirs, files in os.walk(sysdir):
        for fn in sorted(files):
            if fn.lower().endswith(tuple(_FORMATS["skipExts"])):
                continue
            fp  = os.path.join(base, fn)
            rel = os.path.relpath(fp, sysdir)          # ledger key within the console
            try:
                with open(fp, "rb") as f:
                    data = f.read()
            except Exception:
                continue
            decomposed = None
            if system == _VMU_CONSOLE and fn.lower().endswith(".bin"):
                try:
                    decomposed = vmufs.read_saves(data)
                except vmufs.VmuError as exc:
                    _sync_audit(event="undecomposable", console=system, file=rel, error=str(exc))
            if decomposed is None:
                try:    mtime = datetime.utcfromtimestamp(os.path.getmtime(fp)).strftime("%Y-%m-%dT%H:%M:%SZ")
                except Exception: mtime = ""
                items[rel] = {"key": rel, "data": data, "cls": _save_class(fn),
                              "display": _display_name(rel), "source": rel, "saved": mtime}
                continue
            for sv in decomposed:
                key = sv["name"]
                if key in _VMU_SKIP:
                    continue
                ts = sv["timestamp"] or ""
                if key in items and stamps.get(key, "") >= ts:
                    _sync_audit(event="slot_superseded", console=system, file=key,
                                skipped=rel, kept=items[key]["source"])
                    continue
                items[key]  = {"key": key, "data": sv["data"], "cls": "save",
                               "display": key, "source": rel, "saved": ts}
                stamps[key] = ts
    return [items[k] for k in sorted(items)]


def _sync_batocera(roster, emit=None, only=None):
    """MVP Sync (Pluto-orchestrated): mirror batocera's /userdata/saves -> Dropbox in
    TWO trees by whether a file can travel to real hardware:
      - battery SAVES -> /saves/<console>/     (canonical, shared, conflict-tracked)
      - SAVESTATES    -> /states/<console>/batocera/  (per-node silo -- emulator/Everdrive
                         states never interchange, so no shared namespace; backup only)
    Each tree keeps its own _cpc.json ledger (crc32 + timestamp + last-writer + name +
    save|state class). Save conflicts -- a cloud entry owned by ANOTHER node with a
    different checksum -- are FLAGGED and never overwritten (start firing once VMU writes
    the same console). Overrides snapshot to /backups first. Reports to the chat feed, and
    to emit(line) when the caller is streaming (Media's Sync saves) -- say() does both.
    only = one console (the Media page backs up the console you are looking at, not the lot)."""
    sender = "dropbox"

    def say(msg):
        _new_message(sender, msg)
        if emit:
            emit(msg)
    try:
        token = _dropbox_access_token(roster)
    except DropboxAuthError as exc:
        say("backup: %s." % exc); return
    if not token:
        say("backup: no Dropbox credentials -- set the refresh trio (or DROPBOX_TOKEN) in nodes/cloud/dropbox/.env."); return
    bato = (roster or {}).get("batocera") or {}
    tgt  = bato.get("CUSTOM_SSH_ALIAS", "").strip() or bato.get("HOST_IP", "").strip()
    if not tgt:
        say("backup: batocera has no SSH alias or HOST_IP."); return

    # Pull a local mirror first -- rsync handles SSH, spaces in names, and deltas, so
    # everything after is a local file walk (crc/classify/diff) + targeted uploads.
    scratch  = os.path.join(tempfile.gettempdir(), "cpc-sync-batocera")
    excludes = []
    for d in _FORMATS["skipDirs"]:
        excludes += ["--exclude", d + "/"]
    src = "%s:/userdata/saves/%s" % (tgt, (only + "/") if only else "")
    dest = os.path.join(scratch, only) if only else scratch
    # ConnectTimeout: saves back-ups run one node after another (two nodes writing one
    # console's ledger would race), so a powered-off Batocera must fail in seconds rather
    # than hold the queue for SSH's default ~75s.
    try:
        subprocess.run(["rsync", "-a", "--timeout=30",
                        "-e", "ssh -o ConnectTimeout=8 -o BatchMode=yes"] + excludes + [src, dest + "/"],
                       capture_output=True, timeout=180, check=True)
    except Exception as exc:
        say("backup: couldn't pull batocera saves (%s)." % exc); return

    now   = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = now.replace(":", "").replace("-", "")          # path-safe ts for /backups
    up = unchanged = conflicts = overrides = 0
    conflict_names = []
    _sync_audit(event="sync_start", node="batocera")

    for system in ([only] if only else sorted(os.listdir(scratch))):
        sysdir = os.path.join(scratch, system)
        if not os.path.isdir(sysdir):
            continue
        saves_lp    = "%s/%s/%s" % (_SAVES_ROOT, system, _LEDGER_NAME)
        states_lp   = "/states/%s/batocera/%s" % (system, _LEDGER_NAME)
        saves_prev  = _load_ledger(token, saves_lp)
        states_prev = _load_ledger(token, states_lp)
        # Saves: START from the existing ledger. This namespace is SHARED -- the vmu
        # writes dreamcast saves too -- so rebuilding it from what batocera happens to
        # hold on disk silently deletes every entry another node owns. States are
        # node-siloed (/states/<console>/batocera), so rebuilding those is correct and
        # also prunes savestates you have since deleted.
        saves_new, states_new = dict(saves_prev), {}
        for item in _collect_save_items(system, sysdir):
            rel, data, cls = item["key"], item["data"], item["cls"]
            summ = format(zlib.crc32(data) & 0xffffffff, "08x")
            # Route by class: saves are shared+canonical, states are node-siloed.
            if cls == "save":
                cloud_path, prev, new_l = "%s/%s/%s" % (_SAVES_ROOT, system, rel), saves_prev.get(rel), saves_new
                verdict, saved = _sync_verdict("batocera", summ, item.get("saved"), prev, now)
            else:
                # States are node-siloed, so there is nobody to contest them.
                cloud_path, prev, new_l = "/states/%s/batocera/%s" % (system, rel), states_prev.get(rel), states_new
                verdict = "unchanged" if (prev and prev.get("sum") == summ) else "upload"
                saved = item.get("saved") or now
            if verdict == "unchanged":
                unchanged += 1
                new_l[rel] = _with_seen(prev, "batocera", summ)
                continue
            if verdict == "skip":
                conflicts += 1
                conflict_names.append("%s/%s" % (system, rel))
                new_l[rel] = _with_seen(prev, "batocera", summ)
                _sync_audit(event="not_newer", console=system, file=rel,
                            cloud_node=prev.get("node"), cloud_sum=prev.get("sum"), local_sum=summ)
                continue
            # override -> snapshot the current cloud copy to /backups first (recoverable)
            if prev:
                bak = "/backups%s@%s" % (cloud_path, stamp)
                try:
                    _dropbox_copy(token, cloud_path, bak)
                    overrides += 1
                    _sync_audit(event="backup", console=system, file=rel,
                                backup=bak, old_sum=prev.get("sum"))
                except Exception as exc:
                    _sync_audit(event="backup_failed", console=system, file=rel, error=str(exc))
            try:
                _dropbox_upload(token, cloud_path, data)
            except Exception as exc:
                _sync_audit(event="upload_failed", console=system, file=rel, error=str(exc))
                say("backup: upload failed for %s/%s (%s)" % (system, rel, exc))
                continue
            up += 1
            _sync_audit(event="upload", console=system, file=rel, sum=summ,
                        kind=("override" if prev else "new"), cls=cls)
            names = dict((prev or {}).get("names", {})); names["batocera"] = item["source"]
            new_l[rel] = _with_seen({"name": item["display"], "updated": now, "saved": saved,
                                     "node": "batocera", "sum": summ, "class": cls,
                                     "names": names, "seen": (prev or {}).get("seen")},
                                    "batocera", summ)
        if saves_new:
            body = json.dumps({"console": system, "saves": saves_new}, indent=2).encode()
            try:    _dropbox_upload(token, saves_lp, body)
            except Exception as exc: say("backup: saves ledger write failed for %s (%s)" % (system, exc))
        if states_new:
            body = json.dumps({"console": system, "node": "batocera", "saves": states_new}, indent=2).encode()
            try:    _dropbox_upload(token, states_lp, body)
            except Exception as exc: say("backup: states ledger write failed for %s (%s)" % (system, exc))

    _sync_audit(event="sync_done", node="batocera", uploaded=up, unchanged=unchanged,
                overrides=overrides, conflicts=conflicts)
    msg = "batocera %sbackup: %d uploaded, %d unchanged" % ((only + " ") if only else "", up, unchanged)
    if overrides:
        msg += " (%d override(s) backed up to /backups)" % overrides
    if conflicts:
        msg += ", %d CONFLICT(s) flagged (kept cloud copy): %s" % (conflicts, ", ".join(conflict_names[:6]))
    say(msg + ".")


# VMU saves ARE Dreamcast saves, so they share the canonical console namespace rather
# than getting a silo -- one save, one place, whichever node wrote it last.
_VMU_CONSOLE = "dreamcast"
_VMU_SKIP    = ("ICONDATA_VMS",)   # the unit's custom icon: device dressing, not progress


def _vmu_read_image(pi_cfg):
    """Ask the Pi hub for the raw 128KB VMU image -> (bytes, None) or (None, error).

    The VMU is an image behind a USB reader, so unlike batocera there is nothing for
    rsync to walk; the hub reads it read-only and hands the bytes over. The md5 the hub
    reports is checked here, because a silently truncated image would look to the parser
    like saves that no longer exist.
    """
    import base64 as _b64, hashlib as _hashlib
    host = (pi_cfg.get("HOST_IP") or "").strip()
    port = (pi_cfg.get("PI_SYNC_PORT") or "7721").strip()
    if not host:
        return None, "the Pi node has no HOST_IP set"
    url  = "http://%s:%s/sync" % (host, port)
    body = json.dumps({"action": "read-image", "target": "vmu"}).encode()
    try:
        req = Request(url, data=body, headers={"Content-Type": "application/json"})
        rep = json.loads(urlopen(req, timeout=60).read().decode())
    except Exception as exc:
        return None, "Pi hub unreachable: %s" % exc
    if rep.get("error"):
        return None, rep["error"]
    try:
        raw = _b64.b64decode(rep.get("image") or "")
    except Exception as exc:
        return None, "bad image payload: %s" % exc
    if rep.get("md5") and _hashlib.md5(raw).hexdigest() != rep["md5"]:
        return None, "image checksum mismatch in transit"
    return raw, None


def _dropbox_error_hint(exc):
    """Turn a failure into something actionable in the chat feed.

    401 gets named explicitly because it is the RECURRING one, not an exotic one: these
    are short-lived scoped tokens and there is no refresh flow, so an expired token is
    the normal way this breaks.
    """
    if isinstance(exc, HTTPError):
        if exc.code == 401:
            return ("Dropbox rejected the token (401). A pasted DROPBOX_TOKEN only lasts "
                    "~4h -- run scripts/dropbox_auth.py once to switch to the refresh trio "
                    "and stop this recurring")
        try:
            body = exc.read().decode("utf-8", "replace").strip()[:160]
        except Exception:
            body = ""
        return "Dropbox HTTP %d%s" % (exc.code, (" -- " + body) if body else "")
    return "%s: %s" % (exc.__class__.__name__, exc)


def _sync_vmu_to_cloud(roster, emit=None):
    """Thread entrypoint: run the backup, and make sure ANY failure reaches the feed.

    A background sync that dies on an unhandled exception is worse than one that simply
    fails: the click echoes "started" and nothing ever contradicts it. That is exactly
    what an expired token did here -- _dropbox_download re-raises everything but 409, so
    the ledger fetch's 401 propagated out and the daemon thread vanished in silence.
    """
    try:
        _sync_vmu_run(roster, emit)
    except Exception as exc:
        detail = _dropbox_error_hint(exc)
        _sync_audit(event="sync_failed", node="vmu", error=detail)
        _new_message("dropbox", "vmu backup failed: %s." % detail)
        if emit:
            emit("vmu backup failed: %s." % detail)


def _sync_vmu_run(roster, emit=None):
    """BACKUP the physical VMU -> Dropbox /saves/dreamcast, one cloud object per save.

    UPLOAD ONLY. Nothing in this path writes to the VMU: the card is the source of
    truth, and a backup must not be able to damage the thing it is backing up. Restoring
    a save to hardware stays a deliberate, separate act.

    The Pi hands over the raw image, Pluto does the filesystem work, checksums each save
    and diffs it against the same _cpc.json ledger the batocera sync uses -- so one
    Dreamcast save is tracked in one place no matter which node last wrote it. The token
    and the ledger logic stay here rather than being copied onto the Pi.

    Conflicts (a cloud entry last written by ANOTHER node whose checksum differs) are
    reported and skipped. Nothing is overwritten in either direction.
    """
    # Reports as @dropbox, not @vmu: the news here is what happened in the CLOUD
    # (uploads, ledger, what lost to a newer copy), so the cloud connector speaks for
    # every sync whichever node was read. Same voice as the batocera sync.
    sender = "dropbox"

    def say(msg):
        _new_message(sender, msg)
        if emit:
            emit(msg)

    try:
        token = _dropbox_access_token(roster)
    except DropboxAuthError as exc:
        say("backup: %s." % exc); return
    if not token:
        say("backup: no Dropbox credentials -- set the refresh trio (or DROPBOX_TOKEN) in nodes/cloud/dropbox/.env."); return
    pi_cfg = (roster or {}).get("pi") or {}

    raw, err = _vmu_read_image(pi_cfg)
    if err:
        _sync_audit(event="read_failed", node="vmu", error=err)
        say("backup: couldn't read the VMU (%s)." % err); return
    try:
        saves = vmufs.read_saves(raw)
    except vmufs.VmuError as exc:
        _sync_audit(event="parse_failed", node="vmu", error=str(exc))
        say("backup: unreadable VMU image (%s)." % exc); return

    now   = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = now.replace(":", "").replace("-", "")          # path-safe ts for /backups
    ledger_path = "%s/%s/%s" % (_SAVES_ROOT, _VMU_CONSOLE, _LEDGER_NAME)
    prev_all = _load_ledger(token, ledger_path)
    # Start from the existing ledger instead of rebuilding it: the VMU holds a SUBSET of
    # this console's saves, so a rebuild would silently drop every entry batocera owns.
    new_all = dict(prev_all)

    up = unchanged = conflicts = overrides = skipped = 0
    conflict_names = []
    _sync_audit(event="sync_start", node="vmu", console=_VMU_CONSOLE, files=len(saves))

    for save in saves:
        name = save["name"]
        if name in _VMU_SKIP:
            skipped += 1
            continue
        data = save["data"]
        summ = format(zlib.crc32(data) & 0xffffffff, "08x")
        prev = prev_all.get(name)
        cloud_path = "%s/%s/%s" % (_SAVES_ROOT, _VMU_CONSOLE, name)

        verdict, saved = _sync_verdict("vmu", summ, save.get("timestamp"), prev, now)
        if verdict == "unchanged":
            unchanged += 1
            new_all[name] = _with_seen(prev, "vmu", summ)
            continue
        if verdict == "skip":
            conflicts += 1
            conflict_names.append(name)
            new_all[name] = _with_seen(prev, "vmu", summ)
            _sync_audit(event="not_newer", console=_VMU_CONSOLE, file=name,
                        cloud_node=prev.get("node"), cloud_sum=prev.get("sum"), local_sum=summ)
            continue
        # override -> snapshot the current cloud copy to /backups first (recoverable)
        if prev:
            bak = "/backups%s@%s" % (cloud_path, stamp)
            try:
                _dropbox_copy(token, cloud_path, bak)
                overrides += 1
                _sync_audit(event="backup", console=_VMU_CONSOLE, file=name,
                            backup=bak, old_sum=prev.get("sum"))
            except Exception as exc:
                _sync_audit(event="backup_failed", console=_VMU_CONSOLE, file=name, error=str(exc))
        try:
            _dropbox_upload(token, cloud_path, data)
        except Exception as exc:
            _sync_audit(event="upload_failed", console=_VMU_CONSOLE, file=name, error=str(exc))
            say("backup: upload failed for %s (%s)" % (name, exc))
            continue
        up += 1
        _sync_audit(event="upload", console=_VMU_CONSOLE, file=name, sum=summ,
                    kind=("override" if prev else "new"), cls="save")
        # The VMU's own 12-char name IS the key, so a decomposed batocera image will
        # later land on the same entry rather than a duplicate.
        names = dict((prev or {}).get("names", {})); names["vmu"] = name
        new_all[name] = _with_seen({"name": name, "updated": now, "saved": saved, "node": "vmu",
                                    "sum": summ, "class": "save", "names": names,
                                    "seen": (prev or {}).get("seen")}, "vmu", summ)

    if up or overrides:
        try:
            body = json.dumps({"console": _VMU_CONSOLE, "saves": new_all}, indent=2).encode()
            _dropbox_upload(token, ledger_path, body)
        except Exception as exc:
            say("backup: ledger write failed (%s)" % exc)

    msg = "vmu backup: %d uploaded, %d unchanged" % (up, unchanged)
    if overrides:
        msg += ", %d override(s) backed up to /backups" % overrides
    if skipped:
        msg += ", %d skipped (%s)" % (skipped, ", ".join(_VMU_SKIP))
    if conflicts:
        msg += ", %d not newer than the cloud (skipped): %s" % (
            conflicts, ", ".join(conflict_names[:6]))
    say(msg + ".")


def _sd_backup(node_id, roster, consoles_cfg, emit=None, only=None):
    """Back up the node's card(s) to Dropbox, one job at a time per card: it waits for a send
    (or another backup) using the same card, so it can never unmount a card under it."""
    cfg = (roster or {}).get(node_id) or {}
    labels = sorted(l.strip() for l in (cfg.get("SD_LABEL") or "").split(",") if l.strip())
    locks = [catalogue.card_lock(l) for l in labels]
    if emit and any(l.busy for l in locks):
        emit("another job is using this card: waiting for it to finish")
    for l in locks:
        l.acquire()
    try:
        return _sd_backup_run(node_id, roster, consoles_cfg, emit, only)
    finally:
        for l in reversed(locks):
            l.release()


def _sd_backup_run(node_id, roster, consoles_cfg, emit=None, only=None):
    """BACKUP a console's SD/flash card -> Dropbox. Upload only, like every other backup.

    The card is physically in the Pi hub, not in the console: everything is (or will be)
    wired to the Pi, so a short card swap beats engineering a copy path over serial. The
    Pi stays generic -- Pluto owns the config and passes down the card's LABEL plus the
    patterns to match, so the hub never needs to know which console this is.

    Patterns come from config/consoles.json and are either an extension (".srm") or an
    exact filename ("ss_save.bin"): SAROO forced the latter, since its saves are .bin and
    so are 117GB of disc images sitting on the same card.
    """
    sender = "dropbox"

    def say(msg):
        _new_message(sender, msg)
        if emit:
            emit(msg)

    cfg   = (roster or {}).get(node_id) or {}
    labels = [l.strip() for l in (cfg.get("SD_LABEL") or "").split(",") if l.strip()]
    if not labels:
        say("%s has no SD_LABEL set." % node_id); return
    label = labels[0]
    if len(labels) > 1:
        # several cards for one console: back up the one that's in the hub right now
        pi_cfg = (roster or {}).get("pi") or {}
        try:
            req = Request("http://%s:%s/sync" % ((pi_cfg.get("HOST_IP") or "").strip(), (pi_cfg.get("PI_SYNC_PORT") or "7721").strip()),
                          data=json.dumps({"action": "labels", "target": "sd"}).encode(), headers={"Content-Type": "application/json"})
            attached = set(json.loads(urlopen(req, timeout=20).read().decode()).get("labels") or [])
            label = next((l for l in labels if l in attached), labels[0])   # exact: SAROO must not match SAROO2
        except Exception:
            pass
    ccfg     = consoles_cfg or {}
    consoles = (ccfg.get("nodeConsoles") or {}).get(node_id) or []
    consoles = [c for c in consoles if c != "*" and (not only or c == only)]
    if not consoles:
        say("%s maps to no console%s (see config/consoles.json)." % (node_id, (" called " + only) if only else "")); return

    try:
        token = _dropbox_access_token(roster)
    except DropboxAuthError as exc:
        say("backup: %s." % exc); return
    if not token:
        say("backup: no Dropbox credentials -- set the refresh trio (or DROPBOX_TOKEN) in nodes/cloud/dropbox/.env."); return

    saves_pat  = ccfg.get("savePatterns")  or {}
    states_pat = ccfg.get("statePatterns") or {}
    now   = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = now.replace(":", "").replace("-", "")
    up = unchanged = skipped_old = 0
    notes = []
    # A card can serve several consoles (the GBA card holds Game Boy Color games too) and
    # their save patterns overlap -- .sav is .sav. Each file belongs to ONE console, so the
    # first console that matches it owns it (nodeConsoles order) and later ones skip it,
    # instead of the same save landing under two /saves/<console> trees.
    claimed = set()

    for console in consoles:
        want_save  = [p.lower() for p in (saves_pat.get(console)  or [])]
        want_state = [p.lower() for p in (states_pat.get(console) or [])]
        if not (want_save or want_state):
            notes.append("%s: no patterns configured" % console); continue
        rep = _pi_sd_collect(roster, label, want_save + want_state)
        if rep.get("error"):
            _sync_audit(event="sd_read_failed", node=node_id, label=label, error=rep["error"])
            say("backup: %s." % rep["error"]); return

        saves_lp   = "%s/%s/%s" % (_SAVES_ROOT, console, _LEDGER_NAME)
        states_lp  = "/states/%s/%s/%s" % (console, node_id, _LEDGER_NAME)
        saves_prev, states_prev = _load_ledger(token, saves_lp), _load_ledger(token, states_lp)
        saves_new,  states_new  = dict(saves_prev), dict(states_prev)

        for f in rep.get("files", []):
            on_card = f["path"]
            if on_card in claimed:
                continue
            claimed.add(on_card)
            key     = os.path.basename(on_card)           # the card's dir layout is its own business
            data    = base64.b64decode(f["data"])
            summ    = format(zlib.crc32(data) & 0xffffffff, "08x")
            low     = key.lower()
            is_state = (low in want_state) or (os.path.splitext(low)[1] in want_state)
            if is_state:
                # States never interchange, so they silo per node: /states/<console>/<node>/
                cloud_path, prev, new_l = "/states/%s/%s/%s" % (console, node_id, key), states_prev.get(key), states_new
                verdict = "unchanged" if (prev and prev.get("sum") == summ) else "upload"
                saved   = now
            else:
                cloud_path, prev, new_l = "%s/%s/%s" % (_SAVES_ROOT, console, key), saves_prev.get(key), saves_new
                verdict, saved = _sync_verdict(node_id, summ, "", prev, now)
            if verdict == "unchanged":
                unchanged += 1; new_l[key] = _with_seen(prev, node_id, summ); continue
            if verdict == "skip":
                skipped_old += 1; new_l[key] = _with_seen(prev, node_id, summ)
                _sync_audit(event="not_newer", console=console, file=key, node=node_id); continue
            if prev:
                try:
                    _dropbox_copy(token, cloud_path, "/backups%s@%s" % (cloud_path, stamp))
                except Exception as exc:
                    _sync_audit(event="backup_failed", console=console, file=key, error=str(exc))
            try:
                _dropbox_upload(token, cloud_path, data)
            except Exception as exc:
                _sync_audit(event="upload_failed", console=console, file=key, error=str(exc))
                say("backup: upload failed for %s (%s)" % (key, exc)); continue
            up += 1
            _sync_audit(event="upload", console=console, file=key, sum=summ, node=node_id,
                        cls=("state" if is_state else "save"), card=on_card)
            names = dict((prev or {}).get("names", {})); names[node_id] = on_card
            new_l[key] = _with_seen({"name": key, "updated": now, "saved": saved, "node": node_id,
                                     "sum": summ, "class": ("state" if is_state else "save"),
                                     "names": names, "seen": (prev or {}).get("seen")},
                                    node_id, summ)
        for lp, body_map, prev_map in ((saves_lp, saves_new, saves_prev),
                                       (states_lp, states_new, states_prev)):
            if body_map and body_map != prev_map:
                try:
                    _dropbox_upload(token, lp, json.dumps(
                        {"console": console, "saves": body_map}, indent=2).encode())
                except Exception as exc:
                    say("backup: ledger write failed (%s)" % exc)

    msg = "%s SD (%s): %d uploaded, %d unchanged" % (node_id, label, up, unchanged)
    if skipped_old: msg += ", %d not newer than the cloud" % skipped_old
    if notes:       msg += " -- " + "; ".join(notes)
    say(msg + ".")


# Where a PS3 keeps its saves: one folder per title under the user profile. 00000001 is
# the first profile; a second one would be 00000002.
_PS3_SAVES = "/dev_hdd0/home/%s/savedata"
_PS3_SAVE_SKIP = ("ICON0.PNG", "PIC1.PNG", "ICON1.PAM")   # the save's artwork, not progress


def _sync_ps3(roster, emit=None, only=None, client=None, profile="00000001"):
    """BACKUP a PS3's saves -> Dropbox /saves/ps3/<title>/<file>. Upload only.

    There is no shell on a PS3, so this reads savedata over webMAN's FTP and does the
    checksum/ledger work here, the way the VMU backup does with the image the Pi hands
    over. Artwork inside a save (ICON0.PNG, PIC1.PNG) is skipped: it is dressing that
    never changes, and it is most of the bytes.

    only: a console key, so the Media page's per-console button backs up just this one.
    """
    sender = "dropbox"

    def say(msg):
        _new_message(sender, msg)
        if emit:
            emit(msg)

    if only not in (None, "ps3"):
        say("backup: %s holds no %s saves." % ("ps3", only)); return
    cfg = (roster or {}).get("ps3") or {}
    host = (cfg.get("FTP_PATH") or "").strip().split("://", 1)[-1].strip("/").split("/")[0]
    if not host:
        say("backup: the ps3 node has no FTP_PATH."); return
    try:
        token = _dropbox_access_token(roster)
    except DropboxAuthError as exc:
        say("backup: %s." % exc); return
    if not token:
        say("backup: no Dropbox credentials -- set the refresh trio (or DROPBOX_TOKEN) in nodes/cloud/dropbox/.env."); return
    if client is None:
        say("backup: no FTP client given."); return

    root = _PS3_SAVES % profile
    try:
        titles = [n for n, is_dir, _sz in client["list"](host, root) if is_dir and n not in (".", "..")]
    except Exception as exc:
        _sync_audit(event="read_failed", node="ps3", error=str(exc))
        say("backup: couldn't read the PS3's saves (%s). Is HEN loaded?" % exc); return

    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = now.replace(":", "").replace("-", "")
    ledger_path = "%s/ps3/%s" % (_SAVES_ROOT, _LEDGER_NAME)
    prev = _load_ledger(token, ledger_path)
    new_l = dict(prev)
    up = unchanged = skipped_old = 0
    _sync_audit(event="sync_start", node="ps3")

    for title in sorted(titles):
        try:
            files = client["list"](host, "%s/%s" % (root, title))
        except Exception as exc:
            say("backup: couldn't read %s (%s)" % (title, exc)); continue
        for name, is_dir, _sz in sorted(files):
            if is_dir or name in (".", "..") or name.upper() in _PS3_SAVE_SKIP:
                continue
            rel = "%s/%s" % (title, name)
            try:
                data = client["read"](host, "%s/%s/%s" % (root, title, name))
            except Exception as exc:
                say("backup: couldn't read %s (%s)" % (rel, exc)); continue
            summ = format(zlib.crc32(data) & 0xffffffff, "08x")
            verdict, saved = _sync_verdict("ps3", summ, "", prev.get(rel), now)
            if verdict == "unchanged":
                unchanged += 1; new_l[rel] = _with_seen(prev.get(rel), "ps3", summ); continue
            if verdict == "skip":
                skipped_old += 1; new_l[rel] = _with_seen(prev.get(rel), "ps3", summ)
                _sync_audit(event="not_newer", console="ps3", file=rel, node="ps3"); continue
            cloud_path = "%s/ps3/%s" % (_SAVES_ROOT, rel)
            if prev.get(rel):
                try:
                    _dropbox_copy(token, cloud_path, "/backups%s@%s" % (cloud_path, stamp))
                except Exception as exc:
                    _sync_audit(event="backup_failed", console="ps3", file=rel, error=str(exc))
            try:
                _dropbox_upload(token, cloud_path, data)
            except Exception as exc:
                _sync_audit(event="upload_failed", console="ps3", file=rel, error=str(exc))
                say("backup: upload failed for %s (%s)" % (rel, exc)); continue
            up += 1
            _sync_audit(event="upload", console="ps3", file=rel, sum=summ, node="ps3", cls="save")
            names = dict((prev.get(rel) or {}).get("names", {})); names["ps3"] = rel
            new_l[rel] = _with_seen({"name": rel, "updated": now, "saved": saved, "node": "ps3",
                                     "sum": summ, "class": "save", "names": names,
                                     "seen": (prev.get(rel) or {}).get("seen")}, "ps3", summ)

    if new_l and new_l != prev:
        try:
            _dropbox_upload(token, ledger_path, json.dumps({"console": "ps3", "saves": new_l}, indent=2).encode())
        except Exception as exc:
            say("backup: ledger write failed (%s)" % exc)
    _sync_audit(event="sync_done", node="ps3", uploaded=up, unchanged=unchanged)
    msg = "ps3 backup: %d uploaded, %d unchanged" % (up, unchanged)
    if skipped_old:
        msg += ", %d not newer than the cloud" % skipped_old
    say(msg + " (%d title%s)." % (len(titles), "" if len(titles) == 1 else "s"))


def _pi_sd_collect(roster, label, patterns):
    """Ask the Pi hub for every file on LABEL matching these patterns."""
    pi_cfg = (roster or {}).get("pi") or {}
    host = (pi_cfg.get("HOST_IP") or "").strip()
    port = (pi_cfg.get("PI_SYNC_PORT") or "7721").strip()
    if not host:
        return {"error": "the Pi node has no HOST_IP set"}
    body = json.dumps({"action": "collect", "target": "sd",
                       "label": label, "exts": patterns}).encode()
    try:
        req = Request("http://%s:%s/sync" % (host, port), data=body,
                      headers={"Content-Type": "application/json"})
        return json.loads(urlopen(req, timeout=180).read().decode())
    except Exception as exc:
        return {"error": "Pi hub unreachable: %s" % exc}


def _datalink_post(pi_cfg, text):
    """Relay a command line to the genesis datalink Pico via the Pi hub's sync server
    (POST /sync action=datalink); the hub writes it to the Pico's USB serial and the Pico
    frames it onto the Mega Drive. Returns the hub's JSON reply, or {"error": ...} if the
    Pi is unconfigured / unreachable. Shared by the chat verb and the Control-tab sender."""
    import urllib.request
    host = (pi_cfg.get("HOST_IP") or "").strip()
    port = (pi_cfg.get("PI_SYNC_PORT") or "7721").strip()
    if not host:
        return {"error": "the Pi node has no HOST_IP set"}
    url  = "http://%s:%s/sync" % (host, port)
    body = json.dumps({"action": "datalink", "text": text}).encode()
    try:
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=5).read().decode())
    except Exception as exc:
        return {"error": "datalink unreachable: %s" % exc}


def _datalink_send(pi_cfg, text):
    """Chat handler for '@megadrive text <msg>': relay via the hub. Success is silent (it
    shows on the console); only failures surface in chat."""
    rep = _datalink_post(pi_cfg, text)
    if rep.get("error"):
        _new_message("megadrive", "datalink: %s" % rep["error"])


def _dropbox_dispatch(verb, text, roster, consoles_cfg):
    """Route @dropbox cloud <console> [subverb] -> live Dropbox read of /saves/<console>.

    Per-node listing used to live here too, but a node's saves are reached from that
    node's own drawer, where you can already see it and act on it -- naming a node by
    handle in chat was a worse way to say the same thing.

    The dropup owns discovery client-side, so a bare or malformed form just prints a
    short usage hint here."""
    cfg      = consoles_cfg or {}
    consoles = list((cfg.get("systems") or {}).keys())
    try:
        token = _dropbox_access_token(roster)
    except DropboxAuthError as exc:
        _new_message("dropbox", "%s." % exc); return

    low  = text.lower().split()
    rest = low[low.index(verb) + 1:] if verb in low else []

    if verb == "cloud":
        if not rest:
            _new_message("dropbox", "cloud: pick a console -- %s" % ", ".join(consoles))
            return
        console = rest[0]
        if console not in consoles:
            _new_message("dropbox", "unknown console '%s'. known: %s" % (console, ", ".join(consoles)))
            return
        sub = rest[1] if len(rest) > 1 else "list"
        if sub == "list":
            _dropbox_cloud_list(console, token)
        else:
            _new_message("dropbox", "cloud %s '%s' is not implemented yet." % (console, sub))
        return

    _new_message("dropbox", "usage: cloud <console> list")


def _substack_post(creds, content):
    """Background worker: turn an @substack post into a draft, reply as 'substack'.
    Runs off-thread (login + draft are network IO) so POST /messages doesn't block."""
    ok, msg = substack.post(creds, content)
    _new_message("substack", msg)


def _is_allowed_origin(origin):
    """Allow localhost (incl. multi-label *.localhost like pluto.localhost and
    pluto.dev.localhost) and RFC-1918 LAN."""
    if re.match(r'^https?://(localhost|127\.0\.0\.1|([a-z0-9-]+\.)+localhost)(:\d+)?$', origin):
        return True
    # 192.168.x.x, 10.x.x.x, 172.16-31.x.x
    if re.match(
        r'^https?://(192\.168\.\d{1,3}\.\d{1,3}'
        r'|10\.\d{1,3}\.\d{1,3}\.\d{1,3}'
        r'|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})'
        r'(:\d+)?$',
        origin
    ):
        return True
    return False


def _is_lan_ip(ip):
    """True for loopback or an RFC-1918 private address -- i.e. a request from the
    trusted local network. Used to gate the Dreame login: on a home LAN it's
    reasonable to sign in from a phone or another machine, not just the box itself."""
    ip = ip.replace("::ffff:", "")   # unwrap IPv4-mapped IPv6
    if ip in ("127.0.0.1", "::1"):
        return True
    return bool(re.match(
        r'^(192\.168\.\d{1,3}\.\d{1,3}'
        r'|10\.\d{1,3}\.\d{1,3}\.\d{1,3}'
        r'|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})$',
        ip
    ))


REQUIRED_VARS = ["GATEWAY_IP"]

# The node roster is DISCOVERED at startup from <repo>/nodes/local/*/ (pinged LAN
# nodes) and <repo>/nodes/cloud/*/ (off-network connectors: status 'cloud', never
# pinged, always shown), keyed by dir name, plus 'pluto' the host. See
# discover_nodes(). No hardcoded list, no per-request rescans -- the startup
# snapshot is the single source of truth.

# Consoles whose OS is fixed by definition — used as the badge default so it shows
# even when the node is offline (TTL detection only works on a live reply).
# Batocera is a Linux distro, full stop. The Wii is deliberately absent: it may run
# Wii Linux today and a native homebrew .dol tomorrow, so we let it be detected.
KNOWN_OS = {"batocera": "linux", "pi": "linux"}

# ── In-memory message store ──────────────────────────────────────────────────
# Ephemeral by design: cleared on restart.
# Append-logged to _log_path (set at startup) for historical reference.
_messages = []   # list of dicts
_msg_seq  = 0    # auto-increment id
_log_path = None # absolute path to messages.log, or None if unavailable


def _new_message(sender, text):
    global _msg_seq
    _msg_seq += 1
    msg = {
        "id":     _msg_seq,
        "sender": sender,
        "text":   text.strip(),
        "ts":     datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _messages.append(msg)
    _log_message(msg)
    return msg


def _get_messages(since=None):
    """Return messages with id > since (or all if since is None)."""
    if since is None:
        return list(_messages[-200:])
    return [m for m in _messages if m["id"] > since]


def _log_message(msg):
    if _log_path:
        try:
            with open(_log_path, "a") as f:
                f.write(json.dumps(msg) + "\n")
        except Exception:
            pass


# How many recent messages to restore from the log on boot. The feed is otherwise
# in-memory (cleared on restart/deploy); this just rehydrates the tail so a deploy
# doesn't wipe the conversation. No pagination -- older history lives in the log.
STARTUP_MESSAGES = 50


def _load_recent_messages(limit=STARTUP_MESSAGES):
    """Repopulate the in-memory feed from the tail of the on-disk log, so the chat
    survives a restart. A log line needs only `sender` and `text` -- `id` is
    reassigned and `ts` defaults to now, so history can be hand-fabricated by just
    typing those two fields per line."""
    global _msg_seq
    if not _log_path or not os.path.exists(_log_path):
        return
    try:
        with open(_log_path) as f:
            lines = f.readlines()[-limit:]
    except Exception:
        return
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    loaded = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(m, dict) and m.get("sender") and "text" in m:
            loaded.append(m)
    if loaded:
        # Don't trust ids/timestamps in the log: older runs each restarted numbering
        # at 1 (so ids aren't unique), and fabricated history may omit them entirely.
        # Renumber into one clean monotonic sequence (file order = chronological) so
        # the frontend's keys and since-polling stay correct; backfill missing ts.
        for i, m in enumerate(loaded, start=1):
            m["id"] = i
            if not m.get("ts"):
                m["ts"] = now
        _messages[:] = loaded
        _msg_seq = len(loaded)


# ── Shared helpers ───────────────────────────────────────────────────────────

def console_env_path(base_dir, node_id):
    """Path to a node's REAL .env -- used where the live config file is needed
    (e.g. the deploy stream). pluto is the host: its .env is pluto/.env (base_dir
    itself). Deployable consoles live under <repo>/nodes/local/<name>/.env. (Cloud
    connectors aren't deployed, so they never reach here.)"""
    if node_id == "pluto":
        return os.path.join(base_dir, ".env")
    return os.path.normpath(os.path.join(base_dir, "..", "nodes", "local", node_id, ".env"))


def discover_nodes(base_dir):
    """Discover the node roster ONCE at startup from <repo>/nodes/, keyed by dir name:

      nodes/local/<name>/  -- a pinged LAN node (console/host). Tagged _kind='local'.
      nodes/cloud/<name>/  -- an off-network connector (cloud drive, LLM agent,
                              DreameHome, Substack). Tagged _kind='cloud': never
                              pinged. Configured (a real .env present) -> shown;
                              placeholder (only .env.sample) -> 'unconfigured', so
                              it hides behind the same toggle as placeholder LAN
                              nodes. (The 'cloud' hub is virtual, synthesised in
                              _build_nodes -- no dir, like 'gateway'.)

    Each node's config comes from its dir's .env (configured) or, if absent, its
    .env.sample (an unconfigured placeholder slot). A dir with NEITHER is malformed
    -> fail fast. Returns {name: config} with cfg['_kind'] and cfg['_has_env']
    tagged. (pluto, the host, is added by the caller from the main pluto/.env.) This
    snapshot is the single source of truth; nothing rescans the filesystem after."""
    roster = {}
    nodes_root = os.path.normpath(os.path.join(base_dir, "..", "nodes"))
    for kind in ("local", "cloud"):
        kind_root = os.path.join(nodes_root, kind)
        if not os.path.isdir(kind_root):
            continue
        for name in sorted(os.listdir(kind_root)):
            d = os.path.join(kind_root, name)
            if name.startswith(".") or not os.path.isdir(d):
                continue
            env_f, sample_f = os.path.join(d, ".env"), os.path.join(d, ".env.sample")
            has_env = os.path.exists(env_f)
            if has_env:
                cfg = load_env(env_f)
            elif os.path.exists(sample_f):
                cfg = load_env(sample_f)   # placeholder identity; unconfigured
            else:
                print("\n  ERROR: node dir has no .env or .env.sample: %s\n" % d)
                sys.exit(1)
            cfg["_kind"]    = kind
            cfg["_has_env"] = has_env
            # a board that netboots: the dir holds the script that sends it a game (send.py "netboot")
            cfg["_netboot"] = os.path.isfile(os.path.join(d, "scripts", "netboot.py"))
            roster[name]    = cfg
    return roster


def parse_pico(value):
    """A PICO_<chipid> .env value -> a fields dict. Accepts the structured form
    'role=hid,conn=usb,managed=python' or the bare role shorthand 'hid'. (Mirrors
    pluto-pico-hub/propagate.py; the two packages can't share code.)"""
    value = (value or "").strip()
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        value = value[1:-1].strip()        # tolerate a quoted .env value
    if "=" not in value:
        return {"role": value} if value else {}
    out = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        k, _, v = part.partition("=")
        out[k.strip()] = v.strip()
    return out


def picos_from_env(cfg, fw_root=None):
    """Every PICO_<chipid>=... line in a node's .env -> a list the UI can render.

    Declared fields (role, conn, dev, baud) pass through verbatim -- NO assumed
    defaults, so what isn't declared reads as 'unspecified' rather than a fabricated
    'usb'. `deploy` is DERIVED, never declared: a board is pluto-deployed IFF its role
    has firmware here -- the exact condition propagate.py flashes on -- so the badge
    reflects what pluto ACTUALLY does, not a flag that can drift. '' when we can't see
    the firmware tree (a deployed node without the hub checkout). In .env declaration
    order (load_env preserves file order), so the UI mirrors the .env top-to-bottom."""
    out = []
    for k in cfg:
        if not k.startswith("PICO_"):
            continue
        spec = parse_pico(cfg[k])
        role = spec.get("role", "")
        deploy = ""
        if fw_root and role:
            deploy = "pluto" if os.path.exists(os.path.join(fw_root, role, "main.py")) else "pi"
        out.append({
            "chipid": k[len("PICO_"):],
            "alias":  spec.get("alias", ""),    # human label (sega, nintendo) -- the rename-in-Pluto handle
            "iface":  spec.get("iface", ""),    # USB profile the board presents: ps3 | switch | xinput ...
            "role":   role,
            "conn":   spec.get("conn", ""),     # usb | uart -- empty if not declared
            "dev":    spec.get("dev", ""),
            "baud":   spec.get("baud", ""),
            "deploy": deploy,                   # DERIVED: pluto (firmware present) | pi (local) | '' (unknown)
        })
    return out


# An HTTP /health probe hits a REAL server -- for a host:port node that's often a
# single-threaded MicroPython box (a Pico) that a 5s dashboard poll would choke. So
# cache each host:port result and only re-hit the device every HTTP_PROBE_TTL seconds;
# in between, every /nodes request reuses the cached up/down. ICMP stays per-request
# (it's free). Deliberately relaxed: a couple minutes of status lag on these nodes is
# an acceptable trade for barely touching the device. Keyed ip -> (checked_at, (up, os)).
HTTP_PROBE_TTL = 120.0
_http_probe_cache = {}


def probe(ip):
    """Reach a host and infer a coarse OS family from the reply TTL.

    More than a plain up/down ping: Linux/macOS/BSD stamp packets with a default
    TTL of 64, Windows 128, network gear 255. On a LAN (0-1 hops) that survives
    intact, so it's a free, zero-config OS hint — no agent, no SSH, no MAC trick
    (a MAC only identifies the NIC vendor, never the OS).

    If HOST_IP is host:port, does a TCP connect + GET /health instead of ICMP.
    The health endpoint returns 200 when the device is present, 503 when absent.
    No OS sniffing for port-based checks (returns None).

    Returns (up: bool, os: str|None) where os is 'linux' | 'windows' | None.
    Note TTL 64 can't tell Linux from macOS/BSD apart — it means "unix-like";
    on this network the remote unix nodes are the Linux consoles, and the macOS
    host is detected locally instead. The `.env` OS= var overrides when wrong.
    """
    if ":" in ip:
        now = time.time()
        cached = _http_probe_cache.get(ip)
        if cached and (now - cached[0]) < HTTP_PROBE_TTL:
            return cached[1]                 # reuse -- don't touch the device yet
        import http.client as _http
        host, _, port_s = ip.rpartition(":")
        result = (False, None)
        try:
            conn = _http.HTTPConnection(host, int(port_s), timeout=2)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            result = (resp.status == 200, None)
        except Exception:
            result = (False, None)
        finally:
            try: conn.close()
            except Exception: pass
        _http_probe_cache[ip] = (now, result)
        return result
    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", "1", ip],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            text=True,
        )
    except Exception:
        return False, None
    if result.returncode != 0:
        return False, None
    m   = re.search(r"ttl[=\s]*(\d+)", result.stdout, re.IGNORECASE)
    ttl = int(m.group(1)) if m else None
    if ttl is None:
        return True, None
    if ttl <= 64:
        return True, "linux"     # unix-like — the Linux consoles on this LAN
    if ttl <= 128:
        return True, "windows"
    return True, None            # ~255 = routers / network gear, no badge


def probe_many(ips):
    """Probe several hosts at once. Each probe() blocks up to ~2s on a down host,
    so doing them in series made /nodes take (down-hosts x 2s) -- the slow first
    render. One thread per ip collapses that to a single ~2s wait. Pure-stdlib
    threads (fine on the constrained nodes). Returns {ip: (up, os)}."""
    results = {}
    threads = []
    for ip in set(filter(None, ips)):
        def work(ip=ip):
            results[ip] = probe(ip)
        t = threading.Thread(target=work)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    return results


def _detect_os(env, fallback=None):
    """OS for a node: explicit `.env` override (OS= or PLATFORM=) wins, else the
    value sniffed from the probe. Set OS=native on a homebrew build to hide Tux."""
    return (env.get("OS", "").strip().lower()
            or env.get("PLATFORM", "").strip().lower()
            or fallback)


def load_env(path):
    config = {}
    if not os.path.exists(path):
        return config
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = v[1:-1]
            config[k.strip()] = v
    return config


# ── Client identity ──────────────────────────────────────────────────────────
# Who is a requester? Source IP -> known node (from the env HOST_IPs), else a
# User-Agent signature (closed system: one of each console), else "guest".
# Server-authoritative: the browser clients never set their own sender.

_UA_NODE_SIGNATURES = [
    ("nintendo wii",  "wii"),
    ("dreamcast",     "dc"),
    ("playstation 3", "ps3"),
]


def ip_to_node(roster, config, is_lab=False, lab_ip=""):
    """Build {ip: node_id} from the discovered roster. Localhost maps to the SELF
    instance -- 'lab' on the workspace, else 'pluto' (the C2) -- so QAing from the
    box you're running identifies you correctly. HOST_IP is always the C2; LAB_IP
    (when known) is the Lab, so the lab machine reads as 'lab' from either side."""
    self_id = "lab" if is_lab else "pluto"
    mapping = {"127.0.0.1": self_id, "::1": self_id}
    host_ip = config.get("HOST_IP", "").strip()
    if host_ip:
        mapping[host_ip] = "pluto"
    if lab_ip:
        mapping[lab_ip] = "lab"
    for name, cfg in roster.items():
        ip = cfg.get("HOST_IP", "").strip()
        if ip:
            mapping[ip] = name
    return mapping


def node_for_ua(ua):
    low = (ua or "").lower()
    for sig, node in _UA_NODE_SIGNATURES:
        if sig in low:
            return node
    return None


def _mention_index(roster, chat_config):
    """Chat mention maps from the LIVE roster: every node is taggable. A node's
    @handle defaults to its key; chat.json mentions.handles overrides it (e.g.
    dreame -> l40). Returns (by_id, to_node): {node_id: handle} and
    {'@handle': node_id} (lowercased). gateway/cloud are virtual and not in the
    roster, so the list is naturally just the real chat participants."""
    handles = (chat_config or {}).get("mentions", {}).get("handles", {})
    by_id   = {nid: handles.get(nid, nid) for nid in roster}
    to_node = {("@" + h).lower(): nid for nid, h in by_id.items()}
    return by_id, to_node


# ── Robutek drive: dev-only vacuum-replay -> emulator/console output ──────────
# The Pluto playback clock drives a controller Sink. The engine lives in api/drive/
# (controller + the dreame route->event adapter); it's imported lazily because the one
# working sink (KeyboardSink) needs pynput + macOS Accessibility -- so this whole
# feature degrades to a clean JSON error anywhere but the dev Mac.


# ── HDMI capture: the WHOLE point of the Claude source ────────────────────────
# Claude plays a console; to *see* what's happening it reads a still frame off the
# HDMI capture card. Claude is NOT allowed to start that capture itself -- Pluto owns
# the camera lifecycle, and that ownership IS the abstraction/safety boundary. The
# operator's GO starts a persistent ffmpeg with TWO outputs from one card: a rolling
# JPEG (dist/capture/latest.jpg, what Claude reads) AND a full-quality recording
# (dist/capture/<ts>/recording.mp4, for the YouTube cut). GO means GO: the stream runs
# until an explicit Stop -- there is NO staleness timeout, so a long WAIT pause can
# never silently kill a live recording.
#
# Each GO opens a SESSION: a timestamp-named dir dist/capture/<ts>/ holding that take's
# recording + its fresh coaching log (session.log). dist/capture/ is gitignored, so a
# throwaway test is deleted by its dir. The live singletons latest.jpg + state.flag
# stay flat (one active session at a time). state.flag is a tiny JSON
# {"state","ts","by","dir"} kill-switch anyone may write; a watchdog stops ffmpeg when
# it reads "stop" or when ffmpeg dies on its own.
_capture_lock  = threading.Lock()
_capture_state = {"proc": None, "thread": None, "stop": None, "device": None,
                  "started": 0.0, "session_dir": None, "session_ts": None,
                  "session_log": None, "rec_path": None}
_last_session_log = None   # persists across _capture_clear so GET /control/log stays valid after stop
# HARD PRIVACY RULE (paramount): capture is ONLY ever a real (non-camera) capture device,
# matched BY NAME -- the NAME is the guarantee, the index is NOT (it shifts between sessions,
# so "never index 0" was wrong and is gone). Prefer this card; never a camera/mic.
CAPTURE_DEVICE_NAME = os.environ.get("CAPTURE_DEVICE_NAME", "USB3 Video")

# NOGO KEYWORDS (user rule, 2026-06-21): the camera check applies to EVERY device -- any
# whose name contains one of these is NEVER a valid source, whatever CAPTURE_DEVICE_NAME
# says and whatever index it sits at. If every input is a camera, capture FAILS rather than
# ever falling back to one.
CAPTURE_NOGO_KEYWORDS = ("camera", "facetime", "built-in", "builtin", "microphone")
# Screen-grab inputs ("Capture screen N") are non-camera but they record the DESKTOP, not
# the console feed -- excluded from the auto-fallback so GO can never silently film the
# screen. (Set CAPTURE_ALLOW_SCREEN=1 to include them.)
CAPTURE_SCREEN_KEYWORDS = ("capture screen",)

def _capture_name_forbidden(dev_name):
    low = (dev_name or "").lower()
    return any(k in low for k in CAPTURE_NOGO_KEYWORDS)


# Resolved at import (NOT lazily): the atexit capture-stop runs during interpreter
# shutdown, when module globals like __file__ are already torn down -- computing it then
# raised NameError. Cache it now while __file__ is still live.
_REPO_DIST = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "dist"))


def _dist_dir():
    """Repo-root dist/ (gitignored) -- the build/byproduct drawer."""
    return _REPO_DIST


def _capture_dir():
    """dist/capture/ -- all live-capture artifacts namespaced under one dir (the
    rolling frame + the kill-switch flag), so dist/ stays tidy."""
    return os.path.join(_dist_dir(), "capture")


def _translations_root():
    """Root for translation STATE (each game's <game>/state.json + the project list).
    Config-driven via TRANSLATIONS_DIR in pluto/.env so it can point at a private,
    version-controlled backup repo instead of the gitignored dist/ drawer. Empty/unset
    defaults to dist/translations, so unchanged behaviour out of the box. ONLY the state
    relocates -- uploaded ROM binaries stay under dist/ (see _translate_upload_dir), never git."""
    cfg = getattr(Handler, "config", None) or {}
    return cfg.get("TRANSLATIONS_DIR", "").strip() or os.path.join(_dist_dir(), "translations")

def _translate_state_path(game):
    """<translations-root>/<game>/state.json -- translation pipeline state for a game."""
    return os.path.join(_translations_root(), game, "state.json")

def _translate_upload_dir(game):
    """dist/translations/uploads/<game>/ -- raw ROM files for a game (stay in dist, never git)."""
    return os.path.join(_dist_dir(), "translations", "uploads", game)


def _write_state_atomic(path, obj, backup=False):
    """Write the translation state to `path` so a crash/race/interrupt can NEVER
    leave a half-written, truncated or null-padded file. Writes a temp file in the
    same dir then os.replace()s it in (atomic on POSIX). With backup=True, snapshot
    the current file into a sibling backups/ dir first -- an endless stream of
    backups while the flow stabilises. Every state write MUST go through here; a
    plain open(path,"w")+json.dump is what corrupted state.json (truncate-then-write
    is not atomic)."""
    import tempfile, shutil
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    if backup and os.path.exists(path):
        bdir = os.path.join(d, "backups")
        try:
            os.makedirs(bdir, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            shutil.copy2(path, os.path.join(bdir, "state.%s.json" % ts))
        except OSError:
            pass  # a backup failure must never block the actual save
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _capture_frame_path(): return os.path.join(_capture_dir(), "latest.jpg")
def _capture_processed_path(): return os.path.join(_capture_dir(), "latest-processed.jpg")
def _capture_flag_path():  return os.path.join(_capture_dir(), "state.flag")


def _session_log_path():
    """The CURRENT take's coaching log (dist/capture/<ts>/session.log) once a session is
    open, else the last session's log so the UI stays consistent after stop. Falls back to
    a flat file only before the very first GO."""
    with _capture_lock:
        sl = _capture_state.get("session_log")
    return sl or _last_session_log or os.path.join(_capture_dir(), "session.log")


def _session_open():
    """Create dist/capture/<ts>/ for a new take; return (ts, dir, log_path, rec_path).
    Timestamp-only name (NOT game-named -- detecting the running game is error-prone)."""
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    d = os.path.join(_capture_dir(), ts)
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    # Keep dist/capture/latest-session -> <ts>/ so Claude always has a static tail target.
    link = os.path.join(_capture_dir(), "latest-session")
    try:
        if os.path.islink(link) or os.path.exists(link):
            os.remove(link)
        os.symlink(d, link)
    except OSError:
        pass
    slog = os.path.join(d, "session.log")
    global _last_session_log
    _last_session_log = slog
    return ts, d, slog, os.path.join(d, "recording.mp4")


def _flag_write(state, by):
    """Atomically write the kill-switch flag. state is 'go' | 'stop'. Carries the current
    session dir so readers (Claude, the UI) can find the take's log."""
    with _capture_lock:
        sdir = _capture_state.get("session_ts")
    rec = {"state": state, "ts": round(time.time(), 3), "by": by, "dir": sdir}
    try:
        os.makedirs(_capture_dir(), exist_ok=True)
        tmp = _capture_flag_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(rec))
        os.replace(tmp, _capture_flag_path())
    except OSError:
        pass
    return rec


def _flag_read():
    try:
        with open(_capture_flag_path(), encoding="utf-8") as f:
            return json.loads(f.read() or "{}")
    except (OSError, ValueError):
        return None


def _list_video_devices():
    """Parsed avfoundation VIDEO inputs as [(index, name)]. Read-only enumeration."""
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-f", "avfoundation",
             "-list_devices", "true", "-i", ""],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
        text = out.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("can't list capture devices (is ffmpeg installed?): %s" % exc)
    devs, in_video = [], False
    for line in text.splitlines():
        low = line.lower()
        if "avfoundation video devices" in low:
            in_video = True;  continue
        if "avfoundation audio devices" in low:
            in_video = False; continue
        if in_video:
            m = re.search(r"\[(\d+)\]\s+(.*\S)", line)
            if m:
                devs.append((m.group(1), m.group(2).strip()))
    return devs


def _capture_candidates():
    """Ordered acceptable capture devices [(index, name)]. HARD PRIVACY RULE: the camera
    check applies to EVERY device -- reject any whose name says camera/built-in/mic. The
    NAME is the only guarantee; the index shifts between sessions and is never trusted.
    Prefer the configured card name, then ANY other non-camera video input as recovery.
    If nothing non-camera is left (e.g. every input is a camera) raise -- capture never
    falls back to a camera."""
    allow_screen = os.environ.get("CAPTURE_ALLOW_SCREEN", "") == "1"
    def ok(n):
        low = (n or "").lower()
        if _capture_name_forbidden(n):
            return False
        if not allow_screen and any(k in low for k in CAPTURE_SCREEN_KEYWORDS):
            return False            # screen-grab records the desktop, not the console feed
        return True
    safe = [(i, n) for (i, n) in _list_video_devices() if ok(n)]
    want = CAPTURE_DEVICE_NAME.lower()
    cands = ([(i, n) for (i, n) in safe if n.lower() == want] +
             [(i, n) for (i, n) in safe if n.lower() != want])
    if not cands:
        raise ValueError("No non-camera capture device present. Stopping to protect your privacy.")
    return cands


def _capture_terminate(proc):
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except Exception:
            proc.kill()
    except Exception:
        pass


def _capture_clear(proc):
    with _capture_lock:
        if _capture_state.get("proc") is proc:
            _capture_state.update(proc=None, thread=None, stop=None, device=None,
                                  started=0.0, session_dir=None, session_ts=None,
                                  session_log=None, rec_path=None)


def _capture_running():
    with _capture_lock:
        proc = _capture_state.get("proc")
    return bool(proc and proc.poll() is None)


def _capture_watchdog(proc, stop):
    """Poll the kill-switch flag; stop ffmpeg when it dies on its own or the flag says
    'stop'. NO staleness timeout -- GO means GO, the stream runs until an explicit Stop
    (a long WAIT pause must never kill a live recording)."""
    while not stop.wait(3.0):
        if proc.poll() is not None:                 # ffmpeg exited by itself
            _flag_write("stop", "ffmpeg-exit")
            _capture_clear(proc)
            return
        flag = _flag_read()
        if flag is not None and flag.get("state") == "stop":
            _capture_terminate(proc)
            _capture_clear(proc)
            return


def _frame_processor(src, dst, stop):
    """Background thread: watches src (latest.jpg) for mtime changes and writes a
    contrast-boosted copy to dst (latest-processed.jpg). Stops when stop is set."""
    if not _PIL_OK:
        return
    last_mtime = 0.0
    while not stop.wait(0.3):
        try:
            mt = os.path.getmtime(src)
        except OSError:
            continue
        if mt <= last_mtime:
            continue
        last_mtime = mt
        try:
            img = Image.open(src).convert("RGB")
            img = img.resize((img.width // 4, img.height // 4), Image.LANCZOS)
            img = ImageOps.grayscale(img).convert("RGB")
            img = ImageEnhance.Brightness(img).enhance(2.2)
            img = ImageEnhance.Contrast(img).enhance(1.6)
            img.save(dst, "JPEG", quality=80)
        except Exception:
            pass


def _kindle_frame_bytes(width=None, quality=75, rotate=0):
    """E-ink render of the current capture frame: greyscale, scaled, histogram
    stretched. Deliberately NOT latest-processed.jpg -- that one is brightness x2.2
    for Reverse Animus's dark corridors (REVERSE-ANIMUS.md) and washes a normal game
    out to white on a Kindle. autocontrast stretches per frame instead, so a dark
    scene still lifts but a bright one keeps its highlights. Rendered on demand
    rather than written to disk, so it needs no second processor thread. Smaller
    width = less to decode and less panel to push, which is the whole game when the
    display is e-ink. None -> caller falls back to the raw frame."""
    if not _PIL_OK:
        return None
    try:
        img = Image.open(_capture_frame_path()).convert("RGB")
        # Rotate BEFORE scaling so `width` always means the width of the picture the
        # Kindle actually receives -- turning a 16:9 game sideways is what lets it
        # fill a portrait e-ink panel instead of letterboxing into a third of it.
        # PIL rotates counter-clockwise, so 90 = turned left.
        if rotate:
            img = img.rotate(rotate, expand=True)
        w = int(width or img.width // 2)
        w = max(160, min(img.width, w))
        h = max(1, int(img.height * w / float(img.width)))
        img = img.resize((w, h), Image.LANCZOS)
        img = ImageOps.grayscale(img)
        img = ImageOps.autocontrast(img, cutoff=2)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue()
    except Exception:
        return None


def _capture_try(name, frame, rec_path):
    """Start ffmpeg on ONE non-camera device (BY NAME, never index -- a name matches
    atomically inside ffmpeg and can't slide onto the camera between enumerate and launch)
    with TWO outputs: the rolling still Claude reads + the full-quality take recording.
    VERIFY it actually captures (the process stays up AND writes a FRESH frame within a
    short grace). On success leaves the live state + watchdog running and returns
    (True, ""); on failure terminates the process and returns (False, reason) so the caller
    can try the next device. Low-res by design (console video): 1280x720@10. Video only --
    no audio (the mic is forbidden by the privacy rule; dub game sound in post)."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
           "-f", "avfoundation", "-video_size", "1280x720", "-framerate", "10",
           "-pixel_format", "uyvy422", "-i", name,
           # output 1: the rolling still Claude reads (overwritten in place)
           "-map", "0:v", "-update", "1", "-y", frame,
           # output 2: the take recording (macOS hw encoder; ffmpeg finalises the mp4 on
           # terminate()'s grace, so an explicit Stop yields a clean, editable file)
           "-map", "0:v", "-c:v", "h264_videotoolbox", "-b:v", "6000k",
           "-pix_fmt", "yuv420p", "-y", rec_path]
    t0 = time.time()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        return False, "ffmpeg failed to start: %s" % exc
    captured = False
    deadline = t0 + 6.0   # a valid device opens + writes a frame in ~1-2s (avfoundation warm-up + encoder init); a bad/busy one exits fast
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, "ffmpeg exited (rc=%s)" % proc.returncode
        try:
            if os.path.getmtime(frame) >= t0:
                captured = True
                break
        except OSError:
            pass
        time.sleep(0.2)
    if not captured:
        _capture_terminate(proc)
        return False, "no frame produced in time"
    stop = threading.Event()
    with _capture_lock:
        _capture_state.update(proc=proc, stop=stop, device=name, started=time.time())
    _flag_write("go", "pluto-start")
    th = threading.Thread(target=_capture_watchdog, args=(proc, stop), daemon=True)
    with _capture_lock:
        _capture_state["thread"] = th
    th.start()
    processed = frame.replace("latest.jpg", "latest-processed.jpg")
    threading.Thread(target=_frame_processor, args=(frame, processed, stop), daemon=True).start()
    print("  [capture] started %s -> %s" % (name, frame))
    return True, ""


def _capture_start():
    """Start the persistent HDMI capture (idempotent). Opens a fresh SESSION (timestamp
    dir + recording + coaching log), tries each NON-camera device in turn (configured card
    first, then any other) and keeps the first that actually captures. Returns
    (ok, info|error_str)."""
    if _capture_running():
        _flag_write("go", "go-refresh")
        with _capture_lock:
            return True, {"running": True, "device": _capture_state["device"],
                          "reused": True, "session": _capture_state.get("session_ts")}
    try:
        cands = _capture_candidates()
    except ValueError as exc:
        return False, str(exc)
    frame = _capture_frame_path()
    try:
        os.makedirs(_capture_dir(), exist_ok=True)
    except OSError:
        pass
    ts, sdir, slog, rec_path = _session_open()
    with _capture_lock:
        _capture_state.update(session_ts=ts, session_dir=sdir,
                              session_log=slog, rec_path=rec_path)
    errors = []
    for idx, name in cands:
        ok, err = _capture_try(name, frame, rec_path)
        if ok:
            return True, {"running": True, "device": name, "frame": frame, "session": ts}
        errors.append("%s[%s]: %s" % (name, idx, err))
    with _capture_lock:                       # nothing captured -- drop the empty session
        _capture_state.update(session_ts=None, session_dir=None,
                              session_log=None, rec_path=None)
    return False, "no working capture device (tried %d) -> %s" % (len(cands), " | ".join(errors))


def _capture_stop(reason="manual"):
    with _capture_lock:
        proc = _capture_state.get("proc")
        stop = _capture_state.get("stop")
    if stop:
        stop.set()
    if proc:
        _capture_terminate(proc)
        _capture_clear(proc)
        print("  [capture] stopped (%s)" % reason)
    _flag_write("stop", reason)


atexit.register(lambda: _capture_stop("shutdown"))


def _mapping_lib():
    """Import the controller module for the mapping store (/mappings list + load). The
    DRIVE itself now runs in the separate pluto-drive service; Pluto keeps controller
    only for reading mappings. Lazy so the optional deps never load at API startup."""
    from drive import controller
    return controller




# ── Request handler ──────────────────────────────────────────────────────────

# --- OpenAPI docs (/docs) ---------------------------------------------------
# The non-Pluto APIs are documented by hand-written specs that ship with them.
# Pluto serves a Swagger UI over them, same-origin (so the urls dropdown needs no
# CORS). Each entry: (id, dropdown label, repo-relative path). The pre-commit drift
# guard (scripts/check_openapi_drift.py) keeps each spec matching its code. Pluto's
# own spec lands here in Phase B2.
OPENAPI_SPECS = [
    ("pluto",     "Pluto API",     "pluto/api/openapi.yaml"),
    ("translate", "Translate API", "pluto-translate/openapi.yaml"),
    ("pico-hub",  "Pico Hub API",  "pluto-pico-hub/openapi.yaml"),
    ("drive",     "Drive API",     "pluto-drive/openapi.yaml"),
]

_DOCS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>CPC APIs</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css"/>
  <style>body { margin: 0 }</style>
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-standalone-preset.js"></script>
  <script>
    window.ui = SwaggerUIBundle({
      urls: [%s],
      dom_id: "#swagger-ui",
      deepLinking: true,
      presets: [SwaggerUIBundle.presets.apis, SwaggerUIStandalonePreset],
      plugins: [SwaggerUIBundle.plugins.DownloadUrl],
      layout: "StandaloneLayout"
    });
  </script>
</body>
</html>"""


def _ssh_sh(host, script, *args, stdin=None):
    """Run a /bin/sh script on a node over SSH. -> (rc, output). Args land as $1.. ($0 is "_").
    Lives at module level because the card helpers outside _send_dest need it as well."""
    import shlex as _shlex
    r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", host,
                        "sh -c %s _ %s" % (_shlex.quote(script), " ".join(_shlex.quote(a) for a in args))],
                       stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
    return r.returncode, r.stdout.decode("utf-8", "replace")


def _ssh_sh_feed(host, script, *args, path, progress):
    """_ssh_sh with a local file fed to the script's stdin, calling progress(sent_bytes) after
    every chunk, so a long copy can say how far it got. -> (rc, output)."""
    import shlex as _shlex
    p = subprocess.Popen(["ssh", "-o", "ConnectTimeout=6", host,
                          "sh -c %s _ %s" % (_shlex.quote(script), " ".join(_shlex.quote(a) for a in args))],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    sent = 0
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(4 << 20), b""):
                p.stdin.write(chunk)
                sent += len(chunk)
                progress(sent)
        p.stdin.close()
    except BrokenPipeError:
        pass                                    # the remote side quit early: its output says why
    out = p.stdout.read()
    return p.wait(timeout=1800), out.decode("utf-8", "replace")


def _mb(n):
    """Bytes as a short human size for a message: 246MB, 3.3GB."""
    return "%.1fGB" % (n / 1024.0 ** 3) if n >= 1024 ** 3 else "%dMB" % (n // 1024 ** 2)


class Handler(http.server.BaseHTTPRequestHandler):
    config      = {}
    base_dir    = ""
    chat_config = {}
    consoles_config = {}  # config/consoles.json: canonical console namespace + node->console map
    node_roster = {}   # {name: cfg} discovered once at startup; the source of truth
    is_lab      = False  # this instance is the Lab (deploy engine present), not the C2
    lab_ip      = ""     # the Lab's address, when the C2 is told about it (LAB_IP)

    def log_message(self, format, *args):
        if "/deploy" in self.path:
            print("  [%s] %s" % (self.command, self.path))

    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if _is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Pragma", "no-cache")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _identify(self):
        """Resolve the requester's chat identity: source IP -> known node, else
        User-Agent signature, else 'guest'. Server-authoritative."""
        mapping = ip_to_node(self.__class__.node_roster, self.__class__.config)
        ip = self.client_address[0]
        if ip in mapping:
            return mapping[ip]
        return node_for_ua(self.headers.get("User-Agent", "")) or "guest"

    def _known_device(self):
        """The named node bound to the requester's source IP, or None for a
        guest. This is the authoritative half of identity -- it can't be spoofed
        by a client-supplied name."""
        mapping = ip_to_node(self.__class__.node_roster, self.__class__.config,
                             self.__class__.is_lab, self.__class__.lab_ip)
        return mapping.get(self.client_address[0])

    def _handle_whoami(self):
        """Tell the client whether its IP is a named device. If so it posts as
        that device (locked); otherwise it's a guest and picks its own display
        string client-side (localStorage). No server-side guest registry."""
        self._send(200, {"node": self._known_device()})

    def _serve_retro(self):
        """Serve the barebones retro-console chat page with the client config +
        the requester's identity inlined (no fetch, no build step)."""
        try:
            with open(_RETRO_HTML_PATH, "r") as f:
                html = f.read()
        except Exception:
            self._send(500, {"error": "retro.html missing"})
            return
        cfg  = self.__class__.chat_config or {}
        msgs = _get_messages(None)   # last 200 -- rendered once on load (light SSR)
        by_id, _ = _mention_index(self.__class__.node_roster, cfg)
        # The Wii page has no roster fetch / autocomplete, so we inline the full
        # reference and render it under the header: the flat tag list, and a per-node
        # command menu (handle + its verbs). Every verb is typeable even if not live
        # yet -- the server just replies out-of-office.
        handles = list(cfg.get("mentions", {}).get("base", [])) + \
                  sorted("@" + h for h in by_id.values())
        actions = [
            {"handle": "@" + by_id.get(nid, nid),
             "verbs":  [v.get("verb", "") for v in verbs]}
            for nid, verbs in cfg.get("nodeActions", {}).items()
        ]
        inlined = {
            "me":        self._identify(),
            "brand":     (self.__class__.config.get("NODE_NAME", "CPC") + (" Lab" if self.__class__.is_lab else " C2")),
            "primary":   self.__class__.config.get("UI_PRIMARY_COLOR", "") or "#1a1a1a",
            "secondary": self.__class__.config.get("UI_SECONDARY_COLOR", "") or "#888884",
            "handles":   handles,
            "actions":   actions,
            "messages":  msgs,
            "lastId":    msgs[-1]["id"] if msgs else 0,
        }
        blob = "<script>window.__CPC__ = %s;</script>" % json.dumps(inlined)
        body = html.replace("<!--CPC_CONFIG-->", blob).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)

    def _serve_kindle(self, query=""):
        """Serve the zero-JS retro frame-viewer page for e-ink browsers (Kindle):
        meta-refresh reloads the whole page every `?r=` seconds (default
        _KINDLE_REFRESH_SECS), so every value below is rendered server-side per
        request -- no fetch, no timers, nothing that depends on the on-device
        browser running JS at all."""
        try:
            with open(_KINDLE_HTML_PATH, "r") as f:
                page = f.read()
        except Exception:
            self._send(500, {"error": "kindle.html missing"})
            return
        # Refresh rate lives in the URL so the Kindle's own bookmark carries it.
        refresh = _KINDLE_REFRESH_SECS
        try:
            r = urllib.parse.parse_qs(query).get("r", [None])[0]
            if r is not None:
                refresh = max(_KINDLE_REFRESH_MIN, min(_KINDLE_REFRESH_MAX, int(r)))
        except (TypeError, ValueError):
            pass
        cfg = self.__class__.config
        brand = cfg.get("NODE_NAME", "CPC") + (" Lab" if self.__class__.is_lab else " C2")
        primary = cfg.get("UI_PRIMARY_COLOR", "") or "#1a1a1a"

        with _capture_lock:
            proc = _capture_state.get("proc")
            running = bool(proc and proc.poll() is None)
            device = _capture_state.get("device")
        # The picture is an MJPEG stream, not a reloaded still: one connection, and a
        # frame is pushed only when the capture actually changes. fps/w pass straight
        # through so they can be tuned from the Kindle's own bookmark.
        qs = urllib.parse.parse_qs(query or "")
        src = "/control/frame/kindle/stream"
        extra = []
        for k in ("fps", "w", "rot", "q"):
            v = (qs.get(k, [""])[0] or "").strip()
            if v:
                extra.append("%s=%s" % (k, urllib.parse.quote(v, safe="")))
        if extra:
            src += "?" + "&".join(extra)

        # Chrome costs panel space, and the panel is the point -- so it is OFF unless
        # explicitly asked for (?chrome=1), for when you want to read the state.
        head_html, foot_html = "", ""
        if (qs.get("chrome", [""])[0] or "").strip() in ("1", "true", "yes"):
            head_html = '<div id="hd"><span style="color:%s">%s</span>%s</div>' % (
                html.escape(primary), html.escape(brand),
                (" &nbsp; " + html.escape(device)) if device else "")
            try:
                age_s = int(time.time() - os.path.getmtime(_capture_frame_path()))
                age   = ("%ss" % age_s) if age_s < 60 else ("%sm" % (age_s // 60))
                state = "LIVE" if running else "PAUSED"
            except OSError:
                age, state = "never", "NO SIGNAL"
            foot_html = '<div id="status">%s &middot; frame %s old</div>' % (state, age)

        page = page.replace("<!--CPC_REFRESH-->", str(refresh))
        page = page.replace("<!--CPC_TITLE-->", html.escape(brand))
        page = page.replace("<!--CPC_SRC-->", src)
        page = page.replace("<!--CPC_HEAD-->", head_html)
        page = page.replace("<!--CPC_FOOT-->", foot_html)
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)

    def _dreame_repo(self):
        """Absolute path to the dreamehome-client repo (DREAME_CLIENT_PATH or default)."""
        cfg = self.__class__.config
        default = os.path.normpath(os.path.join(self.__class__.base_dir, "..", "..", "dreamehome-client"))
        return cfg.get("DREAME_CLIENT_PATH", "").strip() or default

    def _dreame_history(self, sync=False):
        routes = os.path.join(self._dreame_repo(), "routes.json")
        # On an explicit refresh (sync) with a live session, pull incrementally via
        # the lib -- only new cleans download a route -- and refresh the cache. A
        # plain load (or any failure) just reads the cached file.
        if sync and dreame_session.is_authenticated():
            try:
                live = dreame_session.sync_history(routes)
                if live is not None:
                    return live
            except Exception:
                pass
        if os.path.exists(routes):
            try:
                with open(routes, encoding="utf-8") as f:
                    return json.load(f).get("sessions", [])
            except Exception:
                return []
        return []

    def _serve_dreame(self):
        """Robutek tab state: live device state + history. History is the cached
        routes.json on a plain load; on ?sync=1 (the refresh button) it's re-pulled
        live via the logged-in client (incremental) and the cache is refreshed."""
        authed = dreame_session.is_authenticated()
        device = dreame_session.state() if authed else None
        error = None
        if authed and device is None:
            # session went stale / device unreachable
            authed = False
            error = "session expired -- please log in again"
        sync = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query).get("sync", ["0"])[0] == "1"
        self._send(200, {
            "authenticated": authed,
            "device":  device,
            "history": self._dreame_history(sync=sync),
            "updated": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "error":   error,
        })

    def _handle_dreame_login(self):
        """POST /dreame/login {region, username, password | secondary_key}.
        Allowed from the local network (loopback + RFC-1918), not just the box
        itself -- on a trusted home LAN it's reasonable to sign in from a phone or
        another machine. Credentials are used once and never stored or logged.
        Caveat: the API is plain HTTP, so they cross the LAN in the clear.

        A host where the dreamehome client isn't importable (not installed and no
        checkout) can't log in, so it says so plainly instead of failing later."""
        if not dreame_session.available(self._dreame_repo()):
            self._send(503, {"authenticated": False,
                             "error": "the dreamehome client isn't installed on this host."})
            return
        if not _is_lan_ip(self.client_address[0]):
            self._send(403, {"authenticated": False,
                             "error": "login is allowed only from your local network"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body   = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "invalid json"})
            return

        region   = str(body.get("region", "")).strip()
        username = str(body.get("username", "")).strip()
        password = body.get("password") or ""
        sec_key  = str(body.get("secondary_key", "")).strip()
        if not region:
            self._send(400, {"authenticated": False, "error": "region is required"})
            return

        ok, err = dreame_session.login(
            self._dreame_repo(), region=region,
            username=username or None, password=password or None,
            secondary_key=sec_key or None)
        if not ok:
            self._send(401, {"authenticated": False, "error": err or "login failed"})
            return
        self._send(200, {"authenticated": True, "device": dreame_session.state()})

    def _handle_dreame_logout(self):
        if not _is_lan_ip(self.client_address[0]):
            self._send(403, {"error": "only from your local network"})
            return
        dreame_session.logout()
        self._send(200, {"authenticated": False})

    def _serve_docs(self):
        """Swagger UI over the non-Pluto specs; the urls dropdown switches APIs."""
        urls = ", ".join('{name: "%s", url: "/docs/%s.yaml"}' % (label, sid)
                         for sid, label, _ in OPENAPI_SPECS)
        body = (_DOCS_HTML % urls).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _serve_openapi(self, spec_id):
        """Serve one spec file same-origin: the repo layout (dev), else the flat
        specs/ dir payload_server ships (prod)."""
        match = next((s for s in OPENAPI_SPECS if s[0] == spec_id), None)
        base  = self.__class__.base_dir
        cands = ([os.path.join(os.path.dirname(base), match[2]),
                  os.path.join(base, "specs", spec_id + ".yaml")] if match else [])
        for cand in cands:
            if os.path.isfile(cand):
                with open(cand, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/yaml")
                self.send_header("Content-Length", str(len(body)))
                self._cors_headers()
                self.end_headers()
                self.wfile.write(body)
                return
        self._send(404, {"error": "no such spec"})

    # Route manifest = the documented API surface, kept matching openapi.yaml by the
    # pre-commit drift guard (scripts/check_openapi_drift.py). Pluto's dispatch has
    # bespoke per-route arg handling, so -- unlike the node APIs -- this is a manifest
    # BESIDE the dispatch, not table-driven: add/rename/remove a route in do_GET/
    # do_POST/do_PUT below -> update this set AND openapi.yaml or the commit fails.
    API_ROUTES = {
        ("GET", "/retro"), ("GET", "/kindle"), ("GET", "/dreame"), ("GET", "/nodes"),
        ("GET", "/connections"), ("GET", "/whoami"), ("GET", "/messages"),
        ("GET", "/deploy/{node}/stream"),
        ("GET", "/mappings"), ("GET", "/mappings/{source}"), ("GET", "/mappings/{source}/{target}"),
        ("GET", "/wiimote/engine"), ("POST", "/wiimote/engine"),
        ("GET", "/services/{node}"), ("POST", "/services/{node}/{service}/{op}"),
        ("GET", "/control/config"),
        ("GET", "/control/signal"), ("GET", "/control/capture"), ("GET", "/control/log"),
        ("GET", "/control/frame"), ("GET", "/control/frame/processed"),
        ("GET", "/control/frame/kindle"), ("GET", "/control/frame/kindle/stream"),
        ("GET", "/roomba-ai"), ("GET", "/roomba-ai/state"),
        ("GET", "/roomba-ai/face/stream"), ("GET", "/roomba-ai/face"),
        ("GET", "/roomba-ai/audio/next"), ("GET", "/roomba-ai/audio/live"),
        ("GET", "/roomba-ai/voice/live"),
        ("GET", "/control/google/lens"), ("GET", "/control/google/config"),
        ("GET", "/control/google/latest"),
        ("GET", "/translate/projects"), ("GET", "/translate/systems"), ("GET", "/translate/games"),
        ("GET", "/translate/extract"), ("GET", "/translate/sources"), ("GET", "/translate/meta"),
        ("GET", "/translate/{game}/textures"), ("GET", "/translate/{game}"),
        ("GET", "/catalogue"), ("GET", "/catalogue/sync/stream"), ("GET", "/catalogue/saves/stream"), ("GET", "/catalogue/search"), ("GET", "/catalogue/{system}/send/stream"), ("GET", "/catalogue/missing-covers"), ("GET", "/catalogue/physical-only"), ("GET", "/catalogue/deleted"), ("GET", "/catalogue/favourites"), ("GET", "/catalogue/hardware"),
        ("GET", "/catalogue/{system}"),
        ("GET", "/catalogue/{system}/cover/{game}"),
        ("GET", "/docs"), ("GET", "/docs/{spec}.yaml"),
        ("GET", "/homebrew"), ("GET", "/homebrew/stream"), ("PUT", "/homebrew/params"), ("POST", "/homebrew/stop"), ("POST", "/homebrew/forget"), ("POST", "/homebrew/open"), ("POST", "/homebrew/start"), ("POST", "/homebrew/favourite"), ("POST", "/homebrew/releases/refresh"), ("GET", "/homebrew/decomp"), ("GET", "/homebrew/badge"),
        ("POST", "/messages"), ("POST", "/dreame/login"), ("POST", "/dreame/logout"),
        ("POST", "/control/signal"), ("POST", "/control/capture"),
        ("POST", "/control/listen"), ("POST", "/roomba-ai/audio"),
        ("POST", "/roomba-ai/face"), ("POST", "/roomba-ai/audio/pcm"),
        ("POST", "/roomba-ai/voice/pcm"),
        ("POST", "/control/capture/grab"), ("POST", "/control/google/lens"),
        ("POST", "/control/google/translate"), ("POST", "/control/google/translate-last"),
        ("POST", "/workspace/{node}"), ("POST", "/config/open"), ("POST", "/native/{node}/{action}"),
        ("POST", "/sd/{node}"), ("POST", "/catalogue/{system}/favourite"), ("POST", "/catalogue/{system}/favourite-system"), ("POST", "/catalogue/{system}/label"), ("POST", "/catalogue/{system}/kind"), ("POST", "/catalogue/{system}/open"),
        ("POST", "/catalogue/{system}/cover/{game}"), ("POST", "/catalogue/{system}/play"),
        ("POST", "/catalogue/{system}/send"), ("POST", "/catalogue/{system}/scan/{node}"), ("POST", "/catalogue/{system}/forget"), ("POST", "/catalogue/{system}/delete"),
        ("POST", "/translate/run"), ("POST", "/translate/open"), ("POST", "/translate/delete"),
        ("POST", "/translate/upload"), ("POST", "/translate/{game}"),
        ("PUT", "/translate/{game}"),
    }

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        parts  = parsed.path.strip("/").split("/")

        if parsed.path == "/retro":
            self._serve_retro()

        elif parsed.path == "/kindle":

            self._serve_kindle(parsed.query)

        # Typed by hand on a phone keyboard, so tolerate the trailing slash a
        # browser adds. The rest of the API is exact-match and stays that way.
        elif parsed.path in ("/roomba-ai", "/roomba-ai/"):
            self._serve_roomba_ai()

        elif parsed.path == "/roomba-ai/face":
            self._handle_roomba_ai_face_still()

        elif parsed.path == "/roomba-ai/face/stream":
            self._handle_roomba_ai_face_stream(parsed.query)

        elif parsed.path == "/roomba-ai/voice/live":
            self._handle_roomba_ai_voice_live()

        elif parsed.path == "/roomba-ai/audio/live":
            self._handle_roomba_ai_audio_live()

        elif parsed.path == "/roomba-ai/audio/next":
            self._handle_roomba_ai_audio_next(parsed.query)

        elif parsed.path in ("/roomba-ai/state", "/roomba-ai/state/"):
            self._send(200, fxos_listen.state())

        elif parsed.path == "/dreame":
            self._serve_dreame()

        elif parsed.path == "/nodes":
            self._send(200, self._build_nodes())

        elif parsed.path == "/connections":
            self._send(200, self._build_connections())

        elif parsed.path == "/homebrew":
            self._send(200, {"items": self._homebrew_items()})
        elif parsed.path == "/homebrew/badge":
            # a decomp's progress badge (badges/progress.svg): an image, for the item's header
            try:
                with open(homebrew.badge_file(self._repo_root(), (urllib.parse.parse_qs(parsed.query).get("path") or [""])[0]), "rb") as f:
                    data = f.read()
            except ValueError as e:
                self._send(404, {"error": str(e)})
            else:
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-cache")
                self._cors_headers()
                self.end_headers()
                self.wfile.write(data)

        elif parsed.path == "/homebrew/decomp":
            # one decomp's levels: its repo-relative folder (the item's sibling, named in config.json)
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                self._send(200, homebrew.decomp_levels(self._repo_root(), (qs.get("path") or [""])[0],
                                                       (qs.get("refresh") or [""])[0] == "1"))
            except ValueError as e:
                self._send(404, {"error": str(e)})

        elif parsed.path == "/homebrew/stream":
            self._handle_homebrew_stream(urllib.parse.parse_qs(parsed.query))


        elif parsed.path == "/control/config":
            self._send(200, self._build_control_config())

        elif parsed.path == "/whoami":
            self._handle_whoami()

        elif parsed.path == "/messages":
            qs    = urllib.parse.parse_qs(parsed.query)
            since = qs.get("since", [None])[0]
            try:
                since = int(since) if since is not None else None
            except ValueError:
                since = None
            self._send(200, _get_messages(since))

        elif parsed.path == "/catalogue":
            self._send(200, {"systems": catalogue.systems(self._catalogue_root())})

        elif parsed.path == "/catalogue/sync/stream":
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_catalogue_sync_stream((qs.get("system") or ["*"])[0])

        elif parsed.path == "/catalogue/saves/stream":
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_catalogue_saves_stream((qs.get("system") or ["*"])[0])

        elif len(parts) == 4 and parts[0] == "catalogue" and parts[2] == "send" and parts[3] == "stream":
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_catalogue_send_stream(urllib.parse.unquote(parts[1]), {
                "node": (qs.get("node") or [""])[0], "all": (qs.get("all") or [""])[0] in ("1", "true"),
                "path": (qs.get("path") or [""])[0] or None,
                "from": (qs.get("from") or [""])[0] or None})
        elif parsed.path == "/catalogue/search":
            qs = urllib.parse.parse_qs(parsed.query)
            self._send(200, catalogue.search(self._catalogue_root(), (qs.get("q") or [""])[0]))
        elif parsed.path == "/catalogue/missing-covers":
            self._send(200, catalogue.missing_covers(self._catalogue_root()))
        elif parsed.path == "/catalogue/hardware":
            self._send(200, catalogue.hardware_list(self._catalogue_root()))
        elif parsed.path == "/catalogue/physical-only":
            self._send(200, catalogue.physical_only(self._catalogue_root()))
        elif parsed.path == "/catalogue/deleted":
            self._send(200, catalogue.deleted_games(self._catalogue_root()))
        elif parsed.path == "/catalogue/favourites":
            self._send(200, catalogue.favourite_games(self._catalogue_root()))

        elif len(parts) == 2 and parts[0] == "catalogue":
            self._handle_catalogue_system(parts[1])

        elif len(parts) == 4 and parts[0] == "catalogue" and parts[2] == "cover":
            self._handle_catalogue_cover(urllib.parse.unquote(parts[1]), urllib.parse.unquote(parts[3]))

        elif len(parts) == 3 and parts[0] == "deploy" and parts[2] == "stream":
            self._handle_deploy_stream(parts[1])

        elif parts and parts[0] == "mappings":
            self._handle_mappings(parts)

        elif parsed.path == "/wiimote/engine":
            self._handle_wiimote_engine()
        elif parsed.path == "/openjvs/map":
            self._handle_openjvs_map((urllib.parse.parse_qs(parsed.query).get("game") or [""])[0])
        elif len(parts) == 2 and parts[0] == "services":
            self._handle_services(parts[1])

        elif parsed.path == "/control/signal":
            self._handle_control_signal_get()

        elif parsed.path == "/control/capture":
            self._handle_capture_status()

        elif parsed.path == "/control/log":
            self._handle_control_log_get()

        elif parsed.path == "/control/frame":
            self._handle_control_frame()

        elif parsed.path == "/control/frame/processed":
            self._handle_control_frame_processed()

        elif parsed.path == "/control/frame/kindle":
            self._handle_control_frame_kindle()

        elif parsed.path == "/control/frame/kindle/stream":
            self._handle_control_frame_kindle_stream(parsed.query)

        elif parts[:1] == ["camera"] and len(parts) >= 3 and parts[2] == "stream":
            self._handle_camera_stream(parts[1])
        elif parts[:1] == ["camera"] and len(parts) >= 3 and parts[2] == "audio":
            self._handle_camera_audio(parts[1])

        elif parsed.path == "/control/google/lens":
            self._handle_control_lens_get()
        elif parsed.path == "/control/google/config":
            self._handle_control_lens_config()
        elif parsed.path == "/control/google/latest":
            self._handle_control_lens_latest()

        elif parsed.path == "/translate/projects":
            self._handle_translate_projects()
        elif parsed.path == "/translate/systems":
            self._handle_translate_systems()
        elif parts[:2] == ["translate", "games"]:
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_translate_games((qs.get("system") or [""])[0])
        elif parts[:2] == ["translate", "extract"]:
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_translate_extract((qs.get("path") or [""])[0],
                                           (qs.get("file") or [""])[0])
        elif parts[:2] == ["translate", "sources"]:
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_translate_sources((qs.get("path") or [""])[0])
        elif parts[:2] == ["translate", "meta"]:
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_translate_meta((qs.get("path") or [""])[0])
        elif len(parts) == 3 and parts[0] == "translate" and parts[2] == "textures":
            self._handle_translate_textures(parts[1])
        elif len(parts) == 2 and parts[0] == "translate":
            self._handle_translate_get(parts[1])

        elif parsed.path == "/docs":
            self._serve_docs()
        elif parts[:1] == ["docs"] and len(parts) == 2 and parts[1].endswith(".yaml"):
            self._serve_openapi(parts[1][:-5])

        else:
            self._send(404, {"error": "not found"})

    def _handle_services(self, node_id):
        """GET /services/<node> -> the node's declared services, with live state.

        The list is declared by the NODE (nodes/local/<node>/services.json), so this
        never knows what any node runs. Nothing is gated on reachability: a node that
        is off still lists everything it has, all 'unknown', so the drawer shows what
        a node CARRIES even when it cannot be asked -- the same rule the rest of the
        drawer follows."""
        services = node_services.load(self.__class__.base_dir, node_id)
        if not services:
            self._send(200, {"node": node_id, "services": []})
            return
        _, out = self._node_ssh(node_id, node_services.status_argv(services),
                                timeout=20, connect_timeout=6)
        self._send(200, {"node": node_id,
                         "services": node_services.parse_status(services, out)})

    def _handle_wiimote_engine(self, body=None):
        """GET/POST /wiimote/engine -- the Pi hub's Wii Remote engine (WIIMOTE_ENGINE_PORT),
        passed through: GET = its status, POST {action, ...} = pair / stop / session. The
        panel talks to the API and not to the Pi, so a browser that may not reach the LAN
        (macOS local network permission) still works. Only these panel calls come this way:
        the remote's buttons and aim go from the Pi bridge to the Pi's own sinks."""
        cfg = (self.__class__.node_roster or {}).get("pi") or {}
        host = (cfg.get("HOST_IP") or "").strip()
        port = (cfg.get("WIIMOTE_ENGINE_PORT") or "").strip()
        if not host or not port:
            self._send(404, {"ok": False, "error": "the pi node has no HOST_IP / WIIMOTE_ENGINE_PORT"}); return
        url = "http://%s:%s/engine" % (host, port)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            req = Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
            reply = json.loads(urlopen(req, timeout=5).read().decode("utf-8"))
        except HTTPError as exc:
            self._send(exc.code, {"ok": False, "error": "the engine answered %d" % exc.code}); return
        except Exception as exc:
            self._send(502, {"ok": False, "error": "engine unreachable from Pluto (is the Pi hub running?): %s" % exc}); return
        self._send(200, reply)

    def _handle_openjvs_map(self, want=""):
        """GET /openjvs/map[?game=<name>] -> {node, current, games, game, rows}: the game maps
        OpenJVS has (games/), the one it runs (current = the mode its service was started in,
        else DEFAULT_GAME in its config), and the
        rows of `game` -- the one asked for, else the current one -- with every INCLUDE
        resolved. Read over SSH from the node that declares the openjvs service (services.json:
        declared where it RUNS). READ ONLY: asking for a game only shows it."""
        node = next((n for n in sorted(self.__class__.node_roster or {})
                     if node_services.find(node_services.load(self.__class__.base_dir, n), "openjvs")), None)
        if not node:
            self._send(404, {"error": "no node declares an openjvs service"}); return

        def read(path):
            rc, out = self._node_ssh(node, ["cat", path], timeout=20, connect_timeout=6)
            if rc != 0:
                raise RuntimeError((out.strip().splitlines() or ["rc %d" % rc])[-1])
            return out
        try:
            rc, mode = self._node_ssh(node, ["cat", node_services.mode_path("openjvs")], timeout=20, connect_timeout=6)
            current = (mode.strip() if rc == 0 else "") or openjvs_gamemap.default_game(read(openjvs_gamemap.CONFIG))
            rc, out = self._node_ssh(node, ["ls", "-1", openjvs_gamemap.GAMES], timeout=20, connect_timeout=6)
            if rc != 0:
                raise RuntimeError((out.strip().splitlines() or ["rc %d" % rc])[-1])
        except Exception as exc:
            self._send(502, {"node": node, "error": "could not read OpenJVS on %s: %s" % (node, exc)}); return
        games = sorted(n.strip() for n in out.splitlines() if n.strip() and not n.startswith("."))
        if want and want not in games:
            self._send(404, {"node": node, "error": "OpenJVS on %s has no game map %r" % (node, want)}); return
        game = want or current
        rows = openjvs_gamemap.resolve(game, lambda name: read("%s/%s" % (openjvs_gamemap.GAMES, name))) if game else []
        self._send(200, {"node": node, "current": current, "games": games, "game": game, "rows": rows})

    def _handle_service_op(self, node_id, service_id, op, mode=""):
        """POST /services/<node>/<service>/<op>[?mode=<value>] -- op is start, stop or restart;
        mode is one of the values the service declares, applied by start and restart.

        Both the op and the unit are resolved against the node's own declaration, so
        a request can only ever act on a service that node published: the unit name
        on the systemctl line comes from the file, never from the URL. Replies in the
        drawer's usual shape ({ok, lines}) and reports the state it ended in, which is
        the honest answer to "did that work" -- a unit can exit 0 and still die."""
        if op not in node_services.OPS:
            self._send(400, {"ok": False, "error": "unknown op '%s'" % op,
                             "lines": ["ERROR op must be one of: " + ", ".join(node_services.OPS)]})
            return
        services = node_services.load(self.__class__.base_dir, node_id)
        service = node_services.find(services, service_id)
        if not service:
            self._send(404, {"ok": False, "error": "node '%s' declares no service '%s'" % (node_id, service_id),
                             "lines": ["ERROR no such service on this node"]})
            return
        if mode and not node_services.has_mode(service, mode):
            self._send(400, {"ok": False, "error": "%s declares no mode '%s'" % (service_id, mode),
                             "lines": ["ERROR no such mode on this service"]})
            return
        rc, out = self._node_ssh(node_id, node_services.op_argv(service, op, mode),
                                 timeout=60, connect_timeout=6)
        _, after = self._node_ssh(node_id, node_services.status_argv([service]),
                                  timeout=20, connect_timeout=6)
        state = node_services.parse_status([service], after)[0]["state"]
        lines = [l for l in (out or "").splitlines() if l.strip()]
        shown = " (mode %s)" % mode if mode and op != "stop" else ""
        lines.append("%s %s%s -> %s" % (op, service["unit"], shown, state))
        ok = (rc == 0) and (state == "inactive" if op == "stop" else state == "active")
        self._send(200, {"ok": ok, "node": node_id, "service": service_id,
                         "op": op, "state": state, "lines": lines})

    def _handle_mappings(self, parts):
        """RESTful mapping store, organised by event-source dir -- the dir IS the
        filter (no query params, no DB). Mappings are reusable engine config:
          GET /mappings                   -> {source: [targets]}   (overview)
          GET /mappings/<source>          -> {"source":..., "targets":[...], "kinds":{t: kind}}
          GET /mappings/<source>/<target> -> the mapping JSON
        """
        try:
            controller = _mapping_lib()
        except Exception:
            self._send(200, {} if len(parts) < 3 else {"error": "mapping lib unavailable"})
            return
        if len(parts) == 1:
            self._send(200, {s: controller.list_targets(s) for s in controller.list_sources()})
        elif len(parts) == 2:
            # `kinds` lets a caller tell a drive scheme (roomba verbs) from a pad scheme
            # without guessing from the filename. Under the gamepad source a mapping is
            # named after the CONTROLLER ("8bitdo", "dreamcast"), so the old
            # name-starts-with-roomba convention cannot classify them.
            targets = controller.list_targets(parts[1])
            kinds = {}
            for t in targets:
                try:
                    kinds[t] = controller.load_mapping(parts[1], t).get("kind") or ""
                except Exception:
                    kinds[t] = ""
            self._send(200, {"source": parts[1], "targets": targets, "kinds": kinds})
        else:
            try:
                self._send(200, controller.load_mapping(parts[1], parts[2]))
            except Exception:
                self._send(404, {"error": "no mapping %s/%s" % (parts[1], parts[2])})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        parts  = parsed.path.strip("/").split("/")

        if parsed.path == "/messages":
            self._handle_post_message()
        elif parsed.path == "/wiimote/engine":
            body = self._read_json_body()
            if body is not None:
                self._handle_wiimote_engine(body)
        elif len(parts) == 4 and parts[0] == "services":
            self._handle_service_op(parts[1], parts[2], parts[3],
                                    (urllib.parse.parse_qs(parsed.query).get("mode") or [""])[0])
        elif parsed.path == "/control/listen":
            self._handle_control_listen()
        elif parsed.path == "/roomba-ai/audio":
            self._handle_roomba_ai_audio()
        elif parsed.path == "/roomba-ai/face":
            self._handle_roomba_ai_face()
        elif parsed.path == "/roomba-ai/audio/pcm":
            self._handle_roomba_ai_pcm()
        elif parsed.path == "/roomba-ai/voice/pcm":
            self._handle_roomba_ai_voice()
        elif parsed.path == "/dreame/login":
            self._handle_dreame_login()
        elif parsed.path == "/dreame/logout":
            self._handle_dreame_logout()
        elif parsed.path == "/homebrew/releases/refresh":
            # fetch the GitHub releases (and their download counts) again instead of the cached copy
            homebrew.refresh_releases()
            self._send(200, {"items": self._homebrew_items()})
        elif parsed.path == "/homebrew/stop":
            item_id = (urllib.parse.parse_qs(parsed.query).get("id") or [""])[0]
            stopped = homebrew.stop(item_id)
            if not stopped and item_id.endswith("/port"):       # no build running: stop the port on Batocera
                item = homebrew.find(self._repo_root(), item_id)
                if item and item.get("port"):
                    stopped = self._stop_port(item)
            self._send(200, {"stopped": stopped})
        elif parsed.path == "/homebrew/forget":
            # the terminal tab was closed: drop the finished job's kept console (a running one stays)
            item_id = (urllib.parse.parse_qs(parsed.query).get("id") or [""])[0]
            self._send(200, {"forgotten": homebrew.forget_job(item_id)})
        elif parsed.path == "/homebrew/favourite":
            item_id = (urllib.parse.parse_qs(parsed.query).get("id") or [""])[0]
            body = self._read_json_body()
            if body is not None:
                if not homebrew.find(self._repo_root(), item_id):
                    self._send(404, {"error": "no such homebrew item"})
                else:
                    catalogue.set_homebrew_favourite(self._catalogue_root(), item_id, bool(body.get("on")))
                    self._send(200, {"ok": True})
        elif parsed.path == "/homebrew/start":
            self._handle_homebrew_start((urllib.parse.parse_qs(parsed.query).get("id") or [""])[0])
        elif parsed.path == "/homebrew/open":
            qs = urllib.parse.parse_qs(parsed.query)
            item = homebrew.find(self._repo_root(), (qs.get("id") or [""])[0])
            if not item:
                self._send(404, {"error": "no such homebrew item"})
            elif (qs.get("output") or [""])[0] == "1":                       # the last build's folder
                out = homebrew.last_output(item["id"])
                if not out:
                    self._send(400, {"error": "nothing built yet: run Build first"})
                else:
                    open_path(os.path.dirname(out["path"]))
                    self._send(200, {"opened": os.path.dirname(out["path"])})
            else:
                open_path(os.path.join(self._repo_root(), item["path"]))
                self._send(200, {"opened": item["path"]})
        elif parsed.path == "/control/signal":
            self._handle_control_signal()
        elif parsed.path == "/control/capture":
            body = self._read_json_body()
            if body is not None:
                self._handle_capture(body)
        elif len(parts) == 2 and parts[0] == "workspace":
            self._handle_open(action=parts[0], target_node=parts[1])
        elif parsed.path == "/control/google/lens":
            self._handle_control_lens_post()
        elif parsed.path == "/control/google/translate":
            self._handle_control_lens_translate()
        elif parsed.path == "/control/google/translate-last":
            self._handle_control_lens_translate_last()
        elif parsed.path == "/control/capture/grab":
            self._handle_control_capture_grab()
        elif parsed.path == "/config/open":
            self._handle_open_config()
        elif len(parts) == 2 and parts[0] == "sync":
            self._handle_sync(parts[1])
        elif len(parts) == 2 and parts[0] == "sd":
            self._handle_sd_backup(parts[1])
        elif len(parts) == 4 and parts[0] == "catalogue" and parts[2] == "cover":
            self._handle_catalogue_cover_upload(urllib.parse.unquote(parts[1]), urllib.parse.unquote(parts[3]))
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "send":
            body = self._read_json_body()
            if body is not None:
                self._handle_catalogue_send(parts[1], body)
        elif len(parts) == 4 and parts[0] == "catalogue" and parts[2] == "scan":
            body = self._read_json_body()
            if body is not None:
                self._handle_catalogue_scan_post(parts[1], parts[3], body)
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "delete":
            body = self._read_json_body()
            if body is not None:
                self._handle_catalogue_delete(parts[1], str(body.get("game", "")), str(body.get("node", "")), str(body.get("path", "")))
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "forget":
            body = self._read_json_body()
            if body is not None:
                self._handle_catalogue_forget(parts[1], str(body.get("game", "")), str(body.get("node", "")), str(body.get("path", "")))
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "play":
            body = self._read_json_body()
            if body is not None:
                self._handle_catalogue_play(parts[1], str(body.get("path", "")), str(body.get("node") or "lab"))
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "open":
            body = self._read_json_body()
            if body is not None:
                self._handle_catalogue_open(parts[1], str(body.get("path", "")))
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "label":
            body = self._read_json_body()
            if body is not None:
                catalogue.set_label(self._catalogue_root(), parts[1], str(body.get("game", "")), str(body.get("label") or ""))
                self._send(200, {"ok": True})
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "kind":
            body = self._read_json_body()
            if body is not None:
                try:
                    kind = catalogue.set_kind(self._catalogue_root(), parts[1],
                                              str(body.get("game", "")), str(body.get("kind") or "game"))
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)}); return
                self._send(200, {"ok": True, "kind": kind})
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "favourite-system":
            body = self._read_json_body()
            if body is not None:
                catalogue.set_system_favourite(self._catalogue_root(), parts[1], bool(body.get("on")))
                self._send(200, {"ok": True})
        elif len(parts) == 3 and parts[0] == "catalogue" and parts[2] == "favourite":
            body = self._read_json_body()
            if body is not None:
                catalogue.set_favourite(self._catalogue_root(), parts[1], str(body.get("game", "")), bool(body.get("on")))
                self._send(200, {"ok": True})
        elif len(parts) == 3 and parts[0] == "native":
            self._handle_native(parts[1], parts[2])
        elif parsed.path == "/translate/run":
            self._handle_translate_run()
        elif parsed.path == "/translate/open":
            self._handle_translate_open()
        elif parsed.path == "/translate/delete":
            self._handle_translate_delete()
        elif parsed.path == "/translate/upload":
            self._handle_translate_upload()
        elif parts[:2] == ["translate", "measure"]:
            qs = urllib.parse.parse_qs(parsed.query)
            self._handle_translate_measure((qs.get("path") or [""])[0], (qs.get("file") or [""])[0])
        elif len(parts) == 2 and parts[0] == "translate":
            self._handle_translate_put(parts[1])
        else:
            self._send(404, {"error": "not found"})

    def do_PUT(self):
        parsed = urllib.parse.urlparse(self.path)
        parts  = parsed.path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "translate":
            self._handle_translate_put(parts[1])
        elif parsed.path == "/homebrew/params":
            self._handle_homebrew_params(urllib.parse.parse_qs(parsed.query))
        else:
            self._send(404, {"error": "not found"})

    # ── Message handler ──────────────────────────────────────────────────────

    def _handle_post_message(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body   = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "invalid json"})
            return

        # Identity rule: "you are a named device, or you are just a string."
        # A request from a known device IP is authoritatively that device and
        # cannot be spoofed. Everyone else is a guest -- we trust the client's
        # chosen display string (the SPA keeps it in localStorage), falling back
        # to a UA signature, then "guest". No server-side guest registry.
        device = self._known_device()
        if device:
            sender = device
        else:
            sender = (str(body.get("sender", "")).strip()
                      or node_for_ua(self.headers.get("User-Agent", ""))
                      or "guest")[:32]
        text = str(body.get("text", "")).strip()

        if not text:
            self._send(400, {"error": "text is required"})
            return

        msg = _new_message(sender, text)
        self._send(201, msg)

        # Generalised mention dispatch: EVERY node is taggable (@handle). Each
        # mentioned node responds per its kind -- claude converses, @l40 runs a
        # vacuum verb, and any other action-bearing node that isn't wired up yet
        # posts an out-of-office reply (claude's broke-mode gag, generalised).
        _, to_node = _mention_index(self.__class__.node_roster, self.__class__.chat_config)
        low = text.lower()
        for token, node_id in to_node.items():
            if token in low:
                self._dispatch_mention(node_id, sender, text)

    def _dispatch_mention(self, node_id, sender, text):
        """Route a tagged node. claude = conversational bot; dreame = vacuum verbs;
        any other node with declared nodeActions but no live handler = out-of-office."""
        if node_id == "claude":
            if _bot_enabled():
                threading.Thread(target=_bot_reply, args=(list(_messages),),
                                 daemon=True).start()
            return
        if node_id == "dreame":
            self._maybe_vacuum(sender, text)
            return
        actions = (self.__class__.chat_config or {}).get("nodeActions", {}).get(node_id)
        if not actions:
            return
        verbs  = [a.get("verb", "") for a in actions]
        tokens = text.lower().split()
        hit    = next((v for v in verbs if v and v in tokens), None)
        if hit:
            # A real command. This branch is the server-side hook where each handler
            # lives (modular: route (node_id, hit) into api/modules/<service>/). Built
            # ones run; the rest reply not-implemented -- the chat message IS the UX.
            if node_id == "substack" and hit == "post":
                # everything after the "@handle post" prefix is the content
                # (first line -> title, rest -> body); newlines preserved.
                rest = text.strip()
                first = rest.split(None, 1)
                if first and first[0].startswith("@"):       # drop a leading @mention
                    rest = first[1] if len(first) > 1 else ""
                vparts = rest.split(None, 1)
                content = vparts[1] if len(vparts) > 1 and vparts[0].lower() == hit else ""
                creds = self.__class__.node_roster.get("substack", {})
                threading.Thread(target=_substack_post, args=(creds, content), daemon=True).start()
                return
            if node_id == "megadrive" and hit == "text":
                # everything after "@megadrive text " is the message (like substack post)
                rest  = text.strip()
                first = rest.split(None, 1)
                if first and first[0].startswith("@"):
                    rest = first[1] if len(first) > 1 else ""
                vparts  = rest.split(None, 1)
                content = vparts[1] if len(vparts) > 1 and vparts[0].lower() == hit else ""
                if content:
                    pi_cfg = self.__class__.node_roster.get("pi", {})
                    threading.Thread(target=_datalink_send, args=(pi_cfg, content), daemon=True).start()
                return
            if node_id == "dropbox" and hit == "cloud":
                threading.Thread(target=_dropbox_dispatch,
                                 args=(hit, text, self.__class__.node_roster,
                                       self.__class__.consoles_config), daemon=True).start()
                return
            if hit == "run-script":
                action = next((a for a in actions if a.get("verb") == "run-script"), None)
                script_name = action.get("script") if action else None
                if script_name:
                    repo_root   = os.path.dirname(self.__class__.base_dir)
                    script_path = os.path.join(repo_root, "nodes", "local", node_id, "scripts", script_name + ".sh")
                    def _run(nid=node_id, path=script_path, name=script_name):
                        if not os.path.exists(path):
                            _new_message(nid, "script not found: %s" % path)
                            return
                        try:
                            result = subprocess.run(["bash", path], capture_output=True, text=True, timeout=60)
                            out = (result.stdout + result.stderr).strip()
                            _new_message(nid, out if out else "%s: done." % name)
                        except subprocess.TimeoutExpired:
                            _new_message(nid, "%s timed out." % name)
                        except Exception as e:
                            _new_message(nid, "%s failed: %s" % (name, e))
                    threading.Thread(target=_run, daemon=True).start()
                    return
            if hit == "open-link":
                action = next((a for a in actions if a.get("verb") == "open-link"), None)
                url   = action.get("url")   if action else None
                label = action.get("desc")  if action else None
                credit = action.get("credit") if action else None
                parts = []
                if label: parts.append(label)
                if url:   parts.append(url)
                if credit: parts.append("(%s)" % credit)
                _new_message(node_id, " — ".join(parts) if parts else "no URL configured.")
                return
            _new_message(node_id, "'%s' is not implemented yet." % hit)
        else:
            # tagged with no command -> list what this node can do (discoverable,
            # mirrors @l40's verb hint -- a friendly defence against a bare mention)
            _new_message(node_id, "I can: %s. Tag me with one." % ", ".join(verbs))

    def _maybe_vacuum(self, sender, text):
        """Handle an @l40 chat command: run a verb, reply as the vacuum ('dreame').

        No sender gating: this is a LAN tool for a young project (the operator is
        a 'guest' too), status is read-only, and the control verbs aren't wired
        yet anyway. Reintroduce an allowlist if this ever leaves the local network.
        """
        verb = vacuum.parse_command(text)
        if not verb:
            _new_message("dreame", vacuum.VERB_HINT)
            return

        def work():
            # Route through the cloud session the Robutek tab holds (the L40 disables
            # its local API, so there's no local path). Read verbs ('status') work;
            # control verbs report that the cloud command endpoint isn't decoded yet.
            ok, msg = dreame_session.command(verb)
            print("  [vacuum] %s by %s -> %s (%s)" % (verb, sender, "ok" if ok else "fail", msg))
            _new_message("dreame", msg)

        threading.Thread(target=work, daemon=True).start()

    # ── Existing handlers (unchanged) ─────────────────────────────────────────

    def _handle_sync(self, node_id):
        """Sync button (node drawer). Two nodes are wired, both Pluto-orchestrated and
        both reporting to chat: batocera (mirror of /userdata/saves -> Dropbox + ledger),
        ps3 (savedata over webMAN's FTP) and vmu (BACKUP ONLY -- reads the card via the Pi
        hub and uploads its saves; it never writes to the VMU). Others report not built --
        the button shows everywhere, the API gates per node."""
        if node_id == "batocera":
            # Immediate echo so the click has feedback in the feed (the mirror runs in
            # the background and posts its summary when done).
            _new_message("dropbox", "backing up batocera saves to cloud...")
            threading.Thread(target=_sync_batocera, args=(self.__class__.node_roster,),
                             daemon=True).start()
            self._send(200, {"ok": True, "message": "batocera backup started -- watch the chat feed."})
        elif node_id == "ps3":
            _new_message("dropbox", "reading the PS3's saves over FTP and backing them up...")
            threading.Thread(target=_sync_ps3,
                             args=(self.__class__.node_roster, None, None, self._ftp_client(timeout=120)),
                             daemon=True).start()
            self._send(200, {"ok": True, "message": "ps3 backup started -- watch the chat feed."})
        elif node_id == "vmu":
            # Same shape as batocera: echo now, the backup posts its summary when done.
            _new_message("dropbox", "reading the VMU and backing it up to cloud...")
            threading.Thread(target=_sync_vmu_to_cloud, args=(self.__class__.node_roster,),
                             daemon=True).start()
            self._send(200, {"ok": True, "message": "vmu backup started -- watch the chat feed."})
        else:
            # Honest gate: the button shows on every node; unbuilt ones say so in chat
            # (same "the chat message IS the UX" model the other node replies use).
            _new_message(node_id, "backup is not wired for %s yet." % node_id)
            self._send(200, {"ok": True, "message": "not implemented"})

    def _handle_sd_backup(self, node_id):
        """SD back-up button -- separate from 'Back up saves' on purpose: different
        precondition (the card must be in the Pi) and a different failure mode."""
        cfg = self.__class__.node_roster.get(node_id) or {}
        if not (cfg.get("SD_LABEL") or "").strip():
            self._send(200, {"ok": False, "error": "%s has no SD_LABEL" % node_id}); return
        _new_message("dropbox", "reading %s's SD card and backing it up to cloud..." % node_id)
        threading.Thread(target=_sd_backup,
                         args=(node_id, self.__class__.node_roster, self.__class__.consoles_config),
                         daemon=True).start()
        self._send(200, {"ok": True, "message": "%s SD backup started -- watch the chat feed." % node_id})

    # Unmounting a card for real, in one place. NOT `umount -l`: a lazy unmount detaches the
    # mountpoint at once and finishes the real work later, so it says "safe to pull" while the
    # data may be unflushed AND the exFAT dirty flag still up -- Linux and macOS ignore that
    # flag, SAROO's own reader does not and the cart stops booting. So: sync, umount, then PROVE
    # it is gone and read the volume flags back (offset 106; bit 1 = dirty). od, not xxd: the Pi
    # hub has no xxd. A label is looked up with blkid -L (a space in it, "WII GAMES", is escaped in
    # /dev/disk/by-label) and its mountpoint drops what is not a letter, digit, - or _, as the scan's does.
    SD_UMOUNT = (
        'for l in "$@"; do d=$(sudo blkid -L "$l" 2>/dev/null); k=$(printf %s "$l" | tr -cd "A-Za-z0-9_-"); '
        '[ -b "$d" ] || { echo "$l is not in the hub"; continue; }; '
        'if ! grep -q "^$d " /proc/self/mounts; then echo "$l was not mounted"; continue; fi; '
        'sync; if ! sudo umount "$d" 2>/dev/null; then sleep 2; sudo umount "$d" 2>/dev/null; fi; '
        'if grep -q "^$d " /proc/self/mounts; then echo "WARN $l is busy, still mounted"; continue; fi; '
        # The dirty flag lives at offset 106 of an exFAT volume ONLY. On a FAT32 card (the
        # EverDrive's) that offset is ordinary data, so reading it there says nothing.
        't=$(sudo blkid -s TYPE -o value "$d" 2>/dev/null); '
        'if [ "$t" = exfat ]; then '
        'f=$(sudo dd if=$d bs=1 skip=106 count=1 2>/dev/null | od -An -tu1 | tr -d " \n"); '
        'case "$f" in 2|3|6|7) echo "WARN $l unmounted but still marked dirty: run fsck" ;; '
        '*) echo "$l unmounted cleanly: safe to pull" ;; esac; '
        'else echo "$l unmounted cleanly: safe to pull"; fi; '
        # Re-arm the trigger. systemd leaves an automount unit "failed (Result: unmounted)"
        # once its filesystem goes away under it, and the path then stops mounting on demand:
        # the card became unbrowsable until someone restarted the unit by hand.
        'u=$(systemd-escape -p --suffix=automount "/mnt/cpc-sd/$k" 2>/dev/null); '
        '[ -n "$u" ] && sudo systemctl restart "$u" 2>/dev/null; '
        'systemctl is-active "$u" >/dev/null 2>&1 || echo "WARN $l will not automount again: $u is $(systemctl is-active "$u" 2>/dev/null)"; '
        'done')

    # Repair for a card the console reads itself (SAROO's cart): the same sync + umount as SD_UMOUNT, then
    # fsck on the unmounted volume -- fsck.exfat clears a dirty flag a cut-off write left up -- then the flag
    # read back, so the answer is what the cart will see. FAT32 (EverDrive) gets fsck.fat. exfatprogs'
    # exit code: 0 clean, 1 errors fixed, anything else is not fixed.
    SD_REPAIR = (
        'for l in "$@"; do d=$(sudo blkid -L "$l" 2>/dev/null); k=$(printf %s "$l" | tr -cd "A-Za-z0-9_-"); '
        '[ -b "$d" ] || { echo "$l is not in the hub"; continue; }; '
        'if grep -q "^$d " /proc/self/mounts; then '
        'sync; if ! sudo umount "$d" 2>/dev/null; then sleep 2; sudo umount "$d" 2>/dev/null; fi; '
        'if grep -q "^$d " /proc/self/mounts; then echo "WARN $l is busy, still mounted: nothing repaired"; continue; fi; '
        'echo "$l unmounted"; fi; '
        't=$(sudo blkid -s TYPE -o value "$d" 2>/dev/null); '
        'case "$t" in '
        'exfat) o=$(sudo fsck.exfat -p "$d" 2>&1); r=$?; '
        'case "$r" in 0) echo "$l: no errors found" ;; 1) echo "$l: errors found and fixed" ;; '
        '*) echo "WARN $l: fsck could not fix it (rc $r): $(printf %s "$o" | tail -n 2 | tr "\n" " ")" ;; esac ;; '
        'vfat) o=$(sudo fsck.fat -a "$d" 2>&1); r=$?; '
        'case "$r" in 0) echo "$l: no errors found" ;; 1) echo "$l: errors found and fixed" ;; '
        '*) echo "WARN $l: fsck could not fix it (rc $r): $(printf %s "$o" | tail -n 2 | tr "\n" " ")" ;; esac ;; '
        '*) echo "WARN $l is $t: nothing to repair here" ;; esac; '
        'if [ "$t" = exfat ]; then '
        'f=$(sudo dd if=$d bs=1 skip=106 count=1 2>/dev/null | od -An -tu1 | tr -d " \n"); '
        'case "$f" in 2|3|6|7) echo "WARN $l is still marked dirty" ;; *) echo "$l is not marked dirty: safe to pull" ;; esac; fi; '
        'u=$(systemd-escape -p --suffix=automount "/mnt/cpc-sd/$k" 2>/dev/null); '
        '[ -n "$u" ] && sudo systemctl restart "$u" 2>/dev/null; '
        'done')

    # What is on a card, for the terminal: each top-level entry, and the files inside each
    # folder with their sizes. Read-only (the automount mounts it on first access). A
    # two-digit folder with no disc.* is a GDEMU slot a failed send left half-written.
    SD_LIST = (
        'for l in "$@"; do m=/mnt/cpc-sd/$(printf %s "$l" | tr -cd "A-Za-z0-9_-"); '
        'if ! ls "$m" >/dev/null 2>&1 || ! mountpoint -q "$m"; then echo "WARN $l is not in the hub"; continue; fi; '
        'echo "$l: $(df -h "$m" | awk "NR==2{print \\$3\\" used of \\"\\$2}")"; '
        'for e in "$m"/*; do [ -e "$e" ] || continue; b=${e##*/}; '
        'if [ -d "$e" ]; then n=""; [ -f "$e/name.txt" ] && n="  $(head -n1 "$e/name.txt")"; echo "$b/$n"; '
        'find "$e" -maxdepth 1 -type f ! -name ".*" -printf "%s %f\\n" | sort -k2 | '
        'while read s f; do echo "    $f  $(numfmt --to=iec "$s")"; done; '
        'case "$b" in [0-9][0-9]) ls "$e"/disc.* >/dev/null 2>&1 || echo "WARN $b/ is incomplete: no disc.gdi or disc.cdi" ;; esac; '
        'else echo "$b  $(numfmt --to=iec "$(stat -c %s "$e")")"; fi; done; done')

    def _handle_native(self, node_id, action):
        """A node's NATIVE-system action (e.g. the Wii's homebrew flash / game library),
        as opposed to its Linux side (SSH deploy / SMB). Batocera: quit-game (stop the
        running emulator) and restart-es (restart EmulationStation, which also drops any
        launches ES queued while a game ran). Any node with an SD card (SD_LABEL): unmount-sd,
        so the card can be pulled -- the Pi hub mounts a card on insert and keeps it mounted,
        which is what makes it browsable, and list-sd, what is on it. A PS2 drive on the hub (PS2_HDD_HOST): eject-hdd. Anything else isn't built yet -- we surface the
        capability in the drawer and let the API say so honestly, rather than hide it."""
        if action == "list-sd":
            cfg = (self.__class__.node_roster or {}).get(node_id) or {}
            labels = [l.strip() for l in (cfg.get("SD_LABEL") or "").split(",") if l.strip()]
            if not labels:
                self._send(400, {"ok": False, "error": "%s has no SD card (SD_LABEL)" % node_id}); return
            if catalogue.card_busy(labels):
                self._send(200, {"ok": False, "lines": ["a job is using this card: click List again when it is done"],
                                 "error": "a job is using this card"}); return
            rc, out = self._node_ssh("pi", ["sh", "-c", self.SD_LIST, "list"] + labels,
                                     timeout=60, connect_timeout=5)
            if rc != 0:
                self._send(502, {"ok": False, "error": (out.strip()[-200:] or "rc %d" % rc)}); return
            lines = [l for l in out.splitlines() if l.strip()]
            print("  [NATIVE:%s] list-sd: %d lines" % (node_id, len(lines)))
            self._send(200, {"ok": True, "lines": lines}); return
        if action == "repair-sd":
            # GDEMU only: delete half-written slots, renumber the rest, rebuild openMenu's list
            cfg = (self.__class__.node_roster or {}).get(node_id) or {}
            if catalogue_send.strategy_for(cfg, node_id) == "sd":
                labels = [l.strip() for l in (cfg.get("SD_LABEL") or "").split(",") if l.strip()]
                if catalogue.card_busy(labels):
                    self._send(200, {"ok": False, "lines": ["a job is using this card: click Repair again when it is done"],
                                     "error": "a job is using this card"}); return
                rc, out = self._node_ssh("pi", ["sh", "-c", self.SD_REPAIR, "repair"] + labels,
                                         timeout=600, connect_timeout=5)
                if rc != 0:
                    self._send(502, {"ok": False, "error": (out.strip()[-200:] or "rc %d" % rc)}); return
                lines = [l for l in out.splitlines() if l.strip()]
                print("  [NATIVE:%s] repair-sd: %s" % (node_id, " | ".join(lines)))
                self._send(200, {"ok": not any(l.startswith("WARN") for l in lines), "lines": lines,
                                 "error": next((l for l in lines if l.startswith("WARN")), "")}); return
            if catalogue_send.strategy_for(cfg, node_id) != "gdemu":
                self._send(200, {"ok": False,
                                 "error": "native '%s' for %s is not implemented yet" % (action, node_id)}); return
            # Repair answers when it is done, so it cannot say "waiting" while it waits: a send
            # holding the card is answered at once instead of hanging the button for minutes
            if catalogue_send.gdemu_busy():
                self._send(200, {"ok": False, "lines": ["a send to the GDEMU card is running: "
                                                        "click Repair again when it is done"],
                                 "error": "a send to the GDEMU card is running"}); return
            lines = []
            try:
                card = self._send_dest("gdemu", node_id, cfg, "dreamcast", ctx_emit=lines.append)
                catalogue_send.gdemu_repair(card, lines.append)
            except Exception as exc:
                lines.append("ERROR " + str(exc))
                print("  [NATIVE:%s] repair-sd: %s" % (node_id, " | ".join(lines)))
                self._send(502, {"ok": False, "lines": lines, "error": str(exc)}); return
            print("  [NATIVE:%s] repair-sd: %s" % (node_id, " | ".join(lines)))
            self._send(200, {"ok": True, "lines": lines}); return
        if action == "delete-slot":
            # GDEMU only: delete one slot by number; the repair (gaps closed, openMenu's list rebuilt) follows
            cfg = (self.__class__.node_roster or {}).get(node_id) or {}
            if catalogue_send.strategy_for(cfg, node_id) != "gdemu":
                self._send(200, {"ok": False,
                                 "error": "native '%s' for %s is not implemented yet" % (action, node_id)}); return
            body = self._read_json_body()
            if body is None:
                return
            try:
                slot = int(body.get("slot"))
            except (TypeError, ValueError):
                self._send(400, {"ok": False, "error": "slot must be a number"}); return
            if slot < 1 or slot > 99 or slot == int(catalogue_send.GDEMU_MENU):
                self._send(400, {"ok": False, "error": "slot %s is not a game slot (01 is openMenu)" % slot}); return
            if catalogue_send.gdemu_busy():
                self._send(200, {"ok": False, "lines": ["a send to the GDEMU card is running: "
                                                        "click Delete again when it is done"],
                                 "error": "a send to the GDEMU card is running"}); return
            lines = []
            try:
                card = self._send_dest("gdemu", node_id, cfg, "dreamcast", ctx_emit=lines.append)
                catalogue_send.gdemu_repair(card, lines.append, drop=[slot])
            except Exception as exc:
                lines.append("ERROR " + str(exc))
                print("  [NATIVE:%s] delete-slot: %s" % (node_id, " | ".join(lines)))
                self._send(502, {"ok": False, "lines": lines, "error": str(exc)}); return
            print("  [NATIVE:%s] delete-slot: %s" % (node_id, " | ".join(lines)))
            self._send(200, {"ok": True, "lines": lines}); return
        if action == "unmount-sd":
            cfg = (self.__class__.node_roster or {}).get(node_id) or {}
            labels = [l.strip() for l in (cfg.get("SD_LABEL") or "").split(",") if l.strip()]
            if not labels:
                self._send(400, {"ok": False, "error": "%s has no SD card (SD_LABEL)" % node_id}); return
            if catalogue.card_busy(labels):
                self._send(200, {"ok": False, "lines": ["a job is using this card: click Unmount again when it is done"],
                                 "error": "a job is using this card"}); return
            rc, out = self._node_ssh("pi", ["sh", "-c", self.SD_UMOUNT, "unmount"] + labels,
                                     timeout=60, connect_timeout=5)
            if rc != 0:
                self._send(502, {"ok": False, "error": (out.strip()[-200:] or "rc %d" % rc)}); return
            lines = [l for l in out.splitlines() if l.strip()]
            print("  [NATIVE:%s] unmount-sd: %s" % (node_id, " | ".join(lines)))
            self._send(200, {"ok": not any(l.startswith("WARN") for l in lines), "lines": lines,
                             "error": next((l for l in lines if l.startswith("WARN")), "")}); return
        if action == "eject-hdd":
            # the PS2 drive on the hub: ps2hdd.py eject (refuses while a send is writing)
            host = self._ps2_hub(node_id)
            if not host:
                self._send(400, {"ok": False, "error": "%s has no drive on the hub (PS2_HDD_HOST)" % node_id}); return
            r = subprocess.run(["ssh", "-o", "ConnectTimeout=5", host, "sudo -n python3 %s eject" % self.PS2_HUB_SCRIPT],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
            lines = [l for l in r.stdout.splitlines() if l.strip()]
            print("  [NATIVE:%s] eject-hdd: %s" % (node_id, " | ".join(lines)))
            self._send(200, {"ok": r.returncode == 0, "lines": lines,
                             "error": "" if r.returncode == 0 else (lines[-1] if lines else "rc %d" % r.returncode)}); return
        if node_id == "batocera" and action in ("quit-game", "restart-es"):
            script = (self._BATOCERA_QUIT + 'echo quit') if action == "quit-game" else \
                     'curl -s -m 10 http://127.0.0.1:1234/restart >/dev/null; echo restarting'
            if not self._boot_lock.acquire(blocking=False):
                self._send(409, {"ok": False, "error": "a boot is in progress"}); return
            try:
                rc, out = self._node_ssh("batocera", ["sh", "-c", script], timeout=45, connect_timeout=5)
            finally:
                self._boot_lock.release()
            if rc != 0:
                self._send(502, {"ok": False, "error": (out.strip()[-200:] or "rc %d" % rc)}); return
            print("  [NATIVE:batocera] %s" % action)
            self._send(200, {"ok": True}); return
        self._send(200, {"ok": False,
                         "error": "native '%s' for %s is not implemented yet" % (action, node_id)})

    def _handle_open(self, action, target_node):
        # CODE button — open WORKSPACE_PATH (the source checkout) in the IDE. This
        # runs on the API host, so it's host-local by nature: only meaningful when
        # Pluto runs on your workstation, not headless on the box. (SMB shares are
        # opened client-side in the browser, never here.)
        path = self.__class__.config.get("WORKSPACE_PATH", "").strip()
        if not path:
            self._send(400, {"error": "WORKSPACE_PATH not configured"})
            return
        path = os.path.expanduser(path)
        print("  [OPEN:%s] -> %s" % (action, path))
        open_path(path)
        self._send(200, {"status": "opened", "path": path, "target": target_node})

    def _handle_open_config(self):
        # Open a config dir on the API host — the dev-friendly way to edit config in your
        # own IDE instead of an in-drawer form. Lab-only by nature: the dir + a GUI live
        # on the workstation. Optional POST body {"sub": "mappings/dreame"} opens that
        # subdir (the Control rail's "open mapping dir"); no body opens config/ itself.
        # `sub` is path-traversal guarded to stay under config/.
        sub = ""
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length:
                sub = (json.loads(self.rfile.read(length)) or {}).get("sub", "") or ""
        except (ValueError, json.JSONDecodeError):
            sub = ""
        root = os.path.join(self.__class__.base_dir, "config")
        path = os.path.normpath(os.path.join(root, sub)) if sub else root
        if os.path.commonpath([root, path]) != root:   # refuse to escape config/
            self._send(400, {"error": "bad path"})
            return
        print("  [OPEN:config] -> %s" % path)
        open_path(path)
        self._send(200, {"status": "opened", "path": path})

    def _read_json_body(self):
        """Parse a JSON request body, or send 400 and return None."""
        try:
            length = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "invalid json"})
            return None

    def _handle_control_signal(self):
        """POST /control/signal {state, source, target, mapping, role}. The coaching
        channel + GO/WAIT: GO opens the session + rolls capture FIRST (so GO is the first
        line of that take's log), then every message appends one JSONL line to the CURRENT
        take's coaching log (dist/capture/<ts>/session.log). WAIT/free-text only log.
        Claude (tailing the take log) interprets; only GO has a side effect."""
        body = self._read_json_body()
        if body is None:
            return
        # Free-form on purpose: the client sends whatever -- the "go"/"wait"/"look" keys
        # from the buttons, or free-text coaching from the input ("too far", "left?").
        state = str(body.get("state", "")).strip()
        if not state:
            self._send(400, {"error": "empty message"})
            return
        resp = {"ok": True, "state": state}
        if state == "go":               # GO opens the session BEFORE we log, so GO lands in it
            ok, info = _capture_start()
            resp["capture"] = info if ok else {"error": info}
        rec = {"ts": round(time.time(), 3),
               "iso": datetime.now().isoformat(timespec="seconds"),
               "state": state,
               "role": str(body.get("role", "")) or ("system" if state in ("go", "wait", "look") else "operator"),
               "source": str(body.get("source", "")) or None,
               "target": str(body.get("target", "")) or None,
               "mapping": str(body.get("mapping", "")) or None,
               "by": self._identify()}
        try:
            with open(_session_log_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as exc:
            self._send(200, {"ok": False, "error": "log write failed: %s" % exc})
            return
        print("  [control] %s (%s)" % (state[:60], rec["by"] or "?"))
        self._send(200, resp)

    def _handle_control_signal_get(self):
        """GET /control/signal -> the latest logged WAIT/GO record (or null). A cheap
        point-read of the current take log's tail."""
        last = None
        try:
            with open(_session_log_path(), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        last = line
        except OSError:
            last = None
        rec = None
        if last:
            try:
                rec = json.loads(last)
            except ValueError:
                rec = None
        self._send(200, {"latest": rec})

    def _handle_capture(self, body):
        """POST /control/capture {action}. start (idempotent, = what GO triggers) | stop.
        Pluto owns the capture lifecycle so Claude can't reach start. GO means GO: the
        only way to end capture is an explicit stop (no keepalive, no staleness)."""
        action = str(body.get("action", "")).strip()
        if action == "start":
            ok, info = _capture_start()
            if ok:
                resp = {"ok": True}
                resp.update(info)
                self._send(200, resp)
            else:
                self._send(200, {"ok": False, "error": info})
        elif action == "stop":
            _capture_stop("stop-button")
            self._send(200, {"ok": True, "running": False})
        else:
            self._send(400, {"error": "unknown capture action"})

    def _handle_capture_status(self):
        """GET /control/capture -> {running, device, started, session, recording, flag,
        frame_mtime}."""
        with _capture_lock:
            proc = _capture_state.get("proc")
            info = {"running": bool(proc and proc.poll() is None),
                    "device": _capture_state.get("device"),
                    "started": _capture_state.get("started") or None,
                    "session": _capture_state.get("session_ts"),
                    "recording": bool(_capture_state.get("rec_path"))}
        info["flag"] = _flag_read()
        # Surfaced so a degraded render is visible from the API too, not just the
        # boot log -- false means the frame routes are serving raw, unprocessed frames.
        info["pil"] = _PIL_OK
        try:
            info["frame_mtime"] = round(os.path.getmtime(_capture_frame_path()), 3)
        except OSError:
            info["frame_mtime"] = None
        self._send(200, info)

    def _handle_control_log_get(self):
        """GET /control/log -> {lines:[...], session}. The CURRENT take's coaching log --
        the feed the Claude screen renders (operator coaching + Claude's status). Cheap
        full read; a take is short."""
        lines = []
        try:
            with open(_session_log_path(), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        lines.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            lines = []
        flag = _flag_read()
        self._send(200, {"lines": lines[-200:], "session": (flag or {}).get("dir")})

    def _handle_control_frame(self):
        """GET /control/frame -> the rolling JPEG bytes (what Claude sees), for the
        on-screen capture pane. no-cache so the <img> shows live frames."""
        try:
            with open(_capture_frame_path(), "rb") as f:
                data = f.read()
        except OSError:
            self._send(404, {"error": "no frame"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _handle_control_frame_processed(self):
        """GET /control/frame/processed -> the downscaled, contrast-boosted JPEG
        _frame_processor keeps writing alongside the raw frame (latest-processed.jpg) --
        cheaper to look at, closer to what Claude's own 'watch' actually reads."""
        try:
            with open(_capture_processed_path(), "rb") as f:
                data = f.read()
        except OSError:
            self._send(404, {"error": "no processed frame"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _serve_roomba_ai(self):
        """GET /roomba-ai -> the page the handset on the roomba holds open.

        Targets Firefox OS 1.3 / Gecko 28, so it is ES5 with no fetch and no
        Promise. The page polls /roomba-ai/state and captures only while a
        session is live; it decides that for itself rather than waiting to be
        told to stop, so a dead Pluto ends the session instead of leaving a mic
        open (see modules/fxos/listen.py)."""
        try:
            with open(_ROOMBA_AI_HTML_PATH, "r") as f:
                page = f.read()
        except Exception:
            self._send(500, {"error": "roomba-ai.html missing"})
            return
        cfg = self.__class__.config
        brand = cfg.get("NODE_NAME", "CPC") + (" Lab" if self.__class__.is_lab else " C2")
        page = page.replace("<!--CPC_TITLE-->", html.escape(brand + " - Roomba AI"))
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _handle_control_listen(self):
        """POST /control/listen {action: enable|keepalive|disable} -> session state.

        AI mode is the explicit intent and the keepalive is the safety net: the
        session is live only while BOTH hold, so closing the tab, crashing Pluto
        or dropping wifi all end it without anyone having to switch it off. Same
        verb shape as /control/drive in pluto-drive/engine.py.

        LAN-gated like the other controls: anything that can turn a microphone
        on does not answer to the open internet."""
        if not _is_lan_ip(self.client_address[0]):
            self._send(403, {"error": "AI mode is controllable only from your local network"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body   = json.loads(self.rfile.read(length)) if length else {}
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "invalid json"})
            return

        action = (body or {}).get("action")
        if action == "enable":
            # Worth a line in the log every time: this is the moment a device in
            # the room starts listening.
            print("  [listen] AI MODE ON from %s" % self.client_address[0])
            self._send(200, fxos_listen.enable(source=self.client_address[0],
                                               timeout=body.get("timeout"),
                                               mode=body.get("mode"),
                                               video=body.get("video")))
        elif action == "disable":
            print("  [listen] AI MODE OFF from %s" % self.client_address[0])
            self._send(200, fxos_listen.disable())
        elif action == "keepalive":
            self._send(200, fxos_listen.keepalive())
        elif action == "state":
            self._send(200, fxos_listen.state())
        else:
            self._send(400, {"error": "unknown action"})

    def _handle_roomba_ai_audio(self):
        """POST /roomba-ai/audio (raw Ogg/Opus body) -> accepted or refused.

        409 is the authoritative stop signal for the handset: the session check
        lives here, not only in the page, so audio cannot be posted in by
        anything that simply ignores /roomba-ai/state."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._send(400, {"error": "bad content-length"})
            return
        # One cycle is ~7KB of Opus. A megabyte is already absurd for this, and
        # caps what an unauthenticated LAN poster can push into memory.
        if length <= 0 or length > 1048576:
            self._send(413, {"error": "chunk size out of range"})
            return
        data = self.rfile.read(length)
        seq = fxos_listen.push_chunk(data, self.headers.get("Content-Type") or "audio/ogg")
        if seq is None:
            self._send(409, {"error": "no live session", "live": False})
            return
        self._send(200, {"ok": True, "seq": seq, "bytes": len(data)})

    def _handle_roomba_ai_face(self):
        """POST /roomba-ai/face (raw JPEG) -> the frame the handset shows.

        Chat mode: somebody at the Pluto end shares their camera, and the handset
        on the roomba becomes their face. Frames are held in memory only and go
        when the session does -- a video call between two boxes on one LAN, not
        something to leave on disk."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._send(400, {"error": "bad content-length"})
            return
        if length <= 0 or length > 2097152:
            self._send(413, {"error": "frame size out of range"})
            return
        seq = fxos_listen.push_face(self.rfile.read(length))
        if seq is None:
            self._send(409, {"error": "no live session", "live": False})
            return
        self._send(200, {"ok": True, "seq": seq})

    def _handle_roomba_ai_face_still(self):
        """GET /roomba-ai/face -> the latest face frame as a plain JPEG.

        The fallback path for a browser that will not hold a
        multipart/x-mixed-replace stream in an <img>. Gecko 28 on the handset is
        exactly that case, so the page tries the stream first and drops to
        polling this when no frame arrives. 204 when there is nothing yet."""
        data, seq, _at = fxos_listen.face()
        if not data:
            self.send_response(204)
            self._cors_headers()
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Face-Seq", str(seq))
        self.send_header("Cache-Control", "no-cache, no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _handle_roomba_ai_face_stream(self, query=""):
        """GET /roomba-ai/face/stream -> the face as MJPEG (multipart/x-mixed-replace).

        Same mechanism as the Kindle and camera streams: the handset holds ONE
        connection and frames are pushed into a single <img>, so a 3.5" Gecko 28
        panel never reloads or re-lays-out. A frame is pushed only when it
        actually changed, and the stream ends when the session does."""
        qs = urllib.parse.parse_qs(query or "")
        try:
            fps = max(1.0, min(15.0, float(qs.get("fps", ["8"])[0])))
        except (TypeError, ValueError):
            fps = 8.0
        boundary = "frame"
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=%s" % boundary)
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors_headers()
        self.end_headers()
        interval, last_seq = 1.0 / fps, -1
        try:
            while True:
                if not fxos_listen.is_live():
                    return          # session over: drop the connection, handset re-polls
                data, seq, _at = fxos_listen.face()
                if data and seq != last_seq:
                    self.wfile.write(b"--%s\r\n" % boundary.encode())
                    self.wfile.write(b"Content-Type: image/jpeg\r\n")
                    self.wfile.write(b"Content-Length: %d\r\n\r\n" % len(data))
                    self.wfile.write(data)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                    last_seq = seq
                time.sleep(interval)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass   # handset navigated away, slept, or lost wifi

    def _handle_roomba_ai_pcm(self):
        """POST /roomba-ai/audio/pcm (raw 16k mono s16le) -> live chat audio.

        Chat mode streams instead of uploading clips: the clip length is a hard
        floor on latency, and a backlog of clips plays out in real time so the
        listener never catches up. The handset posts a small block every ~128ms."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._send(400, {"error": "bad content-length"})
            return
        if length <= 0 or length > 262144:
            self._send(413, {"error": "pcm block out of range"})
            return
        if not fxos_listen.push_pcm(self.rfile.read(length)):
            self._send(409, {"error": "no live session", "live": False})
            return
        self._send(200, {"ok": True})

    def _handle_roomba_ai_voice(self):
        """POST /roomba-ai/voice/pcm (raw 16k mono s16le) -> the handset's speaker.

        The downlink: you talking into the room. Mirrors the uplink exactly."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._send(400, {"error": "bad content-length"})
            return
        if length <= 0 or length > 262144:
            self._send(413, {"error": "pcm block out of range"})
            return
        if not fxos_listen.push_voice(self.rfile.read(length)):
            self._send(409, {"error": "no live session", "live": False})
            return
        self._send(200, {"ok": True})

    def _handle_roomba_ai_voice_live(self):
        """GET /roomba-ai/voice/live -> Pluto's mic as a continuous WAV, for the
        handset to play. Same endless-WAV trick as the uplink."""
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors_headers()
        self.end_headers()
        queue = fxos_listen.add_voice_reader()
        try:
            self.wfile.write(fxos_listen.wav_header())
            self.wfile.flush()
            while fxos_listen.is_live():
                if queue:
                    self.wfile.write(queue.popleft())
                    self.wfile.flush()
                else:
                    time.sleep(0.02)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            fxos_listen.drop_voice_reader(queue)

    def _handle_roomba_ai_audio_live(self):
        """GET /roomba-ai/audio/live -> the handset's mic as a continuous WAV.

        A WAV header with an absurd declared length, then PCM forever: every
        player reads an over-long size as "keep going", so a plain <audio
        src=...> plays the room live with no decoding work on our side. Ends when
        the session does."""
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors_headers()
        self.end_headers()
        queue = fxos_listen.add_pcm_reader()
        try:
            self.wfile.write(fxos_listen.wav_header())
            self.wfile.flush()
            while fxos_listen.is_live():
                if queue:
                    self.wfile.write(queue.popleft())
                    self.wfile.flush()
                else:
                    time.sleep(0.02)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            fxos_listen.drop_pcm_reader(queue)

    def _handle_roomba_ai_audio_next(self, query=""):
        """GET /roomba-ai/audio/next -> the oldest captured clip, or 204 when there
        is none. Consuming it removes it: this is the Pluto end listening to the
        room, not an archive.

        ?stale=<seconds> drops clips older than that instead of handing them over,
        so a listener that falls behind skips forward to live rather than playing
        a growing backlog in real time."""
        qs = urllib.parse.parse_qs(query or "")
        try:
            stale = float(qs.get("stale", [0])[0]) or None
        except (TypeError, ValueError):
            stale = None
        chunk = fxos_listen.pop_chunk(max_stale=stale)
        if chunk is None:
            self.send_response(204)
            self._cors_headers()
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", chunk["type"])
        self.send_header("Content-Length", str(len(chunk["data"])))
        self.send_header("X-Chunk-Seq", str(chunk["seq"]))
        self.send_header("Cache-Control", "no-cache, no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(chunk["data"])

    def _handle_control_frame_kindle(self):
        """GET /control/frame/kindle -> the e-ink render of the current frame (what the
        /kindle page and its Control-tab panel both show). Falls back to the raw frame
        when Pillow is missing, so the page never breaks -- just looks less e-ink."""
        data = _kindle_frame_bytes()
        if data is None:
            try:
                with open(_capture_frame_path(), "rb") as f:
                    data = f.read()
            except OSError:
                self._send(404, {"error": "no frame"})
                return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def _handle_control_frame_kindle_stream(self, query=""):
        """GET /control/frame/kindle/stream -> the e-ink render as MJPEG
        (multipart/x-mixed-replace). The Kindle holds ONE connection and the server
        pushes frames into a single <img>: no page reload, no polling, no JS, no
        re-layout -- the panel repaints a picture and nothing else. Same mechanism as
        the roomba camera (_handle_camera_stream), except the frames are rendered here
        from the rolling capture still rather than proxied out of ffmpeg.

        A frame is pushed only when the underlying capture frame actually CHANGED: on
        e-ink every repaint costs a flash and some ghosting, so a static screen (a
        menu, a paused game) should cost nothing at all.
        ?fps= push cap (default 4), ?w= render width (default 600)."""
        qs = urllib.parse.parse_qs(query or "")

        def _num(key, default, lo, hi):
            try:
                return max(lo, min(hi, float(qs.get(key, [default])[0])))
            except (TypeError, ValueError):
                return default

        # Defaults ARE the tuned setup -- a bare /kindle is the one you want, because
        # typing query strings on an e-ink keyboard is its own punishment. Measured on
        # a 1280x720 capture of a 320x224 console: 400px wide at q60 is 35KB/frame vs
        # 78KB at the old 600/q75, and 400 still oversamples the 224 real scanlines.
        # rot=270 is CONFIRMED ON THE DEVICE: upright with the Kindle laid on its side,
        # resting on its case cover. Don't re-derive this from which way PIL rotates --
        # every attempt to reason it out got the sign wrong, and every earlier "test"
        # was worthless because Pillow was missing and the frames came through raw and
        # unrotated (see the boot banner). The device is the only oracle.
        # fps=10 matches ffmpeg's write rate.
        fps   = _num("fps", 10.0, 0.1, 15.0)
        width = int(_num("w", 400, 160, 1920))
        rot   = int(_num("rot", 270, 0, 270)) // 90 * 90   # snap to 0/90/180/270
        # NB: don't be tempted to posterise to the panel's ~16 greys "to save bytes" --
        # measured, it makes the JPEG 14% BIGGER. Hard quantisation steps are sharp
        # edges, and a DCT codec pays for edges. Width and quality are the real levers.
        qual  = int(_num("q", 60, 20, 95))
        boundary = "frame"
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=%s" % boundary)
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors_headers()
        self.end_headers()
        interval = 1.0 / fps
        last_mtime, last_push = 0.0, 0.0
        try:
            while True:
                try:
                    mt = os.path.getmtime(_capture_frame_path())
                except OSError:
                    mt = 0.0
                now = time.time()
                # Changed frame, or a 10s keepalive so a paused game doesn't read as a
                # dropped connection to the browser.
                if mt != last_mtime or (now - last_push) >= 10.0:
                    data = _kindle_frame_bytes(width, quality=qual, rotate=rot)
                    if data is None:      # no Pillow: push the raw still instead
                        try:
                            with open(_capture_frame_path(), "rb") as f:
                                data = f.read()
                        except OSError:
                            data = None
                    if data:
                        self.wfile.write(b"--%s\r\n" % boundary.encode())
                        self.wfile.write(b"Content-Type: image/jpeg\r\n")
                        self.wfile.write(b"Content-Length: %d\r\n\r\n" % len(data))
                        self.wfile.write(data)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                        last_mtime, last_push = mt, now
                time.sleep(interval)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass   # viewer closed the <img> / navigated away / Kindle slept

    def _handle_camera_stream(self, node_id):
        """GET /camera/<node>/stream -> ffmpeg proxies the node's RTSP camera as MJPEG
        (multipart/x-mixed-replace) so a plain browser <img> shows it live. The RTSP URL --
        with credentials -- stays server-side in the node's .env (CAMERA_RTSP_URL); the browser
        only ever talks to Pluto. One ffmpeg per viewer, killed when the client disconnects.
        Keeping the stream on the SERVER is also what lets a later autonomous-driving pass read
        frames off the same source."""
        import subprocess, shutil
        node = Handler.node_roster.get(node_id or "") or {}
        url = (node.get("CAMERA_RTSP_URL") or "").strip()
        if not url:
            self._send(404, {"error": "no CAMERA_RTSP_URL for node '%s'" % (node_id or "?")})
            return
        if not shutil.which("ffmpeg"):
            self._send(500, {"error": "ffmpeg not installed on the Pluto host"})
            return
        boundary = "frame"
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=%s" % boundary)
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors_headers()
        self.end_headers()
        # image2pipe + mjpeg = a stream of concatenated JPEGs; we re-frame each into a multipart
        # part (find SOI..EOI) so we own the boundary and don't depend on ffmpeg's muxer quirks.
        proc = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
             "-i", url, "-an", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "6", "-r", "12", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        SOI, EOI = b"\xff\xd8", b"\xff\xd9"
        buf = b""
        try:
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                buf += chunk
                while True:
                    s = buf.find(SOI)
                    e = buf.find(EOI, s + 2) if s != -1 else -1
                    if s == -1 or e == -1:
                        break
                    jpg = buf[s:e + 2]
                    buf = buf[e + 2:]
                    self.wfile.write(b"--%s\r\n" % boundary.encode())
                    self.wfile.write(b"Content-Type: image/jpeg\r\n")
                    self.wfile.write(b"Content-Length: %d\r\n\r\n" % len(jpg))
                    self.wfile.write(jpg)
                    self.wfile.write(b"\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass   # viewer closed the <img> / navigated away
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def _handle_camera_audio(self, node_id):
        """GET /camera/<node>/audio -> ffmpeg pulls JUST the RTSP audio track and streams it as
        MP3, so a browser <audio> can play it (hold-to-listen). Video is untouched. Creds stay
        server-side; one ffmpeg per listener, killed when the client releases (disconnects)."""
        import subprocess, shutil
        node = Handler.node_roster.get(node_id or "") or {}
        url = (node.get("CAMERA_RTSP_URL") or "").strip()
        if not url:
            self._send(404, {"error": "no CAMERA_RTSP_URL for node '%s'" % (node_id or "?")})
            return
        if not shutil.which("ffmpeg"):
            self._send(500, {"error": "ffmpeg not installed on the Pluto host"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors_headers()
        self.end_headers()
        proc = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
             "-i", url, "-vn", "-acodec", "libmp3lame", "-b:a", "64k", "-f", "mp3", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass   # listener released the button / navigated away
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def _google_api_key(self):
        return (Handler.node_roster.get("google") or {}).get("GOOGLE_API_KEY", "").strip()

    def _google_lang(self):
        return (Handler.node_roster.get("google") or {}).get("LENS_LANG", "en").strip() or "en"

    def _handle_control_lens_get(self):
        """GET /control/google/lens -> run Google Vision text-detection on the latest capture frame."""
        api_key = self._google_api_key()
        if not api_key:
            self._send(503, {"error": "google node not configured — set GOOGLE_API_KEY in nodes/cloud/google/.env"})
            return
        result = google_scanner.scan(_capture_frame_path(), api_key)
        self._send(200, result)

    def _handle_control_lens_post(self):
        """POST /control/google/lens {image: <base64>} -> scan a caller-supplied image."""
        import base64 as _b64
        api_key = self._google_api_key()
        if not api_key:
            self._send(503, {"error": "google node not configured — set GOOGLE_API_KEY in nodes/cloud/google/.env"})
            return
        body = self._read_json_body()
        if not body or not body.get("image"):
            self._send(400, {"error": "missing image field (base64)"})
            return
        try:
            image_bytes = _b64.b64decode(body["image"])
        except Exception as exc:
            self._send(400, {"error": "invalid base64: %s" % exc})
            return
        result = google_scanner.scan_bytes(image_bytes, api_key)
        self._send(200, result)

    def _handle_control_lens_translate(self):
        """POST /control/google/translate {text: str, target?: str} -> Cloud Translation API."""
        api_key = self._google_api_key()
        if not api_key:
            self._send(503, {"error": "google node not configured — set GOOGLE_API_KEY in nodes/cloud/google/.env"})
            return
        body = self._read_json_body()
        if not body or not body.get("text"):
            self._send(400, {"error": "missing text field"})
            return
        result = google_scanner.translate(body["text"], api_key, body.get("target", self._google_lang()))
        self._send(200, result)

    def _handle_control_lens_translate_last(self):
        """POST /control/google/translate-last {target?: str} -> translate cached scan text.
        Used by the Pi hardware trigger (L+R on DC controller)."""
        api_key = self._google_api_key()
        if not api_key:
            self._send(503, {"error": "google node not configured — set GOOGLE_API_KEY in nodes/cloud/google/.env"})
            return
        body = self._read_json_body() or {}
        target = body.get("target") or self._google_lang()
        result = google_scanner.translate_last(api_key, target)
        self._send(200 if "translated" in result else 422, result)

    def _handle_control_lens_config(self):
        """GET /control/google/config -> {lang: LENS_LANG} — default translation language."""
        self._send(200, {"lang": self._google_lang()})

    def _handle_control_lens_latest(self):
        """GET /control/google/latest -> last scan + translation state for frontend polling."""
        self._send(200, google_scanner.latest())

    def _parse_multipart(self):
        """Parse multipart/form-data body without cgi (removed in Python 3.13).
        Returns list of {name, filename, content} dicts."""
        ct = self.headers.get("Content-Type", "")
        if "boundary=" not in ct:
            return []
        boundary = ct.split("boundary=")[1].strip().encode()
        length   = int(self.headers.get("Content-Length", 0))
        body     = self.rfile.read(length)
        parts    = []
        for segment in body.split(b"--" + boundary)[1:]:
            if segment.startswith(b"--"):
                break
            segment = segment.lstrip(b"\r\n")
            if b"\r\n\r\n" not in segment:
                continue
            hdr_block, _, content = segment.partition(b"\r\n\r\n")
            content = content.rstrip(b"\r\n")
            hdrs = {}
            for line in hdr_block.decode("utf-8", errors="replace").split("\r\n"):
                if ":" in line:
                    k, _, v = line.partition(":")
                    hdrs[k.strip().lower()] = v.strip()
            params = {}
            for token in hdrs.get("content-disposition", "").split(";"):
                token = token.strip()
                if "=" in token:
                    k, _, v = token.partition("=")
                    params[k.strip()] = v.strip().strip('"')
            parts.append({
                "name":     params.get("name", ""),
                "filename": params.get("filename", ""),
                "content":  content,
            })
        return parts

    def _decompress_archive(self, archive_path, extract_dir, state_path, game_id):
        """Decompress a ROM archive into extract_dir. Returns path to the first ROM found."""
        import zipfile, tarfile, subprocess as _sp

        ext = os.path.splitext(archive_path)[1].lower()
        os.makedirs(extract_dir, exist_ok=True)

        if ext == ".zip":
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(extract_dir)
        elif ext in (".tar", ".gz", ".bz2", ".xz"):
            with tarfile.open(archive_path) as tf:
                tf.extractall(extract_dir)
        elif ext == ".7z":
            r = _sp.run(["7z", "x", "-o" + extract_dir, "-y", archive_path],
                        stdout=_sp.DEVNULL, stderr=_sp.PIPE)
            if r.returncode != 0:
                raise IOError("7z failed: " + r.stderr.decode(errors="replace").strip())
        elif ext == ".rar":
            r = _sp.run(["unrar", "x", "-y", archive_path, extract_dir],
                        stdout=_sp.DEVNULL, stderr=_sp.PIPE)
            if r.returncode != 0:
                raise IOError("unrar failed: " + r.stderr.decode(errors="replace").strip())
        else:
            raise IOError("no decompressor for %s" % ext)

        ROM_EXTS = {".gdi", ".cdi", ".chd", ".iso"}
        for root, _dirs, files in os.walk(extract_dir):
            for f in sorted(files):
                if os.path.splitext(f)[1].lower() in ROM_EXTS:
                    return os.path.join(root, f)
        raise IOError("no ROM file found inside archive")

    def _handle_translate_upload(self):
        """POST /translate/upload -- multipart upload of a ROM file.

        Saves the file to dist/translations/uploads/<game_id>/, detects the
        console from the extension, and returns the extraction prompt for the
        user to paste into Claude Code.

        Form fields:
          files[]  -- the ROM file (.gdi, .zip, .7z, ...)
          game_id  -- optional slug; derived from the filename if absent
          lang     -- target language code (e.g. 'ca')
        """
        try:
            parts = self._parse_multipart()
        except Exception as exc:
            self._send(400, {"error": "bad multipart: %s" % exc})
            return

        fields   = {p["name"]: p["content"].decode("utf-8", errors="replace")
                    for p in parts if not p["filename"]}
        uploads  = [p for p in parts if p["filename"]]
        lang     = fields.get("lang", "")

        if not uploads:
            self._send(400, {"error": "no file found in upload"})
            return

        rom_part = uploads[0]
        filename = rom_part["filename"]
        base     = os.path.splitext(filename)[0]
        raw     = fields.get("game_id") or base.lower()
        slug    = "".join(c if c.isalnum() else "-" for c in raw)
        # collapse consecutive dashes and strip leading/trailing
        import re as _re
        game_id = _re.sub(r"-{2,}", "-", slug).strip("-")

        upload_dir = _translate_upload_dir(game_id)
        os.makedirs(upload_dir, exist_ok=True)
        rom_path = os.path.join(upload_dir, os.path.basename(filename))
        with open(rom_path, "wb") as f:
            f.write(rom_part["content"])

        ext        = os.path.splitext(filename)[1].lower()
        state_path = _translate_state_path(game_id)
        _write_state_atomic(state_path, {"game": game_id, "status": "pending",
                                         "statusText": "Uploading..."})
        repo_root  = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        COMPRESSED = {".zip", ".7z", ".rar", ".gz"}

        if ext in COMPRESSED:
            _write_state_atomic(state_path, {"game": game_id, "status": "decompressing",
                                             "statusText": "Decompressing archive..."})
            try:
                rom_path = self._decompress_archive(
                    rom_path,
                    os.path.join(upload_dir, "extracted"),
                    state_path, game_id,
                )
                ext = os.path.splitext(rom_path)[1].lower()
            except IOError as exc:
                self._send(422, {"error": str(exc)})
                return

        if ext == ".gdi":
            extractor  = os.path.join(repo_root, "api", "modules", "translation", "dc", "extract.py")
            rel_ext    = os.path.relpath(extractor, repo_root)
            rel_rom    = os.path.relpath(rom_path, repo_root)
            rel_state  = os.path.relpath(state_path, repo_root)
            prompt = (
                "We are extracting Japanese dialogue from a Dreamcast game for translation.\n"
                "The disc image is ready at: {rom}\n\n"
                "Run the extractor:\n"
                '  python3 "{ext}" "{rom}" "{state}" {game}\n\n'
                "The extractor writes progress to {state} as it runs — Pluto polls it live.\n"
                "When it finishes, the translation table loads automatically.\n\n"
                "If the extractor fails (wrong file layout, missing path, encoding error),\n"
                "read {ext} for the output schema and adapt as needed."
            ).format(ext=rel_ext, rom=rel_rom, state=rel_state, game=game_id)
            console = "dc"
        else:
            prompt = (
                "No automatic extractor exists for {ext} files yet.\n"
                "Write an extractor that reads the ROM at {rom} and outputs state JSON to {state}.\n"
                "See pluto-translate/dc/extract.py + pluto-translate/parsers/ for the expected output schema."
            ).format(ext=ext, rom=os.path.relpath(rom_path, repo_root),
                     state=os.path.relpath(state_path, repo_root))
            console = "unknown"

        if not prompt:
            self._send(500, {"error": "could not generate extraction prompt for %s" % ext})
            return

        self._send(200, {
            "ok":      True,
            "game_id": game_id,
            "console": console,
            "lang":    lang,
            "prompt":  prompt,
        })

    def _handle_translate_get(self, game):
        """GET /translate/<game> -> translation pipeline state from dist/translations/<game>/state.json."""
        game = urllib.parse.unquote(game)   # ns may carry spaces/brackets
        path = _translate_state_path(game)
        if not os.path.exists(path):
            self._send(200, {"game": game, "status": "pending"})
            return
        try:
            with open(path, encoding="utf-8") as f:
                self._send(200, json.load(f))
        except (ValueError, IOError) as exc:
            self._send(500, {"error": str(exc)})

    def _handle_translate_textures(self, game):
        """GET /translate/<game>/textures -> a tar of the game's COMMITTED translated textures
        (<translations-root>/<game>/textures/*.PVR|PVM|.bin). The box's translate.sh fetches and
        splices them at build time, so the version-controlled files are the source of truth: no manual
        ship, and a deploy (which wipes the box) can't lose them. `.bin` = a single patched PVR chunk
        spliced into a big PAC in place (e.g. STORYGRA_c170.bin -> STORYGRA.PAC), so we never ship the
        whole multi-hundred-MB PAC."""
        import io, tarfile
        game = urllib.parse.unquote(game)
        tdir = os.path.join(_translations_root(), game, "textures")
        if not os.path.isdir(tdir):
            self._send(404, {"error": "no textures for %s" % game})
            return
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for f in sorted(os.listdir(tdir)):
                if f.lower().endswith((".pvr", ".pvm", ".bin")):
                    tar.add(os.path.join(tdir, f), arcname=f)
        data = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-tar")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle_translate_put(self, game):
        """POST/PUT /translate/<game> -> write translator edits back to state.json.
        Merges the posted JSON over the existing state so partial updates are safe."""
        body = self._read_json_body()
        if body is None:
            return
        game = urllib.parse.unquote(game)   # ns may carry spaces/brackets
        path = _translate_state_path(game)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        existing = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    existing = json.load(f)
            except (ValueError, IOError):
                pass
        # deep-merge the per-source maps (`sources` blocks, `speakers` names) so
        # saving one tab doesn't drop the others; every other key is a shallow merge.
        per_source = ("sources", "speakers")
        prev = {k: dict(existing.get(k) or {}) for k in per_source}
        existing.update(body)
        for k in per_source:
            if isinstance(body.get(k), dict):
                prev[k].update(body[k])
                existing[k] = prev[k]
        # NOTE: we deliberately do NOT reorder the persisted blocks array. Story order lives in each
        # block's `order` field; the UI sorts by it at render time (sceneGroups collects blocks by
        # scene via a Map + displayRows sorts groups by order), and the build keys on `offset`. A
        # server-side re-sort here only scrambled the on-disk array, which corrupted the state on save
        # (a scene's story order dropped / the wrong scene surfaced). Keep the array in its stable
        # offset/extraction order; ordering is purely a view concern.
        try:
            _write_state_atomic(path, existing, backup=True)  # atomic + snapshot
            self._send(200, {"ok": True, "game": game})
        except IOError as exc:
            self._send(500, {"error": str(exc)})

    def _handle_control_capture_grab(self):
        """POST /control/capture/grab -> take a single fresh frame from the capture card.
        If the persistent capture is already running, latest.jpg is already live -- noop.
        Otherwise fires a one-shot ffmpeg -frames:v 1 and waits for it to finish (~1 s).
        Used by the Pi hardware trigger (L+R) to ensure the scanned frame is current."""
        if _capture_running():
            self._send(200, {"ok": True, "fresh": False,
                             "reason": "capture running, latest.jpg is live"})
            return
        try:
            cands = _capture_candidates()
        except ValueError as exc:
            self._send(503, {"error": str(exc)})
            return
        name  = cands[0][1]
        frame = _capture_frame_path()
        os.makedirs(_capture_dir(), exist_ok=True)
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
               "-f", "avfoundation", "-video_size", "1280x720", "-framerate", "10",
               "-pixel_format", "uyvy422", "-i", name,
               "-frames:v", "1", "-y", frame]
        try:
            r = subprocess.run(cmd, timeout=10,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            self._send(504, {"error": "ffmpeg grab timed out"})
            return
        except OSError as exc:
            self._send(503, {"error": "ffmpeg: %s" % exc})
            return
        if r.returncode != 0:
            self._send(500, {"error": "ffmpeg grab failed (exit %d)" % r.returncode})
            return
        self._send(200, {"ok": True, "fresh": True, "device": name})

    def _handle_deploy_stream(self, node_id):
        """Stream deploy output as Server-Sent Events.

        Each output line is a default SSE message.
        ##STEP:<name> lines become 'step' events.
        A final 'done' event carries 'ok' or 'failed'.
        """
        base_dir = self.__class__.base_dir
        full_env = console_env_path(base_dir, node_id)
        if not os.path.exists(full_env):
            self._send(404, {"error": "no env file for %s" % node_id})
            return
        repo_root = os.path.dirname(base_dir)
        deploy_sh = os.path.join(repo_root, "deploy.sh")
        if not os.path.exists(deploy_sh):
            self._send(500, {"error": "deploy.sh not found"})
            return

        console_cfg = load_env(full_env)
        deploy_env  = os.environ.copy()
        for key in ("CUSTOM_SSH_ALIAS", "SSH_USER", "SSH_KEY_PATH"):
            val = console_cfg.get(key, "")
            if val:
                deploy_env[key] = val

        self.send_response(200)
        self.send_header("Content-Type",  "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self._cors_headers()
        self.end_headers()

        def emit(event, data):
            try:
                msg = "event: %s\ndata: %s\n\n" % (event, data)
                self.wfile.write(msg.encode("utf-8"))
                self.wfile.flush()
            except Exception:
                pass

        print("  [DEPLOY:stream] %s" % node_id)
        try:
            proc = subprocess.Popen(
                ["bash", deploy_sh, full_env],
                cwd=repo_root,
                env=deploy_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith("##STEP:"):
                    emit("step", line[7:])
                else:
                    emit("line", line)
            proc.wait()
            if proc.returncode == 0:
                emit("done", "ok")
            else:
                emit("done", "failed:%d" % proc.returncode)
        except Exception as e:
            emit("done", "failed:%s" % e)

    # ── Homebrew (Mods / Games / Tools tabs) ────────────────────────────────────
    # Items are discovered by path convention (modules/homebrew). The client only ever
    # sends an item id; paths and scripts are resolved server-side from discovery.
    # One pipeline serves both buttons: Build = build, publish to Lab, sync; Send to <node>
    # = the same, then the catalogue send. Once promoted to a node a mod is a regular ROM.

    def _repo_root(self):
        homebrew.set_outputs_file(os.path.join(self.__class__.base_dir, "logs", "homebrew-outputs.json"))
        return os.path.dirname(self.__class__.base_dir)

    def _homebrew_items(self):
        """Discovered items plus sendTargets: where Send can take each one, Lab (this Mac's ROM
        library) first."""
        items = homebrew.discover(self._repo_root())
        favs = catalogue.homebrew_favourites(self._catalogue_root())
        by_system = {}
        for it in items:
            # Every homebrew ROM is sendable to nodes that host ITS system (a tool/game/mod
            # alike); a catalogue match is not required. A CATALOGUE only enriches Media.
            it["favourite"] = it["id"] in favs              # starred: pinned on top of the list
            system = it.get("system")
            if it.get("recomp"):                            # a program for this computer: nothing to send to a console
                it["sendTargets"] = []
            elif system:
                if system not in by_system:
                    by_system[system] = self._homebrew_targets(system)
                it["sendTargets"] = by_system[system]
            else:
                it["sendTargets"] = []
        return items

    def _homebrew_targets(self, system):
        """Nodes that host this system in the catalogue (config nodeConsoles) and can take
        games (catalogue send strategy_for): the same rule as the Media tab's Send."""
        hosts = self.__class__.consoles_config.get("nodeConsoles", {})
        roster = self.__class__.node_roster or {}
        targets = []
        for node in ["lab"] + sorted(n for n in hosts if n != "lab"):
            consoles = hosts.get(node, [])
            if "*" not in consoles and system not in consoles:
                continue
            cfg = self.__class__.config if node == "lab" else (roster.get(node) or {})
            kind = catalogue_send.strategy_for(cfg, node)
            only = [x.strip() for x in (cfg.get("SD_SEND_SYSTEMS") or "").split(",") if x.strip()]
            if not kind or kind == "hdd" or (only and system not in only):
                continue
            targets.append({"id": node, "name": "Lab" if node == "lab" else (cfg.get("NODE_NAME") or node), "kind": kind})
        return targets

    def _handle_homebrew_params(self, qs):
        """PUT /homebrew/params?id=<item> {values: {KEY: value}} -> the updated item."""
        item = homebrew.find(self._repo_root(), (qs.get("id") or [""])[0])
        if not item:
            self._send(404, {"error": "no such homebrew item"}); return
        body = self._read_json_body()
        if body is None:
            return
        values = body.get("values") or {}
        if not isinstance(values, dict):
            self._send(400, {"error": "values must be an object"}); return
        try:
            homebrew.save_params(self._repo_root(), item, {str(k): str(v) for k, v in values.items()})
        except ValueError as e:
            self._send(400, {"error": str(e)}); return
        self._send(200, homebrew.find(self._repo_root(), item["id"]))

    def _handle_homebrew_start(self, item_id):
        """POST /homebrew/start?id=<item>: open the item's last build output where it was built
        (its dev tree, no rebuild, nothing copied) in the desktop emulator for its system."""
        item = homebrew.find(self._repo_root(), item_id)
        if not item:
            self._send(404, {"error": "no such homebrew item"}); return
        if item.get("recomp"):
            self._send(*self._launch_recomp(item)); return
        if item.get("port"):
            self._send(*self._launch_port(item)); return
        out = homebrew.last_output(item["id"])
        if not out:
            self._send(400, {"error": "nothing built yet: run Build first"}); return
        system = item.get("system")
        if not system:
            self._send(400, {"error": "no system for this item, so its emulator is unknown"}); return
        self._send(*self._launch_desktop(system, out["path"], (item.get("game") or {}).get("key") or ""))

    def _launch_recomp(self, item):
        """Play a recomp: its run.sh, in its folder, detached (the port opens its own window). The
        disc image and the program come from the repository's own gitignored .env, so nothing is
        passed in from here. (status, body)."""
        folder = os.path.join(self._repo_root(), item["path"])
        if not os.path.isfile(os.path.join(folder, "run.sh")):
            return 400, {"error": "no run.sh in %s" % item["path"]}
        if not os.path.isfile(os.path.join(folder, ".env")):
            return 400, {"error": "no .env in %s: copy .env.sample to .env and set DISC" % item["path"]}
        log = os.path.join(self.__class__.base_dir, "logs", "recomp-%s.log" % item["name"])
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "ab") as out:
            subprocess.Popen(["bash", "run.sh"], cwd=folder, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                             start_new_session=True)
        return 200, {"started": item["id"], "log": log}

    # A decomp's native port plays on the Batocera box: Build copies the program and the disc's files
    # into PORT_BOX_DIR/<game>/ there (the files only once), Play starts it on the box's screen, Stop
    # ends it. The program is found by its full path, so Stop ends this port and nothing else.
    PORT_NODE = "batocera"
    PORT_BOX_DIR = "/userdata/cpc-ports"

    def _port_box(self, item):
        return "%s/%s" % (self.PORT_BOX_DIR, item["group"])

    def _port_exe(self, item):
        out = homebrew.last_output(item["id"])
        return os.path.basename(out["path"]) if out else None

    def _port_ship(self, item, emit):
        """Copy the port's last build to Batocera: the program every time, the disc's files when
        the box has none yet."""
        out = homebrew.last_output(item["id"])
        if not out:
            raise catalogue_send.NotAvailable("the build announced no program (##OUTPUT:)")
        prefix = self._node_ssh_prefix(self.PORT_NODE)
        if not prefix:
            raise catalogue_send.NotAvailable("Batocera has no SSH settings in its .env")
        native, exe = os.path.split(out["path"])
        box = self._port_box(item)
        emit("step", "copy")
        rc, _ = self._node_ssh(self.PORT_NODE, ["test", "-f", box + "/data/1ST_READ.BIN"], timeout=30, connect_timeout=10)
        members = [exe] if rc == 0 else [exe, "data"]
        emit("line", "copy to Batocera %s: %s" % (box, "the program" if rc == 0 else "the program and the disc's files"))
        import shlex
        env = dict(os.environ, COPYFILE_DISABLE="1")         # no macOS ._ files in the archive
        tar = subprocess.Popen(["tar", "--no-xattrs", "-C", native, "-cf", "-"] + members, stdout=subprocess.PIPE, env=env)
        r = subprocess.run(prefix + ["mkdir -p %s && tar -C %s -xf -" % (shlex.quote(box), shlex.quote(box))],
                           stdin=tar.stdout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=3600)
        tar.stdout.close()
        tar.wait()
        if r.returncode or tar.returncode:
            raise catalogue_send.NotAvailable("copy to Batocera failed: %s" % (r.stdout or "").strip()[-300:])
        # the disc: the decomp's GDI is the Lab's path, <ROMS_PATH>/<system>/roms/<game>; on the box the same game is
        # <its roms folder>/<system>/<game>. Written to the port's .env there, which Play reads; nothing checks the disc is there
        gdi = os.path.expanduser(homebrew._parse_env(os.path.join(self._repo_root(), item["path"], ".env")).get("GDI") or "")
        roms = os.path.expanduser((self.__class__.config.get("ROMS_PATH") or "").strip())
        parts = os.path.relpath(gdi, roms).split(os.sep) if gdi and roms else []
        if len(parts) > 2 and parts[0] != ".." and parts[1] == "roms":
            on_box = "/".join([catalogue.BATOCERA_ROMS, parts[0]] + parts[2:])
            rc, o = self._node_ssh(self.PORT_NODE, ["sh", "-c", 'printf "GDI=%s\\n" "$2" >"$1/.env"', "_", box, on_box],
                                   timeout=30, connect_timeout=10)
            if rc != 0:
                raise catalogue_send.NotAvailable("could not write %s/.env on Batocera: %s" % (box, (o or "").strip()[-300:]))
            emit("line", "the disc on Batocera: %s" % on_box)
        emit("line", "on Batocera: %s/%s" % (box, exe))

    def _launch_port(self, item):
        """Play a port on Batocera: quit the game that runs there, then start the program on the box's
        screen, detached. (status, body)."""
        exe = self._port_exe(item)
        if not exe:
            return 400, {"error": "nothing built yet: run Build first"}
        box = self._port_box(item)
        # the program's name is the disc image's ("Crazy Taxi (Europe) (En,Ja)"): passed as $2, never put in the script's text;
        # the process is found again by its PID (port.pid), not by a pattern on its name
        script = (self._BATOCERA_QUIT +
                  '[ -f "$1/port.pid" ] && kill "$(cat "$1/port.pid")" 2>/dev/null; sleep 0.5; '
                  '[ -x "$1/$2" ] || { echo "the port is not on Batocera yet: run Build first"; exit 1; }; '
                  # the disc: the port's .env on the box (written by the copy step)
                  'g=$(sed -n "s/^GDI=//p" "$1/.env" 2>/dev/null); [ -n "$g" ] && export GDI="$g"; '
                  'cd "$1" && DISPLAY=:0 PORT_BOOT_LOG=1 PORT_DEBUG_TA=1 nohup "$1/$2" --data "$1/data" >"$1/port.log" 2>&1 </dev/null & '
                  'echo $! >"$1/port.pid"; echo started')
        rc, out = self._node_ssh(self.PORT_NODE, ["sh", "-c", script, "_", box, exe], timeout=60, connect_timeout=10)
        if rc != 0:
            return 502, {"error": (out or "could not reach Batocera").strip().splitlines()[-1]}
        return 200, {"started": item["id"], "log": box + "/port.log"}

    def _stop_port(self, item):
        """End the port on Batocera. True when it was running."""
        exe = self._port_exe(item)
        if not exe:
            return False                                # never built here: nothing of it runs on the box
        # by the PID Play saved: a pattern on the program's name missed it (a name with brackets, a program started under
        # an earlier name), and the program ran on. A program Play started before it saved PIDs: by its data folder, which
        # holds no brackets. The runtime does not end on SIGTERM (its threads hold the signal blocked): SIGKILL after 2 s
        rc, _ = self._node_ssh(self.PORT_NODE, ["sh", "-c", 'p=$(cat "$1/port.pid" 2>/dev/null); '
                                                'if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then kill "$p"; sleep 2; kill -9 "$p" 2>/dev/null; '
                                                'else pkill -f -- "--data $1/data" || exit 1; sleep 2; pkill -9 -f -- "--data $1/data"; fi; '
                                                'rm -f "$1/port.pid"; true',
                                                "_", self._port_box(item)], timeout=30, connect_timeout=10)
        return rc == 0

    def _homebrew_script(self, item, action, emit):
        """Run build.sh / deploy.sh, streaming output. ##STEP: -> step, ##OUTPUT: -> recorded.
        True when it exits 0."""
        try:
            proc = homebrew.start(self._repo_root(), item, action)
        except RuntimeError as e:
            emit("line", "ERROR %s" % e)
            return False
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith("##STEP:"):
                    emit("step", line[7:])
                elif line.startswith("##OUTPUT:"):
                    homebrew.record_output(item["id"], line[9:].strip())
                    emit("line", "output: %s" % line[9:].strip())
                else:
                    emit("line", line)
            proc.wait()
            if proc.returncode != 0:
                emit("line", "[%s.sh exited %d]" % (action, proc.returncode))
            return proc.returncode == 0
        finally:
            homebrew.finish(item["id"])

    def _homebrew_publish(self, item, emit):
        """Copy the item's last build output into the Lab library under its catalogue name (a
        variant of the game) and rescan Lab. Returns the Lab file name."""
        import shutil
        system = item.get("system")
        if not system:
            raise catalogue_send.NotAvailable("this item has no system to publish under")
        out = homebrew.last_output(item["id"])
        roms = os.path.expanduser((self.__class__.config.get("ROMS_PATH") or "").strip())
        if not roms:
            raise catalogue_send.NotAvailable("ROMS_PATH is not set in pluto/.env: no Lab library to publish to")
        name = homebrew.lab_filename(item, out["path"])
        stem, ext = os.path.splitext(name)
        emit("step", "publish")
        if ext in catalogue_send.DISC_FOLDER:
            # a disc: its own folder, the same layout a catalogue send writes (<stem>/<stem>.gdi + tracks)
            folder = os.path.join(roms, system, "roms", stem)
            if os.path.isdir(folder):
                shutil.rmtree(folder)                            # a rebuild replaces its previous publish
            files = [(src, stem + ext if is_desc else fname) for src, fname, is_desc in self._send_members(out["path"], ext)]
            emit("line", "publish to Lab: %s/ (%d files)" % (stem, len(files)))
            rel = stem + "/" + stem + ext
        else:
            folder = os.path.join(roms, system, "roms")
            files = [(out["path"], name)]
            emit("line", "publish to Lab: %s" % name)
            rel = name
        os.makedirs(folder, exist_ok=True)
        for src, fname in files:
            dest = os.path.join(folder, fname)
            shutil.copyfile(src, dest + ".part")
            if os.path.getsize(dest + ".part") != os.path.getsize(src):
                os.remove(dest + ".part")
                raise catalogue_send.NotAvailable("copy size mismatch publishing %s to Lab" % fname)
            os.replace(dest + ".part", dest)
        # Scan the Lab library so this ROM enters the catalogue (mods ride their base game; a
        # stamped homebrew scans as its own game by its unique header serial). This is what lets
        # Send sync it to a node and drop you in its drawer, the same as a mod.
        emit("step", "sync")
        if not self._catalogue_lock.acquire(timeout=120):
            raise catalogue_send.NotAvailable("the catalogue is busy (a sync or send is running)")
        try:
            catalogue.sync(
                self._catalogue_root(), system, self.__class__.consoles_config,
                lambda n, argv, stdin=None: self._node_ssh(n, argv, timeout=600, connect_timeout=10, stdin=stdin),
                self._catalogue_saves, lambda line: emit("line", line),
                datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                lab_roms=roms, sd_nodes=self._catalogue_sd_nodes(), only=["lab"])
            # a homebrew tool is filed as a tool, so Media lists it in the tools tab, not as a game
            if item["kind"] == "tools":
                catalogue.set_kind(self._catalogue_root(), system,
                                   catalogue_names.key(item["name"].replace("-", " ")), "tool")
        finally:
            self._catalogue_lock.release()
        return rel

    def _handle_homebrew_stream(self, qs):
        """GET /homebrew/stream?id=<item>[&node=<node>][&attach=1] -> SSE. Build, then (for a game
        in the catalogue) publish to Lab and sync; with node, send it there too. A send skips the
        build when the item's last output is still on disk. Events: 'line', 'step', 'media'
        (the game's Media path, after a send), 'done' ok | failed.

        The work runs as a job of its own (homebrew.Job), not inside this request: a reload or a
        second tab re-attaches and replays the console from the start, and asking again while it
        runs follows the running one instead of starting another. attach=1 only ever follows:
        with nothing running it answers 'done' 'none'."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self._cors_headers()
        self.end_headers()

        def send(event, data):
            try:
                for chunk in str(data).splitlines() or [""]:
                    self.wfile.write(("event: %s\ndata: %s\n\n" % (event, chunk)).encode("utf-8"))
                self.wfile.flush()
                return True
            except Exception:
                return False

        item_id = (qs.get("id") or [""])[0]
        node = (qs.get("node") or [""])[0]
        attach = (qs.get("attach") or [""])[0] == "1"
        job = homebrew.job(item_id)
        if attach and not job:
            send("done", "none"); return
        if not job:
            items = {i["id"]: i for i in self._homebrew_items()}
            item = items.get(item_id)
            if not item:
                send("line", "ERROR no such homebrew item"); send("done", "failed"); return
            if node and node not in {t["id"] for t in item["sendTargets"]}:
                send("line", "ERROR %s can't be sent to %s" % (item["id"], node)); send("done", "failed"); return
            try:
                job = homebrew.new_job(item_id, node)
            except RuntimeError:
                job = homebrew.job(item_id)              # started a moment ago by someone else: follow it
            else:
                print("  [HOMEBREW] %s%s" % (item["id"], " -> " + node if node else ""))
                threading.Thread(target=self._homebrew_pipeline, args=(item, node, job.emit), daemon=True).start()
        elif not attach:
            send("line", "already running: showing it")
        for ev in (job.follow() if job else []):
            if ev is None:
                try:
                    self.wfile.write(b": keepalive\n\n"); self.wfile.flush()
                except Exception:
                    return                                  # the page went away; the job carries on
            elif not send(*ev):
                return

    def _homebrew_pipeline(self, item, node, emit):
        """The build/publish/sync/send behind a stream, on its own thread (see the stream handler)."""
        def fail(why):
            emit("line", "ERROR " + why)
            emit("done", "failed")

        try:
            emit("step", "build")
            # A send reuses the last build if its output is still on disk: the Build button is
            # how you ask for a fresh one, and rebuilding a 1.2 GB disc to copy it is a waste.
            last = homebrew.last_output(item["id"])
            if node and last:
                emit("line", "using the last build (%s)" % last["at"].replace("T", " "))
            elif not self._homebrew_script(item, "build", emit):
                emit("done", "failed:build"); return
            if item.get("port"):                    # a native port: to Batocera, nothing to publish
                self._port_ship(item, emit)
                emit("done", "ok"); return
            game = item.get("game")
            system = item.get("system")
            name = None
            if system and homebrew.last_output(item["id"]):
                name = self._homebrew_publish(item, emit)   # any homebrew ROM publishes to the Lab library
            elif not system:
                emit("line", "no system for this item: built only")
            if node:
                emit("step", "send")
                if not name:
                    return fail("nothing to send: the build announced no output (##OUTPUT:)")
                if node == "lab":
                    emit("line", "in the Lab library: %s" % name)
                else:
                    result = self._catalogue_send_run(system, {"node": node, "path": name},
                                                      lambda line: emit("line", line))
                    if result.get("status") == "command":
                        emit("line", "run this in Terminal to finish: " + result["command"])
                # drop into this item's drawer -- its own catalogue game (a mod rides its base
                # game; a stamped homebrew scans as its own key = names.key(its title))
                key = game["key"] if (game and game.get("listed")) else catalogue_names.key(item["name"].replace("-", " "))
                emit("media", "/media/%s/%s" % (system, key))
            emit("done", "ok")
        except catalogue_send.NotAvailable as exc:
            fail(str(exc))
        except Exception as exc:
            fail("crashed: %s" % exc)

    # ── Media catalogue ─────────────────────────────────────────────────────────
    # Data lives in <repo>/catalogue (its own private repo, gitignored); the logic in
    # modules/catalogue. Sync only READS nodes and only writes that local dir.

    _catalogue_lock = threading.Lock()
    _boot_lock = threading.Lock()                # one remote boot at a time (ES queues launches)
    # Quit whatever game is running on Batocera and wait until it's really gone. "Running" =
    # an emulatorlauncher process: ES's /runningGame can say NO GAME while RetroArch still
    # runs. "[e]" keeps pgrep from matching this very shell's command line.
    _BATOCERA_QUIT = ('api=http://127.0.0.1:1234; idle() { ! pgrep -f "[e]mulatorlauncher -system" >/dev/null; }; '
                      'if ! idle; then curl -s -m 10 $api/emukill >/dev/null; '
                      'for i in $(seq 1 30); do idle && break; sleep 0.5; done; '
                      'idle || { echo "the running game did not quit"; exit 1; }; sleep 1; fi; ')

    def _catalogue_root(self):
        return os.path.join(os.path.dirname(self.__class__.base_dir), "catalogue")

    def _catalogue_hosts(self, system):
        nc = self.__class__.consoles_config.get("nodeConsoles", {})
        return [n for n, cs in sorted(nc.items()) if "*" in cs or system in cs]

    def _handle_catalogue_system(self, system):
        if not re.match(r"^[A-Za-z0-9_.-]+$", system):
            self._send(400, {"error": "bad system"}); return
        view = catalogue.system_view(self._catalogue_root(), system)
        view["hosts"] = self._catalogue_hosts(system)
        self._send(200, view)

    def _handle_catalogue_cover(self, system, game):
        """Box art, fetched from libretro-thumbnails on first ask and cached in the catalogue."""
        if not re.match(r"^[A-Za-z0-9_.-]+$", system) or "/" in game or game.startswith("."):
            self._send(400, {"error": "bad path"}); return
        path = catalogue.cover(self._catalogue_root(), system, game, self.__class__.consoles_config,
                               read_node_file=self._node_read_file)
        if not path:
            self._send(404, {"error": "no cover"}); return
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", catalogue.covers.ART_TYPES.get(os.path.splitext(path)[1], "image/png"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _handle_catalogue_cover_upload(self, system, game):
        """Raw image body (PNG/JPEG/WebP, max 10 MB) -- or JSON {url}: the API downloads the
        image at a pasted link -- -> catalogue/<system>/art/<game>.*, which takes priority
        over libretro art for that game."""
        if not re.match(r"^[A-Za-z0-9_.-]+$", system) or not re.match(r"^[A-Za-z0-9_.~+-]+$", game) or game.startswith("."):
            self._send(400, {"error": "bad path"}); return
        if (self.headers.get("Content-Type") or "").startswith("application/json"):
            body = self._read_json_body()
            if body is None:
                return
            try:
                data = catalogue.covers.download(str(body.get("url") or "").strip())
            except ValueError as exc:
                self._send(400, {"error": str(exc)}); return
            except Exception as exc:
                self._send(502, {"error": "could not download: %s" % exc}); return
        else:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if not 0 < length <= 10 * 1024 * 1024:
                self._send(413, {"error": "image must be 1 byte to 10 MB"}); return
            data = self.rfile.read(length)
        try:
            path = catalogue.covers.save_custom(self._catalogue_root(), system, game, data)
        except ValueError as exc:
            self._send(415, {"error": str(exc)}); return
        print("  [CATALOGUE:cover] %s/%s -> %s" % (system, game, path))
        self._send(200, {"ok": True})

    def _lab_rom(self, system, rel):
        """<ROMS_PATH>/<system>/roms/<rel>, or None when unset / escaping / missing."""
        roms = os.path.expanduser((self.__class__.config.get("ROMS_PATH") or "").strip())
        if not roms or not re.match(r"^[A-Za-z0-9_.-]+$", system):
            return None
        base = os.path.normpath(os.path.join(roms, system, "roms"))
        path = os.path.normpath(os.path.join(base, rel))
        if os.path.commonpath([base, path]) != base or not os.path.exists(path):
            return None
        return path

    def _handle_catalogue_play(self, system, rel, node="lab"):
        """Launch a ROM. node "lab": in the system's associated desktop emulator on this Mac
        (config/consoles.json systems.<x>.emulator, else defaultEmulator). node "batocera":
        remote boot on the box through EmulationStation's web API (POST /launch <rom path>),
        which only listens on the box's localhost, so it's called over SSH. A game already
        running is quit first."""
        if node == "batocera":
            rel_n = os.path.normpath(rel)
            if not re.match(r"^[A-Za-z0-9_.-]+$", system) or not rel or rel_n.startswith("..") or os.path.isabs(rel_n):
                self._send(400, {"error": "bad path"}); return
            rom = "/userdata/roms/%s/%s" % (system, rel_n)
            # A running game blocks /launch: quit it first (GET /emukill; POST does nothing) and
            # wait until ES reports no game, so a rebuilt translation replaces the old session.
            # ES runs /launch on its UI thread, which is blocked while a game runs: a launch sent
            # then is queued inside ES (no endpoint clears it) and fires when the game ends. So
            # never send one while a game is up -- and one boot at a time from Pluto.
            script = self._BATOCERA_QUIT + 'curl -s -m 10 -X POST $api/launch -d "$1"'

            if not self._boot_lock.acquire(blocking=False):
                self._send(409, {"error": "a boot is already in progress"}); return
            try:
                rc, out = self._node_ssh("batocera", ["sh", "-c", script, "launch", rom], timeout=45, connect_timeout=5)
            finally:
                self._boot_lock.release()
            if rc != 0 or out.strip():
                self._send(502, {"error": "batocera did not launch it: %s" % (out.strip()[-200:] or "rc %d" % rc)}); return
            print("  [PLAY:batocera] %s" % rom)
            self._send(200, {"ok": True}); return
        cfg = (self.__class__.node_roster or {}).get(node) or {}
        if node != "lab" and catalogue_send.strategy_for(cfg, node) == "ftp":
            self._send(*self._play_webman(node, cfg, rel)); return
        if node != "lab":
            self._send(400, {"error": "remote boot is not available on %s yet" % node}); return
        path = self._lab_rom(system, rel)
        if not path:
            self._send(400, {"error": "not a lab ROM"}); return
        self._send(*self._launch_desktop(system, path, self._lab_game_key(system, rel)))

    def _lab_game_key(self, system, rel):
        """The catalogue key of the game this lab file belongs to ("" when unknown)."""
        try:
            doc = catalogue.store.load(self._catalogue_root(), system)
        except Exception:
            return ""
        for key, g in doc["games"].items():
            if any(f["node"] == "lab" and f["path"] == rel for f in g["files"]):
                return key
        return ""

    def _play_webman(self, node, cfg, rel):
        """Boot a title on a PS3 through webMAN. -> (status, body) for _send.

        webMAN's vocabulary, read off this build (unknown verbs answer 501, these answer
        200): `/mount.ps3<path>` only INSERTS the disc -- it reports "cargado" and the XMB
        sits there waiting for someone to press X -- while `/play.ps3<path>` mounts and
        launches, which is what a boot from Pluto has to mean. The path is the full one on
        the console, so an ISO we sent and an installed title go the same way. A disc game
        installed on the drive still wants its disc in the tray; the console says so, not us.
        """
        host = (cfg.get("FTP_PATH") or "").strip().split("://", 1)[-1].strip("/").split("/")[0]
        if not host:
            return 400, {"error": "%s has no FTP_PATH to reach webMAN on" % node}
        rel = (rel or "").strip("/")
        if not rel or ".." in rel.split("/"):
            return 400, {"error": "bad path"}
        what = "/dev_hdd0/" + rel
        # An install (PARAM.SFO CATEGORY=GD) is the disc's data, not a bootable title:
        # webMAN mounts it and the console sits on "loaded". Say so rather than pretend.
        cat = self._ps3_category(node, rel)
        if cat == "GD":
            return 409, {"error": "this is an install (CATEGORY GD), not a bootable title: "
                                  "the PS3 needs the game's disc in the tray"}
        url = "http://%s/play.ps3%s" % (host, urllib.parse.quote(what))
        if not self._boot_lock.acquire(blocking=False):
            return 409, {"error": "a boot is already in progress"}
        try:
            body = urlopen(Request(url, headers={"User-Agent": "cpc-pluto"}), timeout=20).read()
        except Exception as exc:
            return 502, {"error": "webMAN on %s did not take it (%s)" % (node, exc)}
        finally:
            self._boot_lock.release()
        print("  [PLAY:%s] %s" % (node, what))
        # webMAN answers with its own page either way; a refusal says so in the text.
        text = body.decode("utf-8", "replace").lower()
        if "not found" in text or "no such" in text:
            return 502, {"error": "webMAN could not find %s" % what}
        return 200, {"ok": True, "launched": what}

    def _ps3_category(self, node, rel):
        """PARAM.SFO CATEGORY the scan recorded for this copy ("" when unknown)."""
        try:
            doc = catalogue.store.load(self._catalogue_root(), "ps3")
        except Exception:
            return ""
        for g in doc["games"].values():
            for f in g["files"]:
                if f["node"] == node and f["path"] == rel:
                    return (f.get("category") or "").upper()
        return ""

    def _launch_desktop(self, system, path, game_key=""):
        """Open a ROM in the system's associated desktop emulator on this Mac (config/consoles.json
        systems.<x>.emulator, else defaultEmulator). -> (status, body) for _send.
        A homebrew game folder can ask for FLYCAST_SINGLE_THREADED=1 in its .env: Flycast then
        runs with threaded rendering off (DDG2 flickers otherwise, flycast#1079)."""
        cfg = self.__class__.consoles_config
        key = ((cfg.get("systems") or {}).get(system) or {}).get("emulator") or cfg.get("defaultEmulator")
        emu = (cfg.get("emulators") or {}).get(key or "")
        if not emu:
            return 400, {"error": "no emulator associated with %s" % system}
        if platform.system() != "Darwin":
            return 501, {"error": "desktop emulator launch is macOS only"}
        extra = []
        if key == "flycast" and game_key:
            flag = homebrew.game_env(self._repo_root(), system, game_key).get("FLYCAST_SINGLE_THREADED", "")
            if flag.strip().lower() in ("1", "yes", "true"):
                extra = ["-config", "config:rend.ThreadedRendering=no"]
        # newInstance: a copy of its own even when the app already runs (another session's
        # RetroArch); plain `open -a` would only bring that one forward and drop the args.
        cmd = ["open"] + (["-n"] if emu.get("newInstance") else []) + ["-a", emu["app"]]
        if emu.get("args"):
            # ~ is expanded so an emulator that needs a path of its own (RetroArch's core)
            # can be configured without hardcoding a home directory; {repo} points into this
            # repo (a node's homebrew dir carries the RetroArch settings its core runs with).
            cmd += ["--args"] + extra + [os.path.expanduser(a.replace("{rom}", path).replace("{repo}", self._repo_root()))
                                         for a in emu["args"]]
        else:
            cmd += (["--args"] + extra + [path]) if extra else [path]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if r.returncode != 0:
            return 502, {"error": (r.stdout or "open failed").strip()}
        print("  [PLAY:%s] %s%s" % (key, path, " (single-threaded)" if extra else ""))
        return 200, {"ok": True}

    def _handle_catalogue_open(self, system, rel):
        """Open a lab ROM's folder on this host (the lab node has no SMB share: it IS this
        machine). Guarded to stay under <ROMS_PATH>/<system>/roms, like /config/open."""
        roms = os.path.expanduser((self.__class__.config.get("ROMS_PATH") or "").strip())
        if not roms or not re.match(r"^[A-Za-z0-9_.-]+$", system):
            self._send(400, {"error": "no ROMS_PATH"}); return
        base = os.path.normpath(os.path.join(roms, system, "roms"))
        path = os.path.normpath(os.path.join(base, os.path.dirname(rel)))
        if os.path.commonpath([base, path]) != base or not os.path.isdir(path):
            self._send(400, {"error": "bad path"}); return
        print("  [OPEN:catalogue] -> %s" % path)
        open_path(path)
        self._send(200, {"status": "opened", "path": path})

    def _catalogue_sd_nodes(self):
        """Nodes whose games live on SD cards read through the Pi hub: SD_LABEL (one or more
        labels, comma-separated: a console can own several cards) + SD_ROMS_DIR (where the
        games sit on the card, e.g. SAROO/ISO). A node without SD_ROMS_DIR only backs up saves.
        SD_NAME_STRIP is an optional regex cut off a file NAME before its title is read, for a
        card that numbers its games ("157 Golden Axe Warrior (USA, Europe).sms"); the file
        itself is left alone. SD_SCAN_SKIP lists card dirs that hold no games (a GDEMU card's
        01 is its menu)."""
        out = {}
        for node, cfg in (self.__class__.node_roster or {}).items():
            labels = [l.strip() for l in (cfg.get("SD_LABEL") or "").split(",") if l.strip()]
            roms_dir = (cfg.get("SD_ROMS_DIR") or "").strip().strip("/")
            if labels and roms_dir:
                out[node] = {"labels": labels, "roms_dir": roms_dir, "hub": "pi",
                             "strip": (cfg.get("SD_NAME_STRIP") or "").strip() or None,
                             # SD_SCAN_SKIP: the card's own dirs that hold no games (GDEMU: 01)
                             "skip_dirs": [d.strip() for d in (cfg.get("SD_SCAN_SKIP") or "").split(",") if d.strip()],
                             # sub-folders of roms_dir whose files are a kind of their own
                             "kind_dirs": self._sd_scan_kind_dirs(cfg, roms_dir)}
        return out

    @staticmethod
    def _sd_send_dir(cfg, system, kind=None):
        """Folder on a card that copies of <system> are written into, relative to the card
        root. SD_ROMS_DIR says where to READ, which on a card holding several consoles is the
        root; writing needs one folder per console, so SD_SEND_DIRS maps them -- and a KIND
        can have its own folder too (the Mega EverDrive keeps tools apart from games):

            SD_SEND_DIRS=mastersystem:ROM A-Z,sg1000:ROM- SG1000 SC3000
            SD_SEND_DIRS=tool:Mega Drive/Tools

        A kind entry wins, then a system entry; neither falls back to SD_ROMS_DIR ("." = the
        card root). Games need no entry, so a card set up before kinds existed is unchanged."""
        pairs = [p.split(":", 1) for p in (cfg.get("SD_SEND_DIRS") or "").split(",") if ":" in p]
        dirs = {k.strip(): d.strip().strip("/") for k, d in pairs}
        if kind and kind != "game" and kind in dirs:
            return dirs[kind]
        if system in dirs:
            return dirs[system]
        d = (cfg.get("SD_ROMS_DIR") or "").strip().strip("/")
        return "" if d == "." else d

    def _send_kind_dirs(self, kind, cfg, system):
        """{kind: sub-folder under the games folder} for a card whose SD_SEND_DIRS gives a
        kind its own folder -- e.g. {"tool": "Tools"} when games go to "Mega Drive" and tools
        to "Mega Drive/Tools". The copy loop writes <sub>/<name>, which keeps "already there"
        checks and the rescan working unchanged."""
        if kind != "sd":
            return {}
        base = self._sd_send_dir(cfg, system)
        out = {}
        for k in ("tool", "mod", "translation"):
            d = self._sd_send_dir(cfg, system, k)
            if d and d != base:
                out[k] = os.path.relpath(d, base or ".")
        # SD_SEND_RANGES splits the games themselves into letter folders, because a cart menu
        # indexes one directory at a time: 677 ROMs in one folder is past what the
        # EverDrive-MD OS handles and the browser garbles and sorts at random.
        if self._sd_ranges(cfg):
            out["game"] = catalogue_send.RANGE_TOKEN
        return out

    @staticmethod
    def _sd_ranges(cfg):
        """The card's letter-range folders, in order: SD_SEND_RANGES=0-D,E-L,M-Q,R-S,T-Z."""
        return [r.strip().strip("/") for r in (cfg.get("SD_SEND_RANGES") or "").split(",") if r.strip()]

    # Where a PS3's games live, in the order the catalogue reads them: ISOs webMAN can
    # mount, folder games, and titles already installed on the drive (arcade PKGs and the
    # HEN tools included -- a title has to be catalogued to be bootable from Pluto).
    PS3_DIRS = [("/dev_hdd0/PS3ISO", "iso"), ("/dev_hdd0/GAMES", "folder"),
                ("/dev_hdd0/game", "installed")]

    def _catalogue_ftp_nodes(self):
        """Nodes whose games sit on a drive reachable only over FTP: FTP_PATH (the PS3,
        through webMAN -- there is no shell on it, so no remote scan program either)."""
        out = {}
        for node, cfg in (self.__class__.node_roster or {}).items():
            url = (cfg.get("FTP_PATH") or "").strip()
            if not url or (cfg.get("SD_LABEL") or "").strip():
                continue
            host = url.split("://", 1)[-1].strip("/").split("/")[0]
            if host:
                out[node] = {"host": host, "dirs": self.PS3_DIRS}
        return out

    @staticmethod
    def _ftp_client(timeout=30):
        """{"list", "read"} over plain FTP, anonymous (webMAN wants no login). LIST is
        parsed for name/dir/size; read() pulls a whole small file (PARAM.SFO)."""
        import ftplib

        def connect(host):
            f = ftplib.FTP()
            # The PS3 answers LIST with raw 8-bit bytes (a title in Latin-1 or Shift-JIS
            # is enough), and ftplib decodes the control channel as UTF-8 by default,
            # which raises instead of listing. latin-1 maps every byte to a character.
            f.encoding = "latin-1"
            f.connect(host, 21, timeout=timeout)
            f.login()
            return f

        def list_dir(host, path):
            f = connect(host)
            try:
                lines = []
                f.retrlines("LIST " + path, lines.append)
            finally:
                try: f.quit()
                except Exception: f.close()
            out = []
            for line in lines:
                parts = line.split(None, 8)
                if len(parts) < 9:
                    continue
                out.append((parts[8], line[:1] == "d", int(parts[4]) if parts[4].isdigit() else 0))
            return out

        def read(host, path):
            f = connect(host)
            try:
                chunks = []
                f.retrbinary("RETR " + path, chunks.append)
                return b"".join(chunks)
            finally:
                try: f.quit()
                except Exception: f.close()

        def put(host, path, local):
            """Upload as <name>.part, size-check, then rename -- the same contract the SSH
            copies keep, so an interrupted transfer never looks like a finished game."""
            part = path + ".part"
            f = connect(host)
            try:
                with open(local, "rb") as stream:
                    f.storbinary("STOR " + part, stream)
                want = os.path.getsize(local)
                got = f.size(part)
                if got is not None and got != want:
                    f.delete(part)
                    raise IOError("size mismatch: %s wrote %s of %s bytes" % (path, got, want))
                try:
                    f.delete(path)              # replacing: FTP rename will not overwrite
                except Exception:
                    pass
                f.rename(part, path)
            finally:
                try: f.quit()
                except Exception: f.close()

        def remove(host, path):
            """Delete a file, or a directory and everything under it (an installed title)."""
            f = connect(host)
            try:
                def rm(p):
                    try:
                        f.delete(p)
                        return
                    except Exception:
                        pass
                    lines = []
                    f.retrlines("LIST " + p, lines.append)
                    for line in lines:
                        parts = line.split(None, 8)
                        if len(parts) < 9 or parts[8] in (".", ".."):
                            continue
                        rm(p + "/" + parts[8])
                    f.rmd(p)
                rm(path)
            finally:
                try: f.quit()
                except Exception: f.close()

        return {"list": list_dir, "read": read, "put": put, "remove": remove}

    def _sd_scan_kind_dirs(self, cfg, roms_dir):
        """{kind: path under roms_dir} for the kind folders SD_SEND_DIRS names inside the
        scanned folder (a folder outside it is not scanned, so it cannot mark anything)."""
        out = {}
        # Only kinds that belong to a GAME, which is what a kind marks. A mod is a property of
        # the FILE (its [bracket] variant) and mods ride their base game's key, so marking from
        # a Mods/ folder filed the retail Sonic 1, Sonic 2 and Streets of Rage 2 as mods.
        for k in ("tool",):
            pairs = dict(p.split(":", 1) for p in (cfg.get("SD_SEND_DIRS") or "").split(",") if ":" in p)
            d = (pairs.get(k) or "").strip().strip("/")
            if not d:
                continue
            d = d.split(catalogue_send.GAME_TOKEN)[0].strip("/")      # Tools/<game> -> Tools
            root = "" if roms_dir in (".", "") else roms_dir + "/"
            if not root or d.startswith(root):
                out[k] = d[len(root):]
        return out

    def _catalogue_admin_nodes(self):
        """Nodes whose games live on a drive only root can read (PS2_HDD_BYTES: the PS2's
        APA HDD on this Mac). Pluto never reads it: it hands out a Terminal command
        (nodes/local/<node>/scripts/ps2hdd.py) that reads/writes the drive and POSTs the
        drive's game list back to /catalogue/<system>/scan/<node>. A drive on PS2_HDD_HOST
        (the Pi hub, passwordless sudo) is not one of these: Pluto drives it (_ps2_hub_*)."""
        return sorted(n for n, cfg in (self.__class__.node_roster or {}).items()
                      if (cfg.get("PS2_HDD_BYTES") or "").strip() and not self._ps2_hub(n))

    def _admin_command(self, node, args):
        import shlex
        script = os.path.normpath(os.path.join(self.__class__.base_dir, "..", "nodes", "local", node, "scripts", "ps2hdd.py"))
        return "sudo python3 " + " ".join(shlex.quote(a) for a in [script] + args)

    PS2_HUB_SCRIPT = "/opt/cpc/ps2/scripts/ps2hdd.py"     # the Pi's ps2 deploy payload

    def _ps2_hub(self, node):
        """The SSH alias of the machine a node's PS2 drive is plugged into (PS2_HDD_HOST), or ''."""
        return (((self.__class__.node_roster or {}).get(node) or {}).get("PS2_HDD_HOST") or "").strip()

    def _catalogue_hdd_nodes(self):
        """{node: list_files} for PS2 drives on the hub: sync reads the drive's game list there
        (ps2hdd.py list, under sudo) and merges it like any scan."""
        out = {}
        for n, cfg in (self.__class__.node_roster or {}).items():
            host = self._ps2_hub(n)
            if host and (cfg.get("PS2_HDD_BYTES") or "").strip():
                def list_files(host=host):
                    r = subprocess.run(["ssh", "-o", "ConnectTimeout=10", host,
                                        "sudo -n python3 %s list" % self.PS2_HUB_SCRIPT],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300)
                    if r.returncode != 0:
                        raise RuntimeError((r.stdout.strip() or r.stderr.strip() or "ps2hdd.py list failed").splitlines()[-1])
                    return json.loads(r.stdout.strip().splitlines()[-1])["files"]
                out[n] = list_files
        return out

    def _ps2_hub_run(self, node, args, emit):
        """Run nodes/local/<node>/scripts/ps2hdd-hub.py here (it sends each game to the hub and
        installs it there under sudo; the drive's list comes back through the scan POST).
        Every output line goes to emit. -> (returncode, lines)."""
        script = os.path.normpath(os.path.join(self.__class__.base_dir, "..", "nodes", "local", node, "scripts", "ps2hdd-hub.py"))
        p = subprocess.Popen([sys.executable, "-u", script] + list(args), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace")
        lines = []
        for line in p.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            emit(line)
        return p.wait(), lines

    def _netboot_run(self, target, cfg, system, src, emit):
        """Boot one copy on a netboot board (send.py "netboot"): the node that holds the copy runs
        nodes/local/<target>/scripts/netboot.py on its own file -- the Lab here, Batocera over SSH
        with the script on stdin (`python3 -`, as the scan goes) -- so the game travels once.
        Every output line goes to emit. -> (returncode, lines)."""
        script = os.path.normpath(os.path.join(self.__class__.base_dir, "..", "nodes", "local", target, "scripts", "netboot.py"))
        ip = (cfg.get("HOST_IP") or "").strip()
        rel = os.path.normpath(src.get("path") or "")
        if not rel or rel.startswith("..") or os.path.isabs(rel):
            raise catalogue_send.NotAvailable("bad path")
        if src["node"] == "lab":
            path = self._lab_rom(system, rel)
            if not path or not os.path.isfile(path):
                raise catalogue_send.SourceUnavailable("%s is not in the Lab library" % rel)
            argv, stdin = [sys.executable, "-u", script, ip, path], None
        elif src["node"] == "batocera":
            prefix = self._node_ssh_prefix("batocera")
            if not prefix:
                raise catalogue_send.NotAvailable("batocera has no ssh config")
            import shlex
            remote = " ".join(shlex.quote(a) for a in ["python3", "-u", "-", ip, "/userdata/roms/%s/%s" % (system, rel)])
            argv = prefix[:1] + ["-o", "ConnectTimeout=10"] + prefix[1:] + [remote]
            with open(script, "rb") as f:
                stdin = f.read()
        else:
            raise catalogue_send.NotAvailable("%s's copy can't boot on %s: send a Lab or Batocera copy" % (src["node"], target))
        if not self._boot_lock.acquire(blocking=False):
            raise catalogue_send.NotAvailable("a boot is already in progress")
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if stdin:
                p.stdin.write(stdin)
                p.stdin.close()
            lines = []
            for raw in p.stdout:
                line = raw.decode("utf-8", "replace").rstrip("\n")
                lines.append(line)
                emit(line)
            rc = p.wait()
        finally:
            self._boot_lock.release()
        print("  [NETBOOT:%s] %s:%s rc=%d" % (target, src["node"], rel, rc))
        return rc, lines

    def _handle_catalogue_send(self, system, body):
        """POST form of the send (see _catalogue_send_run): one JSON answer at the end."""
        lines = []
        try:
            result = self._catalogue_send_run(system, body, lines.append)
        except catalogue_send.NotAvailable as exc:
            self._send(400, {"error": str(exc), "lines": lines}); return
        self._send(200, dict(result, lines=result.get("lines") or lines))

    def _handle_catalogue_send_stream(self, system, body):
        """SSE form of the send, for the Media console: `line` events as it goes, a `command`
        event (JSON) when the target's strategy answers with a Terminal command, then `done`."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self._cors_headers()
        self.end_headers()

        def emit(event, data):
            try:
                for chunk in str(data).splitlines() or [""]:
                    self.wfile.write(("event: %s\ndata: %s\n\n" % (event, chunk)).encode("utf-8"))
                self.wfile.flush()
            except Exception:
                pass
        try:
            result = self._catalogue_send_run(system, body, lambda line: emit("line", line))
            if result.get("status") == "command":
                emit("command", json.dumps({"command": result["command"], "count": result.get("count")}))
            emit("done", "ok")
        except catalogue_send.NotAvailable as exc:
            emit("line", "ERROR " + str(exc))
            emit("done", "failed")
        except Exception as exc:
            emit("line", "send crashed: %s" % exc)
            emit("done", "failed")

    def _catalogue_send_run(self, system, body, emit):
        """POST /catalogue/<system>/send {node, files: [{node, path}] | all: true} -- copy games
        onto a node, whatever the node is. modules/catalogue/send.py plans the copies (skip what
        the target has, pick a source node, canonical names) and the target's strategy runs
        them; this handler never branches on the strategy. Answer: {status: "command", command}
        (run it in Terminal) or {status: "done", lines}; a 400 says why nothing was sent."""
        target = str(body.get("node") or "")
        # `from` = the node holding the copy (the drawer knows it). Defaulting to lab made a send
        # TO lab impossible: plan() drops any candidate already on the target, so source == target
        # filtered everything out and the send reported "nothing to copy".
        files = body.get("files") or ([{"node": body.get("from") or "lab", "path": body["path"]}]
                                      if body.get("path") else [])
        if not re.match(r"^[A-Za-z0-9_.-]+$", system) or not isinstance(files, list):
            raise catalogue_send.NotAvailable("bad request")
        target_cfg = self.__class__.config if target == "lab" else ((self.__class__.node_roster or {}).get(target) or {})
        kind = catalogue_send.strategy_for(target_cfg, target)
        if not kind:
            raise catalogue_send.NotAvailable("%s can't take games" % (target or "that node"))
        only_systems = [x.strip() for x in (target_cfg.get("SD_SEND_SYSTEMS") or "").split(",") if x.strip()]
        if only_systems and system not in only_systems:
            raise catalogue_send.NotAvailable("%s only takes %s games (SD_SEND_SYSTEMS)" % (target, ", ".join(only_systems)))
        roster = self.__class__.node_roster or {}
        sources = ["lab", "batocera"] + sorted(n for n in roster if n not in ("lab", "batocera", target))

        def locate(src):
            """Where the target's strategy can read a copy: lab = a local path, an SSH node =
            node:/path (Batocera's roms layout); anything else (SD cards) not yet."""
            if src["node"] == "lab":
                p = self._lab_rom(system, src["path"])
                return p if p and os.path.isfile(p) else None
            alias = ((roster.get(src["node"]) or {}).get("CUSTOM_SSH_ALIAS") or "").strip()
            if src["node"] == "batocera" and alias:
                return "%s:/userdata/roms/%s/%s" % (alias, system, os.path.normpath(src["path"]))
            return None

        with self._catalogue_lock:
            plan = catalogue_send.plan(self._catalogue_root(), system, target, sources,
                                       files=[f for f in files if isinstance(f, dict)], all_missing=bool(body.get("all")))
        emit("%s: %d to copy, %d skipped (%s)" % (target, len(plan["copies"]), len(plan["skipped"]), kind))
        # A send may have to unpack an archive to write the console's own layout; the files it
        # extracts live here until the copy is done.
        workdir = tempfile.mkdtemp(prefix="cpc-send-")
        ctx = {"target": target, "system": system, "locate": locate, "emit": emit,
               "command": lambda args: self._admin_command(target, args),
               "run": (lambda args: self._ps2_hub_run(target, args, emit)) if kind == "hdd" and self._ps2_hub(target) else None,
               "boot": (lambda src: self._netboot_run(target, target_cfg, system, src, emit)) if kind == "netboot" else None,
               "rom_ext": lambda src: self._send_rom_ext(system, src), "unpack": kind == "sd",
               "layout": (target_cfg.get("SD_LAYOUT") or "").strip().lower() if kind == "sd" else "",
               "card": self._send_dest(kind, target, target_cfg, system, ctx_emit=emit) if kind in ("local", "batocera", "sd", "ftp", "gdemu") else None,
               # gdemu reads a disc's IP.BIN at the source for openMenu's list
               "read_src": self._send_read_src, "find_ipbin": self._send_find_ipbin,
               "members": lambda src, ext: self._send_members(src, ext, workdir),
               # a kind with its own folder on the target (a card's Tools/): its copies go there
               "ranges": self._sd_ranges(target_cfg) if kind == "sd" else [],
               "kind_dirs": self._send_kind_dirs(kind, target_cfg, system)}
        try:
            result = catalogue_send.STRATEGIES[kind](plan, ctx)
        finally:
            import shutil
            shutil.rmtree(workdir, ignore_errors=True)
            for sk in plan["skipped"]:
                emit("skipped %s: %s" % (sk["game"], sk["why"]))
        result.update(strategy=kind, skipped=plan["skipped"])
        # A game skipped for any reason but "already there" was NOT sent: that is a failed send,
        # not a green one. (Skips were already reported line by line above.)
        failed = [sk for sk in plan["skipped"] if not str(sk.get("why") or "").lower().startswith("already")]
        if failed:
            raise catalogue_send.NotAvailable("%d game%s not sent (%d sent): %s" % (
                len(failed), "" if len(failed) == 1 else "s", result.get("count") or 0,
                "; ".join("%s: %s" % (sk["game"], sk["why"]) for sk in failed)))
        return result

    def _sd_pick_label(self, host, labels, want=None):
        """Which of a node's cards to write to (SD_LABEL can name several: SAROO,SAROO2).

        The first label used to win, so a second card was unreachable. What decides instead is
        which card is IN the hub, since only one sits in the reader at a time. `want` (a delete
        knows the card its copy is on) must be the one present: writing that path to the other
        card would delete or overwrite the wrong game.
        """
        if not labels:
            raise catalogue_send.NotAvailable("this node has no card (SD_LABEL is empty)")
        # udev writes a space in a label as \x20 in /dev/disk/by-label ("WII GAMES" -> "WII\x20GAMES")
        rc, out = _ssh_sh(host, r"""for l in "$@"; do e=$(printf %s "$l" | sed 's/ /\\x20/g'); [ -e "/dev/disk/by-label/$e" ] && echo "$l"; done""",
                         "pick", *labels)
        here = [l for l in out.split() if l in labels] if rc == 0 else []
        if not here:
            raise catalogue_send.NotAvailable("no card in the hub: put %s in and try again"
                                              % " or ".join(labels))
        if want:
            if want not in here:
                raise catalogue_send.NotAvailable("this copy is on %s, but the hub has %s: swap the card"
                                                  % (want, " and ".join(here)))
            return want
        if len(here) > 1:
            raise catalogue_send.NotAvailable("%s are both in the hub: pull the one you are not "
                                              "writing to" % " and ".join(here))
        return here[0]

    CARD_HEADROOM = 512 * 1024 * 1024     # room left over so a written file stays contiguous

    def _send_dest(self, kind, node, cfg, system, card_label=None, ctx_emit=None):
        """I/O for the file-per-game send strategies (modules/catalogue/send.py _files):
        {mount, exists, put, finish}. Every source is first fetched to a local temp file (a
        node:/path source over SSH, which must come back whole; a .zip unpacked to its ROM for
        cards), then written beside the target as .part, size-checked there, and renamed:
        a send never leaves an empty or partial file.
          local     <ROMS_PATH>/<system>/roms on this Mac
          batocera  /userdata/roms/<system> over SSH
          sd        the node's card in the Pi hub under SD_ROMS_DIR, mounted read-write"""
        import shlex
        import shutil
        import zipfile
        state = {"have": set(), "ours": False}
        roster = self.__class__.node_roster or {}

        def fetch(src, tmp, unpack):
            m = re.match(r"^([A-Za-z0-9_.-]+):(/.*)$", src)
            local = src
            if m:
                local = os.path.join(tmp, "src" + os.path.splitext(src)[1])
                with open(local, "wb") as f:
                    r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", m.group(1), "cat " + shlex.quote(m.group(2))],
                                       stdout=f, stderr=subprocess.PIPE, timeout=1800)
                if r.returncode != 0 or os.path.getsize(local) == 0:
                    raise catalogue_send.SourceUnavailable("could not read %s from %s: %s" % (
                        os.path.basename(m.group(2)), m.group(1), r.stderr.decode("utf-8", "replace").strip()[-200:] or "empty file"))
            if unpack and local.lower().endswith(".7z"):
                # one ROM inside (send.py skips a multi-file archive): unpack it, take that file
                x = os.path.join(tmp, "x7z")
                if not self._archive_extract(local, x):
                    raise catalogue_send.NotAvailable("could not unpack %s" % os.path.basename(local))
                files = [os.path.join(d, n) for d, _, ns in os.walk(x) for n in ns]
                files = [f for f in files if os.path.relpath(f, x) in self._real_files([os.path.relpath(f, x)])]
                if len(files) != 1:
                    raise catalogue_send.NotAvailable("%s holds %d files that could be the game, not one"
                                                      % (os.path.basename(local), len(files)))
                local = os.path.join(tmp, "rom")
                shutil.move(files[0], local)
                shutil.rmtree(x, ignore_errors=True)
            elif unpack and local.lower().endswith(".zip"):
                with zipfile.ZipFile(local) as z:
                    real = self._real_files([i for i in z.namelist() if not i.endswith("/")])
                    if len(real) != 1:
                        raise catalogue_send.NotAvailable("%s holds %d files that could be the game, not one"
                                                          % (os.path.basename(local), len(real)))
                    member = real[0]
                    rom = os.path.join(tmp, "rom")
                    with z.open(member) as zi, open(rom, "wb") as f:
                        shutil.copyfileobj(zi, f)
                local = rom
            if os.path.getsize(local) == 0:
                raise catalogue_send.NotAvailable("%s is empty at the source" % os.path.basename(src))
            return local

        ssh_sh = _ssh_sh                     # module-level: other methods use it too

        # One remote write, the same for Batocera and the Pi: .part, size check, rename.
        REMOTE_PUT = ('%s mkdir -p "$(dirname "$1")" && %s sh -c \'cat > "$1.part"\' _ "$1" && [ "$(stat -c %%s "$1.part")" = "$2" ] '
                      '&& %s mv "$1.part" "$1" || { %s rm -f "$1.part"; echo "size mismatch at the target"; exit 1; }')

        def rescan(only, **kw):
            lines = []
            now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                with self._catalogue_lock:
                    catalogue.sync(self._catalogue_root(), system, self.__class__.consoles_config,
                                   lambda n, argv, stdin=None: self._node_ssh(n, argv, timeout=600, connect_timeout=10, stdin=stdin),
                                   None, lines.append, now, only=[only], **kw)
            except Exception as exc:
                lines.append("WARN rescan failed, run Sync: %s" % exc)
            return lines

        if kind == "local":
            base = os.path.join(os.path.expanduser((self.__class__.config.get("ROMS_PATH") or "").strip()), system, "roms")

            def mount():
                os.makedirs(base, exist_ok=True)
                state["have"] = set(os.listdir(base))

            def put(src, name):
                with tempfile.TemporaryDirectory() as tmp:
                    local = fetch(src, tmp, False)
                    part = os.path.join(base, name + ".part")
                    os.makedirs(os.path.dirname(part), exist_ok=True)     # a disc's own folder
                    try:
                        shutil.copyfile(local, part)
                        if os.path.getsize(part) != os.path.getsize(local):
                            raise catalogue_send.NotAvailable("size mismatch writing %s" % name)
                        os.replace(part, os.path.join(base, name))
                    finally:
                        if os.path.exists(part):
                            os.remove(part)
                state["have"].add(name)

            def finish():
                return rescan("lab", lab_roms=(self.__class__.config.get("ROMS_PATH") or "").strip())

        elif kind == "ftp":
            # A PS3 through webMAN: no shell, so the same words (mount/exists/put/finish/
            # remove) are spoken over FTP. ISOs land in /dev_hdd0/PS3ISO, which is where
            # webMAN mounts them from; installed titles are not written this way.
            host = ((cfg.get("FTP_PATH") or "").strip().split("://", 1)[-1].strip("/").split("/")[0])
            client = self._ftp_client(timeout=120)
            base = "/dev_hdd0/PS3ISO"

            def mount():
                if not host:
                    raise catalogue_send.NotAvailable("%s has no FTP_PATH" % node)
                try:
                    entries = client["list"](host, base)
                except Exception as exc:
                    raise catalogue_send.NotAvailable("could not reach %s over FTP (%s)" % (node, exc))
                state["have"] = {n for n, is_dir, _sz in entries if not is_dir and n not in (".", "..")}

            def put(src, name):
                with tempfile.TemporaryDirectory() as tmp:
                    local = fetch(src, tmp, False)
                    try:
                        client["put"](host, base + "/" + name, local)
                    except Exception as exc:
                        raise catalogue_send.NotAvailable("copy failed for %s: %s" % (name, exc))
                state["have"].add(name)

            def finish():
                return rescan(node, ftp_nodes=self._catalogue_ftp_nodes(), ftp_client=client)

            def remove(rel):
                """Delete a file, or a whole installed title, under /dev_hdd0."""
                try:
                    client["remove"](host, "/dev_hdd0/" + rel.strip("/"))
                except Exception as exc:
                    raise catalogue_send.NotAvailable("could not delete %s on %s: %s" % (rel, node, exc))

        else:
            if kind == "batocera":
                host = ((roster.get("batocera") or {}).get("CUSTOM_SSH_ALIAS") or "batocera").strip()
                base, sudo = "/userdata/roms/" + system, ""
            else:
                host = ((roster.get("pi") or {}).get("CUSTOM_SSH_ALIAS") or "pipc").strip()
                labels = [l.strip() for l in (cfg.get("SD_LABEL") or "").split(",") if l.strip()]
                label = self._sd_pick_label(host, labels, card_label)
                mnt = "/mnt/cpc-sd/" + "".join(c for c in label if c.isalnum() or c in "-_")
                base, sudo = mnt + "/" + self._sd_send_dir(cfg, system), "sudo"

            def mount():
                if kind in ("sd", "gdemu"):
                    # These mountpoints are autofs, so touch the path FIRST: `mountpoint -q` is
                    # true for the autofs layer before the card is mounted, so a remount lands
                    # on autofs and the card then comes up read-only from fstab (the safe
                    # default) -- the copy died on "Read-only file system". After remounting,
                    # PROVE the folder is writable instead of trusting it.
                    rc, out = ssh_sh(host, r"""D=/dev/disk/by-label/$(printf %s "$1" | sed 's/ /\\x20/g'); [ -e "$D" ] || { echo "no card labelled $1 in the hub"; exit 2; }; """
                                           # the label can outlive the card: a card pulled out while mounted leaves its
                                           # device and mount behind, with the file names still listed from memory
                                           'sudo blockdev --getsize64 "$D" >/dev/null 2>&1 '
                                           '|| { echo "the card labelled $1 is no longer in the hub\'s reader"; exit 2; }; '
                                           'ls "$2" >/dev/null 2>&1; '
                                           'if mountpoint -q "$2"; then sudo mount -o remount,rw "$2" >/dev/null 2>&1; echo reused; '
                                           'else sudo mkdir -p "$2" && sudo mount "$D" "$2" && echo mounted; fi; '
                                           'sudo mkdir -p "$3" 2>/dev/null; '
                                           'sudo touch "$3/.cpc-write-test" 2>/dev/null && sudo rm -f "$3/.cpc-write-test" '
                                           '|| { echo "$2 is still read-only, nothing was copied"; exit 3; }; '
                                           'df -k --output=avail "$2" | tail -1 | tr -d " "; '
                                           # every copy already on the card, top level and inside the
                                           # kind/range folders, named the way a send names them
                                           'cd "$3" && find . -maxdepth 3 -type f -printf "%P\n" 2>/dev/null '
                                           # a listing that fails says so: its last line used to be shown as the error,
                                           # and that line was the last file name it had printed
                                           '|| { echo "could not list the files on the $1 card: it may be failing or half out of the reader"; exit 5; }',
                                           label, mnt, base)
                else:
                    rc, out = ssh_sh(host, 'mkdir -p "$1" && echo reused && ls -1 "$1"', base)
                if rc != 0:
                    raise catalogue_send.NotAvailable((out.strip().splitlines() or ["could not reach " + node])[-1])
                lines = out.splitlines()
                # a card also answers with its free space, on the line after the mount state
                if kind in ("sd", "gdemu") and len(lines) > 1 and lines[1].isdigit():
                    state["free"] = int(lines[1]) * 1024
                    lines = [lines[0]] + lines[2:]
                state["have"] = set(lines[1:])

            def put(src, name, convert=None):
                with tempfile.TemporaryDirectory() as tmp:
                    local = fetch(src, tmp, kind == "sd")
                    if convert == "rvz":
                        local = self._rvz_to_iso(local, tmp, name, ctx_emit)
                    size = os.path.getsize(local)
                    free = state.get("free")
                    # A card with barely any room left scatters a big file across the free space,
                    # and a console that reads the card itself pays for it: a 246MB Saturn track
                    # written into 3GB free came out in 11 extents (every game that boots is 1)
                    # and the cart hung before its menu. Refuse BEFORE writing it.
                    if free is not None and size > free - self.CARD_HEADROOM:
                        raise catalogue_send.NotAvailable(
                            "%s needs %s but the card has only %s free (a card needs %s spare for a "
                            "file to land in one piece): delete some games from it first"
                            % (name, _mb(size), _mb(free), _mb(self.CARD_HEADROOM)))
                    say = ctx_emit if (ctx_emit and size >= 32 * 1024 * 1024) else None
                    if say:
                        # a big file takes minutes over the hub's reader: say how far it got,
                        # every 10%, so a slow copy does not look like a stuck one
                        step = {"next": 10}

                        def progress(sent):
                            pct = sent * 100 // size
                            if pct >= step["next"] and pct < 100:
                                say("  %s: %d%% (%s of %s)" % (name, pct, _mb(sent), _mb(size)))
                                step["next"] = pct - pct % 10 + 10
                        say("  %s: copying %s" % (name, _mb(size)))
                        rc, out = _ssh_sh_feed(host, REMOTE_PUT % (sudo, sudo, sudo, sudo), base + "/" + name,
                                               str(size), path=local, progress=progress)
                    else:
                        with open(local, "rb") as stream:
                            rc, out = ssh_sh(host, REMOTE_PUT % (sudo, sudo, sudo, sudo), base + "/" + name,
                                             str(size), stdin=stream)
                    if rc == 0 and kind == "gdemu":
                        if say:
                            say("  %s: copied, reading it back to check" % name)
                        check(local, name)
                        if say:
                            say("  %s: checked" % name)
                if rc != 0:
                    raise catalogue_send.NotAvailable("copy failed for %s: %s" % (name, out.strip()[-200:]))
                if state.get("free") is not None:
                    state["free"] -= size
                    if size >= 32 * 1024 * 1024:            # only worth asking about a big file
                        fc, fo = ssh_sh(host, 'sudo filefrag "$1" 2>/dev/null | sed "s/.*: //"',
                                        base + "/" + name)
                        n = re.match(r"(\d+) extent", fo.strip())
                        if fc == 0 and n and int(n.group(1)) > 1:
                            (ctx_emit or (lambda _l: None))(
                                "WARN %s landed in %s pieces: a card this full fragments big files, "
                                "and the console may not read it" % (name, n.group(1)))
                state["have"].add(name)

            def unmount():
                if kind == "batocera":
                    return []
                # ALWAYS unmount, whoever mounted it. Linux's exfat driver raises the volume's
                # dirty flag when it mounts read-write and clears it on UNMOUNT -- a
                # `remount,ro` flushes the data and leaves the flag up. Linux and macOS ignore
                # a dirty volume; SAROO's own exFAT reader does not, and the cart stopped
                # booting off a card that read fine everywhere else. autofs mounts it again
                # (read-only, per fstab) the next time anything touches the path.
                rc, out = ssh_sh(host, self.SD_UMOUNT, "unmount", label)
                return [l for l in out.splitlines() if l.strip()] if rc == 0 else \
                       ["WARN could not unmount the card, so it may be left marked dirty: %s"
                        % out.strip()[-200:]]

            def rescan_after():
                if kind == "batocera":
                    return rescan("batocera")
                return rescan(node, sd_nodes=self._catalogue_sd_nodes())

            def finish():
                return unmount() + rescan_after()

            def check(local, name):
                """A GDEMU write must read back exactly: the hub's card reader has written junk
                before (its own USB command packets) while reporting success."""
                import hashlib
                h = hashlib.md5()
                with open(local, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                rc, out = ssh_sh(host, 'sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null; sudo md5sum "$1"',
                                 base + "/" + name)
                if rc != 0 or not out.strip().startswith(h.hexdigest()):
                    raise catalogue_send.NotAvailable("%s did not read back as written: the card or its reader "
                                                      "may be failing, nothing more was copied" % name)

            def put_bytes(data, name):
                with tempfile.TemporaryDirectory() as tmp:
                    local = os.path.join(tmp, "data")
                    with open(local, "wb") as f:
                        f.write(data)
                    put(local, name)

            def read(name, offset, length):
                """length bytes at offset of a file on the card (base64 over SSH)."""
                import base64
                rc, out = ssh_sh(host, 'sudo dd if="$1" bs=2048 iflag=skip_bytes,count_bytes skip="$2" count="$3" '
                                       'status=none | base64 -w0', base + "/" + name, str(offset), str(length))
                if rc != 0:
                    raise catalogue_send.NotAvailable("could not read %s on the card: %s" % (name, out.strip()[-200:]))
                return base64.b64decode(out.strip())

            def patch(name, offset, data):
                """Overwrite bytes in place in a file on the card, then read them back from the card
                itself. An offset at the file's end makes it longer (openMenu's list moved past the
                menu disc's last file: send.write_openmenu_ini)."""
                with tempfile.TemporaryFile() as tf:
                    tf.write(data)
                    tf.seek(0)
                    rc, out = ssh_sh(host, '[ -f "$1" ] || { echo "no $1 on the card"; exit 4; }; '
                                           'sudo dd of="$1" bs=2048 oflag=seek_bytes seek="$2" conv=notrunc status=none && sync',
                                     base + "/" + name, str(offset), stdin=tf)
                if rc != 0:
                    raise catalogue_send.NotAvailable("could not write %s on the card: %s" % (name, out.strip()[-200:]))
                ssh_sh(host, 'echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null')
                if read(name, offset, len(data)) != data:
                    raise catalogue_send.NotAvailable("%s did not read back as written: the card or its reader "
                                                      "may be failing" % name)

            def remove(rel):
                """rm -rf one file or disc folder under the node's ROM root (no Trash there).
                A path that is not there is an ERROR: `rm -rf` would exit 0 and the delete would
                look like it worked while the file stayed on the card."""
                rc, out = ssh_sh(host, '[ -e "$1" ] || { echo "not on the card: $1"; exit 4; }; %s rm -rf -- "$1"' % sudo,
                                 base + "/" + rel)
                if rc != 0:
                    raise catalogue_send.NotAvailable("could not delete %s on %s: %s" % (rel, node, out.strip()[-200:]))

        def put_rvz(src, name):
            put(src, name, convert="rvz")

        def put_wbfs(src, name, from_rvz=False, replace=False):
            """An ISO written as WBFS on a Wii drive: staged on the hub's own disk, then `wit copy`
            writes <name> on the card (data partition only, split only if over 4 GB).
            The staged ISO is always removed again."""
            rc, out = ssh_sh(host, 'command -v wit >/dev/null 2>&1 && echo ok || echo missing')
            if rc != 0 or "ok" not in out:
                raise catalogue_send.NotAvailable(
                    "wit (ISO to WBFS) is not installed on the hub, so %s was not written" % name)
            stage = "/var/tmp/cpc-wbfs"
            with tempfile.TemporaryDirectory() as tmp:
                local = fetch(src, tmp, kind == "sd")
                if from_rvz:
                    local = self._rvz_to_iso(local, tmp, name, ctx_emit)
                if catalogue_send.ID_TOKEN in name:
                    with open(local, "rb") as f:
                        gid = catalogue_send.disc_id(lambda _s, o, n: f.read(n), local)
                    if not gid:
                        raise catalogue_send.NotAvailable("%s has no game ID in its disc header, so it was not written"
                                                          % name.split(" [")[0])
                    name = name.replace(catalogue_send.ID_TOKEN, gid)
                # Already on the card? By the game's ID, not the folder's spelling: the same disc under
                # another title (or put there by hand) is still the same game and must not be sent twice.
                same_id = ("%s.wbfs" % name.rsplit("/", 1)[-1].rsplit(".", 1)[0]).lower()
                if (name in state["have"] or any(h.rsplit("/", 1)[-1].lower() == same_id for h in state["have"])) \
                        and not replace:
                    return False
                size = os.path.getsize(local)
                free = state.get("free")
                if free is not None and size > free - self.CARD_HEADROOM:
                    raise catalogue_send.NotAvailable(
                        "%s needs up to %s but the card has only %s free: delete some games from it first"
                        % (name, _mb(size), _mb(free)))
                rc, out = ssh_sh(host, 'mkdir -p "$1" && df -k --output=avail "$1" | tail -1 | tr -d " "', stage)
                if rc != 0 or not out.strip().isdigit() or int(out.strip()) * 1024 < size + self.CARD_HEADROOM:
                    raise catalogue_send.NotAvailable("the hub has no room to stage %s (%s)" % (name, _mb(size)))
                say = ctx_emit if ctx_emit else None
                if say:
                    say("  %s: copying %s to the hub" % (name.split(" [")[0], _mb(size)))
                try:
                    rc, out = _ssh_sh_feed(host, REMOTE_PUT % ("", "", "", ""), stage + "/in.iso", str(size),
                                           path=local, progress=lambda sent: None)
                    if rc != 0:
                        raise catalogue_send.NotAvailable("could not stage %s on the hub: %s" % (name, out.strip()[-200:]))
                    mount()         # staging took minutes: make sure the card is mounted read-write right now
                    if say:
                        say("  %s: writing it to the card as WBFS" % name.split(" [")[0])
                    rc, out = ssh_sh(host,
                                     'out=$(%s wit copy "$1" --DEST "$2" --wbfs --psel data --auto-split 2>&1); rc=$?; '
                                     'if [ $rc -ne 0 ]; then echo "$out" | tail -3; '
                                     '%s rm -f "$2" "${2%%.wbfs}.wbf1" "${2%%.wbfs}.wbf2"; %s rmdir "$(dirname "$2")" 2>/dev/null; exit 1; fi'
                                     % (sudo, sudo, sudo), stage + "/in.iso", base + "/" + name)
                finally:
                    ssh_sh(host, 'rm -f "$1" "$1.part"', stage + "/in.iso")
            if rc != 0:
                raise catalogue_send.NotAvailable("wit could not write %s: %s" % (name, out.strip()[-200:]))
            state["have"].add(name)
            if state.get("free") is not None:
                state["free"] -= size
            return name

        card = {"mount": mount, "exists": lambda name: name in state["have"], "put": put, "finish": finish,
                "put_wbfs": put_wbfs}
        if kind in ("sd", "gdemu"):
            if kind == "sd":
                card["put_rvz"] = put_rvz
            # ONE job at a time per card (the same rule GDEMU has): a send's finish unmounts the card, so
            # overlapping jobs made the first to finish pull it out from under the other, and wit then
            # found no card ("Can't create directory ... No such file").
            lock = catalogue.card_lock(label)
            raw_mount = card["mount"]

            held = {"v": False}     # this card object's own hold: Repair mounts again to re-list the files, which must not take the lock twice

            def mount_locked():
                if held["v"]:
                    raw_mount()
                    return
                if lock.busy and ctx_emit:
                    ctx_emit("another job is using the %s card: waiting for it to finish" % label)
                lock.acquire()
                held["v"] = True
                try:
                    raw_mount()
                except BaseException:
                    held["v"] = False
                    lock.release()
                    raise

            def finish_locked():
                # the card is let go once it is unmounted, BEFORE the rescan: the rescan scans in
                # a thread pool, and its worker waiting for this lock (held by the send's thread)
                # hung every SD/GDEMU send at its end, holding the card for good
                try:
                    lines = unmount()
                finally:
                    if held["v"]:
                        held["v"] = False
                        lock.release()
                return lines + rescan_after()
            card["mount"], card["finish"] = mount_locked, finish_locked
        if kind != "local":
            card["remove"] = remove
        if kind == "gdemu":
            card.update(files=lambda: sorted(state["have"]), read=read, patch=patch, put_bytes=put_bytes)

            def remove_slot(rel):
                # a slot goes whole, and the slots after it move down so GDEMU still sees them in a row, with openMenu's
                # list rebuilt: Repair's steps (send.gdemu_repair), holding the card's lock
                m = re.match(r"^(\d\d)(/|$)", rel)
                if not m or int(m.group(1)) == int(catalogue_send.GDEMU_MENU):
                    raise catalogue_send.NotAvailable("%s is not a game slot on the GDEMU card" % rel)
                catalogue_send.gdemu_repair(card, lambda line: print("  [GDEMU] " + line), drop=[int(m.group(1))])
            card["remove"] = remove_slot

            # Repair's own words (send.gdemu_repair): a whole slot folder, by number only.
            def clear(slot, keep=()):
                # keep: file names inside the slot that stay (tracks the card already holds unchanged)
                rc, out = ssh_sh(host, '[ -d "$1" ] || { echo "no slot $1 on the card"; exit 4; }; '
                                       'if [ $# -eq 1 ]; then sudo rm -rf -- "$1"; exit; fi; '
                                       'cd "$1" || exit 4; shift; '
                                       'for f in * .[!.]*; do [ -e "$f" ] || continue; '
                                       'for k in "$@"; do [ "$f" = "$k" ] && continue 2; done; '
                                       'sudo rm -rf -- "$f"; done',
                                 "%s/%02d" % (base, slot), *keep)
                if rc != 0:
                    raise catalogue_send.NotAvailable("could not delete slot %02d: %s" % (slot, out.strip()[-200:]))

            def card_md5(name, size):
                """md5 of a file on the card read from the card itself (caches dropped), or None when
                the file is not exactly `size` bytes: no point reading a gigabyte that cannot match."""
                rc, out = ssh_sh(host, '[ "$(sudo stat -c %s "$1")" = "$2" ] || exit 6; sync; '
                                       'echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null; sudo md5sum "$1"',
                                 base + "/" + name, str(size))
                return out.split()[0] if rc == 0 and out.split() else None

            def move(old, new):
                rc, out = ssh_sh(host, '[ -d "$1" ] || { echo "no slot $1 on the card"; exit 4; }; '
                                       '[ -e "$2" ] && { echo "slot $2 is taken"; exit 5; }; sudo mv -- "$1" "$2"',
                                 "%s/%02d" % (base, old), "%s/%02d" % (base, new))
                if rc != 0:
                    raise catalogue_send.NotAvailable("could not move slot %02d to %02d: %s" % (old, new, out.strip()[-200:]))
            def clean_mac():
                """Delete what a Mac leaves on a card it mounts: ._ shadow files, .DS_Store, and
                the Spotlight / fsevents / Trash folders. -> what was removed, one line each."""
                rc, out = ssh_sh(host, 'cd "$1" || exit 4; '
                                       'find . -maxdepth 3 -type f \\( -name "._*" -o -name .DS_Store \\) -print -exec sudo rm -f {} +; '
                                       'for d in .Spotlight-V100 .fseventsd .Trashes .TemporaryItems; do '
                                       '[ -e "$d" ] && sudo rm -rf -- "$d" && echo "./$d/"; done; true', base)
                if rc != 0:
                    raise catalogue_send.NotAvailable("could not clean the card: %s" % out.strip()[-200:])
                return [l[2:] for l in out.splitlines() if l.startswith("./")]
            card.update(clear=clear, move=move, clean_mac=clean_mac, md5=card_md5)
        return card

    # Archive readers a send can use: .zip from the stdlib, .7z through the 7z command when
    # it is installed. An archive we cannot open is skipped by send.py, never copied to a card.
    @staticmethod
    def _archive_list(path):
        """Names inside an archive, or [] when it cannot be read here."""
        import shutil, zipfile
        if path.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(path) as z:
                    return [n for n in z.namelist() if not n.endswith("/")]
            except Exception:
                return []
        if path.lower().endswith(".7z"):
            exe = shutil.which("7z") or shutil.which("7za")
            if not exe:
                return []
            r = subprocess.run([exe, "l", "-ba", "-slt", path], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=300)
            return Handler._slt_files(r.stdout.decode("utf-8", "replace"))
        return []

    @staticmethod
    def _slt_files(text):
        """File names (not folders) from `7z l -slt` output: a block per entry, a folder is "Folder = +" or Attributes starting with D."""
        out, path, folder = [], None, False
        for line in text.splitlines() + [""]:
            if line.startswith("Path = "):
                path, folder = line[7:].strip(), False
            elif line.startswith("Folder = "):
                folder = folder or line.endswith("+")
            elif line.startswith("Attributes = "):
                folder = folder or line[13:].strip().startswith("D")      # 7z marks a folder "D"
            elif not line.strip() and path is not None:
                if not folder:
                    out.append(path)
                path = None
        return out

    @staticmethod
    def _archive_extract(path, dest):
        """Unpack an archive into dest. -> True when it worked."""
        import shutil, zipfile
        if path.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(path) as z:
                    z.extractall(dest)
                return True
            except Exception:
                return False
        exe = shutil.which("7z") or shutil.which("7za")
        if not exe:
            return False
        r = subprocess.run([exe, "x", "-y", "-o" + dest, path], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3600)
        return r.returncode == 0

    @staticmethod
    def _rvz_to_iso(local, tmp, name, emit=None):
        """An .rvz (Dolphin's compressed disc image) as a plain ISO beside it, with nodtool, which
        also checks the result against the Redump hashes. -> the ISO's path."""
        import shutil
        exe = shutil.which("nodtool")
        if not exe:
            raise catalogue_send.NotAvailable("nodtool is not installed here, so %s (an .rvz) can't be converted"
                                              % name.split(" [")[0])
        out = os.path.join(tmp, "disc.iso")
        if emit:
            emit("  %s: converting the .rvz to an ISO" % name.split(" [")[0].split("/")[0])
        r = subprocess.run([exe, "convert", local, out], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=3600)
        if r.returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) == 0:
            if os.path.exists(out):
                os.remove(out)
            raise catalogue_send.NotAvailable("nodtool could not convert %s: %s" % (
                name.split(" [")[0], r.stdout.decode("utf-8", "replace").strip()[-200:]))
        if os.path.dirname(os.path.abspath(local)) == os.path.abspath(tmp):
            os.remove(local)                # our own fetched copy: no longer needed, room for the ISO
        return out                          # (a lab file is never touched: only what is in tmp goes)

    def _send_rom_ext(self, system, src):
        """What the copy will BE on the target: the ROM's own extension, and for an archive the
        extension of what is inside it -- a .cue in there means a disc, so the send writes the
        game's folder (the layout a card expects) instead of copying the archive."""
        path = src.get("inner") or src["path"]
        ext = os.path.splitext(path)[1]
        if ext.lower() in self.ARCHIVES and not src.get("inner"):
            local = self._lab_rom(system, src["path"]) if src.get("node") == "lab" else None
            names = self._archive_list(local) if local else (
                self._remote_archive_list(system, src["path"]) if src.get("node") == "batocera" else [])
            inner = next((n for n in names if os.path.splitext(n)[1].lower() in self.DESCRIPTORS), None)
            if inner:
                return os.path.splitext(inner)[1]
            real = self._real_files(names)
            if len(real) == 1:
                return os.path.splitext(real[0])[1]
        return ext

    ARCHIVES = (".zip", ".7z")
    DESCRIPTORS = (".cue", ".gdi")
    # what an uploader leaves beside the game in an archive: not part of it, never sent
    ARCHIVE_JUNK = (".url", ".txt", ".nfo", ".diz", ".jpg", ".jpeg", ".png", ".gif", ".sfv", ".md5",
                    ".sha1", ".crc", ".html", ".htm", ".lnk", ".ini", ".db", ".dat", ".xml")

    @classmethod
    def _real_files(cls, names):
        """The archive's members that can be the game: its files without the uploader's extras."""
        return [n for n in names if os.path.splitext(n)[1].lower() not in cls.ARCHIVE_JUNK
                and not os.path.basename(n).startswith(".")]

    def _remote_archive_list(self, system, path):
        """Names inside an archive on the Batocera box (its own 7z reads .zip and .7z), [] when
        it cannot be listed: the archive itself stays on the box, only the listing travels."""
        rom = "/userdata/roms/%s/%s" % (system, os.path.normpath(path))
        # the box's `7z` cannot find its plugin; `7zr` (the stock .7z reader) works
        rc, out = self._node_ssh("batocera", ["7zr", "l", "-ba", "-slt", rom], timeout=300, connect_timeout=6)
        return self._slt_files(out) if rc == 0 else []

    def _fetch_remote(self, src, workdir):
        """node:/path -> a local copy in workdir (the archive 7z has to read from a file)."""
        import shlex
        m = re.match(r"^([A-Za-z0-9_.-]+):(/.*)$", src)
        if not m:
            return src
        local = os.path.join(workdir, "r%d%s" % (abs(hash(src)), os.path.splitext(src)[1]))
        if not os.path.exists(local):
            with open(local, "wb") as f:
                r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", m.group(1), "cat " + shlex.quote(m.group(2))],
                                   stdout=f, stderr=subprocess.PIPE, timeout=1800)
            if r.returncode != 0:
                os.remove(local)
                raise catalogue_send.SourceUnavailable("could not read %s from %s" % (os.path.basename(m.group(2)), m.group(1)))
        return local

    def _disc_in_archive(self, path, workdir):
        """Unpack an archive holding a disc and return its descriptor (.cue/.gdi) path.

        A card wants the console's own layout -- SAROO reads SAROO/ISO/<game>/<game>.cue plus
        its (Track NN).bin files -- so an archived disc has to be opened and written out that
        way. Copying the archive in instead is what stopped the SAROO cart booting.
        """
        dest = os.path.join(workdir, "x%d" % abs(hash(path)))
        if not os.path.isdir(dest):
            os.makedirs(dest)
            if not self._archive_extract(path, dest):
                raise catalogue_send.NotAvailable("could not unpack %s" % os.path.basename(path))
        found = [os.path.join(r, f) for r, _d, fs in os.walk(dest) for f in fs
                 if os.path.splitext(f)[1].lower() in self.DESCRIPTORS]
        if not found:
            raise catalogue_send.NotAvailable("%s holds no .cue or .gdi" % os.path.basename(path))
        return sorted(found)[0]

    def _send_members(self, src, ext, workdir=None):
        """A .gdi/.cue disc as the files a send copies: [(source, file name, is_descriptor)].
        src is what locate() returned: a local path or node:/path (read over SSH), or an
        archive holding the disc, which is unpacked into workdir first."""
        import shlex
        if workdir and src.lower().endswith(self.ARCHIVES):
            src = self._disc_in_archive(self._fetch_remote(src, workdir), workdir)
            ext = os.path.splitext(src)[1]
        m = re.match(r"^([A-Za-z0-9_.-]+):(/.*)$", src)
        if m:
            r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", m.group(1), "cat " + shlex.quote(m.group(2))],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            if r.returncode != 0:
                raise catalogue_send.SourceUnavailable("could not read %s from %s" % (os.path.basename(m.group(2)), m.group(1)))
            text = r.stdout.decode("utf-8", "replace")
        else:
            with open(src, encoding="utf-8", errors="replace") as f:
                text = f.read()
        tracks = catalogue_send.disc_tracks(text, ext)
        if not tracks:
            raise catalogue_send.NotAvailable("%s lists no track files" % os.path.basename(src))
        folder = src.rsplit("/", 1)[0]
        return [(src, src.rsplit("/", 1)[1], True)] + [(folder + "/" + t, t, False) for t in tracks]

    @staticmethod
    def _send_read_src(src, offset, length):
        """length bytes at offset of a send source: a local path or node:/path (over SSH)."""
        import shlex
        m = re.match(r"^([A-Za-z0-9_.-]+):(/.*)$", src)
        if not m:
            with open(src, "rb") as f:
                f.seek(offset)
                return f.read(length)
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", m.group(1),
                            "dd if=%s bs=65536 iflag=skip_bytes,count_bytes skip=%d count=%d status=none"
                            % (shlex.quote(m.group(2)), offset, length)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
        if r.returncode != 0:
            raise catalogue_send.SourceUnavailable("could not read %s from %s" % (os.path.basename(m.group(2)), m.group(1)))
        return r.stdout

    @classmethod
    def _send_find_ipbin(cls, src):
        """A .cdi's IP.BIN: where it sits depends on the image's sessions, so find its signature."""
        sig, chunk, off, tail = b"SEGA SEGAKATANA ", 4 << 20, 0, b""
        while True:
            data = cls._send_read_src(src, off, chunk)
            if not data:
                raise catalogue_send.NotAvailable("%s has no Dreamcast IP.BIN" % os.path.basename(src))
            buf = tail + data
            i = buf.find(sig)
            if i >= 0:
                start = off - len(tail) + i
                return cls._send_read_src(src, start, 0x100)
            tail, off = buf[-len(sig):], off + len(data)

    def _handle_catalogue_scan_post(self, system, node, body):
        """POST /catalogue/<system>/scan/<node> {files: [{path, size}]}: a node's complete game
        list read outside the API (the admin command), merged like a sync scan."""
        files = body.get("files")
        if not re.match(r"^[A-Za-z0-9_.-]+$", system) or not isinstance(files, list) \
                or not all(isinstance(f, dict) and f.get("path") for f in files):
            self._send(400, {"error": "body must be {files: [{path, size}]}"}); return
        if not self._catalogue_lock.acquire(blocking=False):
            self._send(409, {"error": "a catalogue sync is already running"}); return
        lines = []
        try:
            now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            catalogue.merge_posted(self._catalogue_root(), system, node, files, self.__class__.consoles_config,
                                   self._catalogue_saves, lines.append, now)
        except ValueError as exc:
            self._send(400, {"error": str(exc)}); return
        finally:
            self._catalogue_lock.release()
        print("  [CATALOGUE:%s] %s" % (node, " | ".join(lines)))
        self._send(200, {"ok": True, "lines": lines})

    def _handle_catalogue_delete(self, system, game, node, rel):
        """Delete a copy. Lab: move it to this Mac's Trash (Finder, so Put Back works). Another
        node Media can send to (Batocera, an SD card): removed for good (no Trash there) through
        the same writer a send uses, then rescanned. Either way it's dropped from the catalogue,
        and a game in its own folder (.gdi/.cue + tracks) goes as the whole folder, unless other
        catalogued games share that folder. Nodes that can't be written answer with why."""
        if node != "lab":
            self._delete_node_copy(system, game, node, rel); return
        path = self._lab_rom(system, rel)
        if not path:
            self._send(404, {"error": "no such file in the lab ROMs"}); return
        target = path
        if "/" in rel.replace("\\", "/"):
            # the same rule as a card: a disc takes its own folder, any other file just itself
            doc = catalogue.store.load(self._catalogue_root(), system)
            peers = [dict(f, card="") for g in doc["games"].values() for f in g["files"] if f["node"] == "lab"]
            what = catalogue_send.card_target(rel.replace("\\", "/"), "", peers)
            if what != rel.replace("\\", "/"):
                target = self._lab_rom(system, what) or path
        if not self._catalogue_lock.acquire(blocking=False):
            self._send(409, {"error": "a catalogue sync is running, try again when it's done"}); return
        try:
            if platform.system() != "Darwin":
                self._send(501, {"error": "moving to the Trash is macOS only"}); return
            script = 'tell application "Finder" to delete (POSIX file %s as alias)' % json.dumps(target)
            r = subprocess.run(["osascript", "-e", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
            if r.returncode != 0 or os.path.exists(target):
                self._send(502, {"error": "could not move to the Trash: %s" % (r.stdout or "").strip()[-200:]}); return
            catalogue.forget_file(self._catalogue_root(), system, game, node, rel, removed_from_disk=True)
        except ValueError as exc:
            self._send(400, {"error": str(exc)}); return
        finally:
            self._catalogue_lock.release()
        print("  [CATALOGUE:delete] %s -> Trash" % target)
        self._send(200, {"ok": True, "trashed": target})

    def _delete_node_copy(self, system, game, node, rel):
        import posixpath
        if not re.match(r"^[A-Za-z0-9_.-]+$", system):
            self._send(400, {"error": "bad system"}); return
        clean = posixpath.normpath(rel.replace("\\", "/"))
        if not rel or clean.startswith(("..", "/")) or clean == ".":
            self._send(400, {"error": "bad path"}); return
        doc = catalogue.store.load(self._catalogue_root(), system)
        files = [f for g in doc["games"].values() for f in g["files"] if f["node"] == node]
        copy = next((f for f in (doc["games"].get(game) or {}).get("files", []) if f["node"] == node and f["path"] == rel), None)
        if copy is None:
            self._send(404, {"error": "no such copy in the catalogue"}); return
        cfg = (self.__class__.node_roster or {}).get(node) or {}
        kind = catalogue_send.strategy_for(cfg, node)
        if kind not in ("batocera", "sd", "gdemu"):
            self._send(400, {"error": "%s can't delete games from here (no writable ROM folder)" % (cfg.get("NODE_NAME") or node)}); return
        card_label = (copy.get("card") or "").strip()
        # what to remove under the node's ROM base: the card label comes off the stored path,
        # and a disc's own folder wins over its descriptor (send.card_target, tested there)
        target = catalogue_send.card_target(clean, card_label, [dict(f) for f in files])
        try:
            card = self._send_dest(kind, node, cfg, system, card_label or None)
            card["mount"]()
            try:
                card["remove"](target)
            finally:
                card["finish"]()                                      # sd: flush + unmount; then rescan
        except catalogue_send.NotAvailable as exc:
            self._send(502, {"error": str(exc)}); return
        if not self._catalogue_lock.acquire(timeout=60):
            self._send(409, {"error": "deleted, but a catalogue sync is running: run Sync to refresh"}); return
        try:
            catalogue.forget_file(self._catalogue_root(), system, game, node, rel, removed_from_disk=True)
        except ValueError:
            pass                                                      # the rescan already dropped it
        finally:
            self._catalogue_lock.release()
        print("  [CATALOGUE:delete] %s:%s" % (node, target))
        self._send(200, {"ok": True, "deleted": "%s:%s" % (node, target)})

    def _handle_catalogue_forget(self, system, game, node, rel):
        """Remove one DELETED copy from the catalogue (it's gone from the node's disk)."""
        if not re.match(r"^[A-Za-z0-9_.-]+$", system):
            self._send(400, {"error": "bad system"}); return
        if not self._catalogue_lock.acquire(blocking=False):
            self._send(409, {"error": "a catalogue sync is running, try again when it's done"}); return
        try:
            catalogue.forget_file(self._catalogue_root(), system, game, node, rel)
        except ValueError as exc:
            self._send(400, {"error": str(exc)}); return
        finally:
            self._catalogue_lock.release()
        self._send(200, {"ok": True})

    def _catalogue_saves(self, system):
        """{rom stem (lower): [nodes holding a save]} from the Dropbox ledger, or None."""
        try:
            token = _dropbox_access_token(self.__class__.node_roster)
        except DropboxAuthError:
            return None
        if not token:
            return None
        out = {}
        for rel, entry in _load_ledger(token, "%s/%s/%s" % (_SAVES_ROOT, system, _LEDGER_NAME)).items():
            stem = os.path.splitext(os.path.basename(rel))[0].lower()
            out[stem] = sorted(set(out.get(stem, [])) | set((entry.get("seen") or {}).keys()))
        return out

    def _handle_catalogue_sync_stream(self, system):
        """SSE: sync one system (or '*') into the local catalogue. Same line/done events
        as the deploy stream, so the console component can show it."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self._cors_headers()
        self.end_headers()

        def emit(event, data):
            try:
                self.wfile.write(("event: %s\ndata: %s\n\n" % (event, data)).encode("utf-8"))
                self.wfile.flush()
            except Exception:
                pass

        if not self._catalogue_lock.acquire(blocking=False):
            emit("line", "a catalogue sync is already running")
            emit("done", "failed:busy"); return
        try:
            now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            catalogue.sync(
                self._catalogue_root(), system,
                self.__class__.consoles_config,
                lambda node, argv, stdin=None: self._node_ssh(node, argv, timeout=600, connect_timeout=10, stdin=stdin),
                self._catalogue_saves, lambda line: emit("line", line), now,
                lab_roms=(self.__class__.config.get("ROMS_PATH") or "").strip() or None,
                sd_nodes=self._catalogue_sd_nodes(), ftp_nodes=self._catalogue_ftp_nodes(),
                ftp_client=self._ftp_client(),
                admin_nodes={n: self._admin_command(n, ["sync"]) for n in self._catalogue_admin_nodes()},
                hdd_nodes=self._catalogue_hdd_nodes(),
                boot_nodes=[n for n, c in (self.__class__.node_roster or {}).items()
                            if catalogue_send.strategy_for(c, n) == "netboot"])
            emit("done", "ok")          # per-node / per-system failures are WARN lines above
        except Exception as exc:
            emit("line", "sync crashed: %s" % exc)
            emit("done", "failed:%s" % exc)
        finally:
            self._catalogue_lock.release()

    # Which nodes have a saves back-up wired (the same engines the node drawer's buttons run):
    # batocera mirrors /userdata/saves, vmu reads the card through the Pi, and every node with
    # an SD_LABEL backs its card up when the card is in the hub. Everything else in the roster
    # honestly has none yet -- see catalogue/TASKS.md.
    SAVES_NODES = ("batocera", "vmu", "ps3")

    def _handle_catalogue_saves_stream(self, system):
        """SSE: back up saved games for ONE console ('*' = every node, everything it holds).
        Only the nodes that hold that console and have a back-up wired run, so backing up the
        GBA card does not ask for the other four cards or touch anyone else's saves. Same
        line/step/done events as the sync stream, so the same console component shows it. The
        engines also post their summaries to the chat feed, as they do from the node drawer."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self._cors_headers()
        self.end_headers()

        def emit(event, data):
            try:
                self.wfile.write(("event: %s\ndata: %s\n\n" % (event, data)).encode("utf-8"))
                self.wfile.flush()
            except Exception:
                pass

        roster = self.__class__.node_roster or {}
        only = None if system == "*" else system
        node_consoles = (self.__class__.consoles_config or {}).get("nodeConsoles") or {}

        def holds(node):
            cs = node_consoles.get(node) or []
            return only is None or "*" in cs or only in cs

        jobs = []                      # (node, callable(emit)) in the order they run
        for node in self.SAVES_NODES:
            if node not in roster:
                continue
            if not holds(node):
                continue
            if node == "batocera":
                jobs.append((node, lambda say: _sync_batocera(roster, say, only)))
            elif node == "ps3":
                jobs.append((node, lambda say: _sync_ps3(roster, say, only, self._ftp_client(timeout=120))))
            elif only in (None, _VMU_CONSOLE):
                jobs.append((node, lambda say: _sync_vmu_to_cloud(roster, say)))
        for node in sorted(roster):
            if node in self.SAVES_NODES or not (roster[node].get("SD_LABEL") or "").strip():
                continue
            if not holds(node):
                continue
            jobs.append((node, lambda say, n=node: _sd_backup(n, roster, self.__class__.consoles_config, say, only)))
        if not jobs:
            emit("line", "no node with a saves back-up holds %s yet" % system)
            emit("done", "ok"); return
        failed = []
        for node, run in jobs:
            emit("step", node)
            emit("line", "%s: backing up saves to Dropbox" % node)
            try:
                run(lambda line, n=node: emit("line", "%s: %s" % (n, line)))
            except Exception as exc:
                failed.append(node)
                emit("line", "WARN %s: back-up failed, skipped (%s)" % (node, exc))
        emit("done", "ok" if not failed else "failed:%s" % ", ".join(failed))

    # ── Translation flow (Batocera fast flow) ──────────────────────────────────

    def _node_read_file(self, node_id, path, timeout=60):
        """Bytes of one file on a node over SSH (same alias/host rule as _node_ssh), or None."""
        import shlex
        cfg   = self.__class__.node_roster.get(node_id) or {}
        alias = (cfg.get("CUSTOM_SSH_ALIAS") or "").strip()
        host  = (cfg.get("HOST_IP") or "").strip()
        if alias:
            prefix = ["ssh", "-o", "ConnectTimeout=10", alias]
        elif host:
            user = (cfg.get("SSH_USER") or "").strip()
            key  = os.path.expanduser((cfg.get("SSH_KEY_PATH") or "~/.ssh/id_rsa").strip())
            prefix = ["ssh", "-o", "ConnectTimeout=10", "-i", key, "-o", "StrictHostKeyChecking=no", "%s@%s" % (user, host)]
        else:
            return None
        try:
            r = subprocess.run(prefix + ["cat -- " + shlex.quote(path)], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=timeout)
            return r.stdout if r.returncode == 0 else None
        except Exception:
            return None

    def _node_ssh_prefix(self, node_id):
        """The ssh command line for a node (its .env: CUSTOM_SSH_ALIAS wins, else SSH_USER@HOST_IP + key), or None."""
        cfg   = self.__class__.node_roster.get(node_id) or {}
        alias = (cfg.get("CUSTOM_SSH_ALIAS") or "").strip()
        host  = (cfg.get("HOST_IP") or "").strip()
        if alias:
            return ["ssh", alias]
        if host and host not in ("localhost", "127.0.0.1"):
            user = (cfg.get("SSH_USER") or "").strip()
            key  = os.path.expanduser((cfg.get("SSH_KEY_PATH") or "~/.ssh/id_rsa").strip())
            return ["ssh", "-i", key, "-o", "StrictHostKeyChecking=no", "%s@%s" % (user, host)]
        return None

    def _node_ssh(self, node_id, argv, timeout=300, connect_timeout=None, stdin=None):
        """Run argv on a node over SSH, using its .env -- the same local/remote
        rule as deploy.sh: CUSTOM_SSH_ALIAS wins, else SSH_USER@HOST_IP + key.
        Args are shell-quoted for the remote side (roms paths have spaces).
        connect_timeout (s) fails fast on a powered-off box instead of the OS's ~75s.
        stdin (str) is piped to the remote command -- use it for program text: Batocera's
        dropbear drops any command line over ~9000 chars.
        Returns (returncode, combined_output)."""
        import shlex
        prefix = self._node_ssh_prefix(node_id)
        if not prefix:
            return (1, "node '%s' has no ssh config" % node_id)
        if connect_timeout:
            prefix[1:1] = ["-o", "ConnectTimeout=%d" % connect_timeout]
        remote = " ".join(shlex.quote(a) for a in argv)
        try:
            r = subprocess.run(prefix + [remote], input=stdin, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, timeout=timeout)
            return (r.returncode, r.stdout or "")
        except Exception as exc:
            return (1, str(exc))

    def _handle_translate_systems(self):
        """GET /translate/systems -> local console nodes that map to a source-roms
        folder on batocera. Resolution: a node's dir name or its NODE_NAME lowercased,
        matched against the live listing (no static config -- we check what's actually
        there). Proxied to the box translate API (/systems -> list-systems.sh), same as
        /games/sources/extract, so the roms-path policy lives in ONE place (the scripts)."""
        base = self._box_base()
        if not base:
            self._send(502, {"error": "translate node (batocera) not reachable"})
            return
        try:
            with urlopen(base + "/systems", timeout=30) as r:
                folders = set(json.loads(r.read().decode()).get("systems", []))
        except Exception as exc:
            self._send(502, {"error": "systems via box failed: %s" % exc})
            return
        systems = []
        for node_id, cfg in self.__class__.node_roster.items():
            if cfg.get("_kind") != "local" or node_id == "batocera":
                continue
            name = cfg.get("NODE_NAME", node_id)
            for cand in (node_id, name.lower()):
                if cand in folders:
                    # 'supported' = selectable in the picker. DC has the full
                    # extract->translate->build pipeline; Saturn is enabled for
                    # extraction/translation (its build pipeline is still landing).
                    systems.append({"node": node_id, "name": name, "system": cand,
                                    "supported": node_id in ("dc", "saturn")})
                    break
        self._send(200, {"systems": systems})

    def _handle_translate_games(self, system):
        """GET /translate/games?system=<x> -> translatable games on the box,
        proxied to the box translate API (which runs list-games.sh), same as
        /meta, /sources and /extract. No more SSH-a-script from Pluto."""
        system = (system or "").strip()
        if not system:
            self._send(400, {"error": "system required"})
            return
        base = self._box_base()
        if not base:
            self._send(502, {"error": "translate node (batocera) not reachable"})
            return
        try:
            with urlopen(base + "/games?system=" + urllib.parse.quote(system), timeout=30) as r:
                self._send(200, json.loads(r.read().decode()))
        except Exception as exc:
            self._send(502, {"error": "games via box failed: %s" % exc})

    def _handle_translate_projects(self):
        """GET /translate/projects -> saved translation projects. No DB: the dirs
        under the translations root that hold a state.json ARE the project list."""
        root = _translations_root()
        projects = []
        if os.path.isdir(root):
            for name in sorted(os.listdir(root)):
                sp = os.path.join(root, name, "state.json")
                if name == "uploads" or not os.path.isfile(sp):
                    continue
                try:
                    with open(sp, encoding="utf-8") as f:
                        st = json.load(f)
                except Exception:
                    st = {}
                # total: the persisted aggregate (persistTotal) wins; before it lands,
                # fall back to the sum of saved sources, then legacy blocks.
                if "total" in st:
                    total = st["total"]
                else:
                    total = sum(len(v) for v in (st.get("sources") or {}).values()) \
                        or len(st.get("blocks", []))
                # done: lines carrying a translation or marked done -- the same rule the
                # workbench's progress header uses -- so other tabs (Media) can show progress.
                done = 0
                for src in (st.get("sources") or {}).values():
                    for b in (src if isinstance(src, list) else (src or {}).get("blocks", [])):
                        if str(b.get("ca") or "").strip() or b.get("done"):
                            done += 1
                projects.append({
                    "ns":       name,
                    "gameName": st.get("gameName", name),
                    "lang":     st.get("lang", ""),
                    "system":   st.get("system", ""),
                    "path":     st.get("path", ""),
                    "meta":     st.get("meta"),
                    "total":    total,
                    "done":     done,
                })
        self._send(200, {"projects": projects})

    def _handle_translate_open(self):
        """POST /translate/open {ns} -> open the project's dist dir in the OS file
        manager (the classic open-dir icon)."""
        body = self._read_json_body()
        ns = ((body or {}).get("ns") or "").strip()
        d  = os.path.join(_translations_root(), ns)
        if not ns or not os.path.isdir(d):
            self._send(404, {"error": "no such project"})
            return
        try:
            if sys.platform == "darwin":   subprocess.Popen(["open", d])
            elif sys.platform.startswith("linux"): subprocess.Popen(["xdg-open", d])
            else:                          subprocess.Popen(["explorer", d])
            self._send(200, {"ok": True})
        except Exception as exc:
            self._send(500, {"error": str(exc)})

    def _handle_translate_delete(self):
        """POST /translate/delete {ns} -> remove a saved project (its dist dir).
        Path-guarded: ns must resolve to a direct child of dist/translations/."""
        body = self._read_json_body()
        ns   = ((body or {}).get("ns") or "").strip()
        base = os.path.realpath(_translations_root())
        real = os.path.realpath(os.path.join(base, ns))
        if not ns or os.path.dirname(real) != base or not os.path.isdir(real):
            self._send(404, {"error": "no such project"})
            return
        try:
            import shutil
            shutil.rmtree(real)
            self._send(200, {"ok": True})
        except Exception as exc:
            self._send(500, {"error": str(exc)})

    def _box_base(self, node_id="batocera", port=7711):
        """http://<node HOST_IP>:<port> for the translate box API, or None."""
        cfg = self.__class__.node_roster.get(node_id) or {}
        ip = (cfg.get("HOST_IP") or "").strip()
        return "http://%s:%d" % (ip, port) if ip else None

    def _handle_translate_extract(self, path, file=""):
        """GET /translate/extract?path=<gdi>[&file=<safe>] -> a source's table as
        JSON, via the translate box API. With `file` (a /sources `safe` name) it
        extracts THAT source -- the per-tab call for the multitab. Without it, it
        discovers and picks the meaning-first (view 0) source -- the single-table
        default. Blocks carry RAW Shift-JIS hex; the browser decodes."""
        path = (path or "").strip()
        if not path:
            self._send(400, {"error": "path required"})
            return
        base = self._box_base()
        if not base:
            self._send(502, {"error": "translate node (batocera) not reachable"})
            return
        try:
            q = urllib.parse.quote(path)
            safe = (file or "").strip()
            if not safe:
                # the first call on a game does a cold scan (~2 min) then caches
                with urlopen(base + "/sources?path=" + q, timeout=240) as r:
                    sources = json.loads(r.read().decode()).get("sources", [])
                if not sources:
                    self._send(200, {"blocks": [], "total": 0,
                                     "note": "no translatable text found in this disc"})
                    return
                safe = min(sources, key=lambda s: s.get("view", 99))["safe"]
            with urlopen("%s/extract?path=%s&file=%s" % (base, q, urllib.parse.quote(safe)),
                         timeout=60) as r:
                self._send(200, json.loads(r.read().decode()))
        except Exception as exc:
            self._send(502, {"error": "extract via box failed: %s" % exc})

    def _handle_translate_measure(self, path, file):
        """POST /translate/measure?path=<gdi>&file=<safe> with the translated blocks as the JSON body
        -> proxy to the box's packer-backed /measure, returning {"used": {scene: bytes}} (the real
        per-scene expansion for the box-budget meter)."""
        path = (path or "").strip()
        file = (file or "").strip()
        if not path or not file:
            self._send(400, {"error": "path and file required"})
            return
        base = self._box_base()
        if not base:
            self._send(502, {"error": "translate node (batocera) not reachable"})
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n > 0 else b"{}"
        try:
            req = Request("%s/measure?path=%s&file=%s" % (base, urllib.parse.quote(path),
                                                          urllib.parse.quote(file)),
                          data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            with urlopen(req, timeout=60) as r:
                self._send(200, json.loads(r.read().decode()))
        except Exception as exc:
            self._send(502, {"error": "measure via box failed: %s" % exc})

    def _handle_translate_meta(self, path):
        """GET /translate/meta?path=<gdi> -> the disc's IP.BIN metadata (title,
        region, product #, version, date). Instant -- a few-KB bootstrap read on
        the box, no extract. Proxied to the box API over HTTP."""
        path = (path or "").strip()
        if not path:
            self._send(400, {"error": "path required"})
            return
        base = self._box_base()
        if not base:
            self._send(502, {"error": "translate node (batocera) not reachable"})
            return
        try:
            with urlopen(base + "/meta?path=" + urllib.parse.quote(path), timeout=30) as r:
                self._send(200, json.loads(r.read().decode()))
        except Exception as exc:
            self._send(502, {"error": "meta via box failed: %s" % exc})

    def _handle_translate_sources(self, path):
        """GET /translate/sources?path=<gdi> -> the list of translatable text
        files on the disc (the workbench "tabs"), ranked by Shift-JIS density.
        Extracts + caches once on the box; later per-tab extracts read the cache.
        An empty list means no text was found (the only real failure)."""
        path = (path or "").strip()
        if not path:
            self._send(400, {"error": "path required"})
            return
        rc, out = self._node_ssh("batocera",
                                 ["sh", "/userdata/cpc-scripts/dc/sources.sh", path],
                                 timeout=180)
        line = next((l for l in reversed(out.splitlines()) if l.strip()), "")
        try:
            data = json.loads(line)
        except Exception:
            self._send(502 if rc != 0 else 500,
                       {"error": "sources scan failed", "detail": out.strip()[:500]})
            return
        if "error" in data:
            self._send(502, data)
            return
        self._send(200, {"sources": data.get("sources", [])})

    def _handle_translate_run(self):
        """POST /translate/run {path, lang} -> run translate.sh on batocera. Blocking
        (~11s); the UI shows a loading state. Returns the written-back folder
        path (the DONE: line) plus the full script log. `lang` is the target
        language code (Pluto's LANGUAGES list) -- the FE's language picker
        already knows it, so it's passed straight through rather than left for
        the script to guess/default."""
        body = self._read_json_body()
        path = ((body or {}).get("path") or "").strip()
        lang = ((body or {}).get("lang") or "").strip()
        # The release version. It names the GDI folder AND, through it, both patch files, so without
        # it a 1.1 build ships four artifacts called v1.0 and collides with the release before it.
        # Empty means "whatever translate.sh defaults to", which keeps old callers working.
        ver = ((body or {}).get("ver") or "").strip()
        if not path:
            self._send(400, {"error": "path required"})
            return
        if not lang:
            self._send(400, {"error": "lang required"})
            return
        if ver and not re.match(r"^v[0-9][0-9.]*$", ver):
            self._send(400, {"error": "ver must look like v1.1"})
            return
        # The build names its output like the catalogue does, author included: the credit
        # comes from catalogue/<system>/variants.json for "<game>/T-<Code>".
        game_dir = os.path.basename(os.path.dirname(path))
        system = os.path.basename(os.path.dirname(os.path.dirname(path)))
        code = lang[:1].upper() + lang[1:]
        credits = catalogue.store.load_credits(self._catalogue_root(), system) if re.match(r"^[A-Za-z0-9_.-]+$", system) else {}
        game_key = catalogue.names.key(catalogue.names.parse(game_dir + ".gdi")["title"])
        author = ((credits.get(catalogue.names.variant_key(game_key, {"kind": "translation", "name": code}))) or {}).get("author") or ""
        rc, out = self._node_ssh("batocera",
                                 ["env", "AUTHOR=" + author] + (["VER=" + ver] if ver else [])
                                 + ["sh", "/userdata/cpc-scripts/translate.sh", path, lang],
                                 timeout=600)
        dest = ""
        for line in out.splitlines():
            if line.startswith("DONE:"):
                dest = line[5:].strip()
        if rc != 0:
            self._send(500, {"ok": False, "error": "translate failed", "log": out})
            return
        dcp = self._make_release_patch(game_dir, system, lang, dest) if dest else {"skipped": "no DONE: line"}
        cdi = self._make_release_cdi(game_dir, system, lang, dest) if dest else {"skipped": "no DONE: line"}
        self._send(200, {"ok": True, "dest": dest, "log": out, "dcp": dcp, "cdi": cdi})

    def _make_release_patch(self, game_dir, system, lang, dest):
        """Write this build's Universal Dreamcast Patcher .dcp next to the game's releases:
        <RELEASES_DIR>/<system>/<game>/<lang>/dist/<build name>.dcp, named exactly like the Batocera
        image (the catalogue convention). Runs pluto-translate/dc/make_dcp.py here on the Lab, where
        xdelta3 is. Needs the disc's extracted originals in dist/translate-originals/<game>/ (ROM data:
        gitignored, never in a repo). Anything missing is reported, never fatal to the build itself."""
        releases = (self.__class__.config.get("RELEASES_DIR") or "").strip()
        if not releases:
            return {"skipped": "RELEASES_DIR is not set in pluto/.env"}
        script = os.path.join(os.path.dirname(self.__class__.base_dir), "pluto-translate", "dc", "make_dcp.py")
        if not os.path.isfile(script):
            return {"skipped": "make_dcp.py not on this host"}
        originals = os.path.join(_dist_dir(), "translate-originals", game_dir)
        if not os.path.isdir(originals):
            return {"skipped": "no extracted originals at %s" % originals}
        out_path = os.path.join(releases, system, game_dir, lang, "dist", os.path.basename(dest) + ".dcp")
        textures = os.path.join(_translations_root(), "%s [%s]" % (game_dir, lang), "textures")
        try:
            r = subprocess.run([sys.executable, script, "%s [%s]" % (game_dir, lang), originals, textures,
                                out_path, "http://localhost:%d" % PORT],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
        except subprocess.TimeoutExpired:
            return {"error": "make_dcp.py timed out"}
        log = r.stdout.decode(errors="replace")
        if r.returncode != 0:
            return {"error": (log.strip().splitlines() or ["make_dcp.py failed"])[-1], "log": log}
        return {"path": out_path, "log": log}

    def _make_release_cdi(self, game_dir, system, lang, dest):
        """Build the translated CDI and write its patch beside the .dcp, so one Build ROM produces
        both formats. Needs a base CDI at dist/translate-cdi/<game>.cdi (ROM data: gitignored, never
        in a repo); without one this is simply skipped, like the .dcp is without originals.

        The patch is a whole-image xdelta, not a .dcp: Universal Dreamcast Patcher takes .gdi/.cue/.chd
        and will not open a CDI, so a per-file patch would have nothing to apply it. An xdelta only
        fits the exact dump it was made from, which is why the source hash is reported here and
        belongs in the release notes. Anything missing is reported, never fatal to the build."""
        import shutil, hashlib

        def md5(path):
            h = hashlib.md5()
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            return h.hexdigest()

        releases = (self.__class__.config.get("RELEASES_DIR") or "").strip()
        if not releases:
            return {"skipped": "RELEASES_DIR is not set in pluto/.env"}
        base = os.path.join(_dist_dir(), "translate-cdi", game_dir + ".cdi")
        if not os.path.isfile(base):
            return {"skipped": "no base CDI at %s" % base}
        script = os.path.join(os.path.dirname(self.__class__.base_dir), "pluto-translate", "dc", "build_cdi.py")
        if not os.path.isfile(script):
            return {"skipped": "build_cdi.py not on this host"}
        xdelta = shutil.which("xdelta3")
        if not xdelta:
            return {"skipped": "xdelta3 not found (brew install xdelta)"}
        originals = os.path.join(_dist_dir(), "translate-originals", game_dir)
        if not os.path.isdir(originals):
            return {"skipped": "no extracted originals at %s" % originals}
        textures = os.path.join(_translations_root(), "%s [%s]" % (game_dir, lang), "textures")
        name = os.path.basename(dest)                       # same build name the GDI folder carries
        out_cdi = os.path.join(_dist_dir(), "translate-cdi", name + ".cdi")
        try:
            r = subprocess.run([sys.executable, script, "%s [%s]" % (game_dir, lang), base, originals,
                                textures, out_cdi, "http://localhost:%d" % PORT],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
        except subprocess.TimeoutExpired:
            return {"error": "build_cdi.py timed out"}
        log = r.stdout.decode(errors="replace")
        if r.returncode != 0:
            return {"error": (log.strip().splitlines() or ["build_cdi.py failed"])[-1], "log": log}
        patch_path = os.path.join(releases, system, game_dir, lang, "dist", name + ".cdi.xdelta")
        os.makedirs(os.path.dirname(patch_path), exist_ok=True)
        try:
            # -B must cover the whole source or xdelta windows it and the patch balloons.
            d = subprocess.run([xdelta, "-e", "-9", "-f", "-B", str(os.path.getsize(base) + (1 << 20)),
                                "-s", base, out_cdi, patch_path],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1800)
        except subprocess.TimeoutExpired:
            return {"error": "xdelta3 timed out", "image": out_cdi}
        if d.returncode != 0:
            return {"error": d.stdout.decode(errors="replace").strip()[-300:], "image": out_cdi}
        return {"image": out_cdi, "patch": patch_path,
                "source_md5": md5(base), "built_md5": md5(out_cdi), "log": log}

    # ── Node / connection builders ────────────────────────────────────────────

    def _build_nodes(self):
        cfg      = self.__class__.config
        base_dir = self.__class__.base_dir
        nodes    = {}

        # Firmware tree (the deploy engine's checkout) -- present on the dev/Lab host,
        # absent on a deployed box. Used to DERIVE each Pico's pluto-vs-local deploy
        # ownership from whether its role has firmware. None => we can't tell.
        fw_root = os.path.join(os.path.dirname(base_dir), "pluto-pico-hub", "firmware")
        if not os.path.isdir(fw_root):
            fw_root = None

        # DEPLOY is only possible where the deploy ENGINE lives: the repo checkout
        # with deploy.sh at its root (the dev workstation). The deployed box ships
        # only /opt/cpc (api + dist + config -- no deploy.sh, no node .envs), so a
        # deploy there can't run. Gate every node's deploy flag on this one host-level
        # check -- deterministic, no build flag, same spirit as `code`/has_code.
        deploy_engine = os.path.isfile(os.path.join(os.path.dirname(base_dir), "deploy.sh"))

        # Nodes flashed over USB (the 'pico' payload -- mpremote, no SSH) deploy WITHOUT
        # ip/creds: the flash is local to the deploy host. So their DEPLOY button gates on
        # the engine alone. Read the payload map once to know which nodes those are.
        pico_flash_nodes = set()
        try:
            with open(os.path.join(base_dir, "config", "payloads.json")) as _pf:
                _pmap = json.load(_pf)
            pico_flash_nodes = {n for n, pl in _pmap.items() if "pico" in (pl or [])}
        except Exception:
            pass

        # The roster was discovered once at startup (nodes/*/ + pluto the host); we
        # never rescan. Per request we only re-ping: collect every IP and probe them
        # in parallel, so down hosts time out once concurrently, not once per node.
        roster     = self.__class__.node_roster
        gateway_ip = cfg.get("GATEWAY_IP", "").strip()
        # LAB_IP (optional, pluto/.env): the workspace instance's address. When set,
        # the C2 can see + ping the Lab node (and offer a "Lab" jump). On the Lab
        # itself we don't ping it -- it's localhost, always up.
        lab_ip     = cfg.get("LAB_IP", "").strip()
        ips = [gateway_ip, lab_ip] + [c.get("HOST_IP", "").strip() for c in roster.values()]
        pinged = probe_many(ips)

        if gateway_ip:
            gw_up, _ = pinged.get(gateway_ip, (False, None))
            nodes["gateway"] = {
                "id":     "gateway",
                "name":   "Gateway",
                "ip":     gateway_ip,
                "color":  None,
                "status": "up" if gw_up else "down",
                "parent": "gateway",
                "smb":    None,
                "deploy": False,
                "folder": False,
                "os":     None,   # network gear — no OS badge
            }

        for node_id, console_cfg in roster.items():
            # Cloud connectors (nodes/cloud/*): off-network service buddies drawn as
            # the diagram's 'solar system'. Never pinged, and ALWAYS shown -- the dir
            # IS the declaration (CLAUDE.md). Identity (name/colour) comes from the
            # dir's .env or its .env.sample placeholder. `configured` (a real .env, vs
            # a bare .env.sample) is exposed as a sub-state for the UI, but never hides
            # the node -- prod ships .env.sample only (no secrets) yet must still draw
            # the whole cloud cluster.
            if console_cfg.get("_kind") == "cloud":
                nodes[node_id] = {
                    "id":         node_id,
                    "name":       console_cfg.get("NODE_NAME", node_id),
                    "ip":         "",
                    "color":      console_cfg.get("UI_PRIMARY_COLOR") or None,
                    "status":     "cloud",
                    "cloud":      True,
                    "configured": bool(console_cfg.get("_has_env")),
                    "smb":        None,
                    "deploy":     False,
                    "folder":     False,
                    # A cloud connector lives on the web, so "go look at it" is a URL
                    # rather than a share or an SSH target. Optional: blank -> no button.
                    "web":        (console_cfg.get("WEB_URL") or "").strip() or None,
                    "os":         None,
                }
                continue
            # 'configured' means a real .env exists (not just a .env.sample
            # placeholder) AND it names a HOST_IP. _has_env is the authoritative
            # signal from discovery -- keying off HOST_IP alone would let a sample
            # that happens to carry an example IP masquerade as a real (down) node.
            has_env = bool(console_cfg.get("_has_env"))
            ip    = console_cfg.get("HOST_IP", "").strip()
            # The host node is the live command/comms instance -- label it "Pluto C2"
            # everywhere (bubble, drawer, deploy) so it reads apart from the Lab.
            name  = "Pluto C2" if node_id == "pluto" else console_cfg.get("NODE_NAME", node_id)
            color = console_cfg.get("UI_PRIMARY_COLOR") or None
            # The FILES button opens whatever folder URL a node exposes -- SMB for the
            # Linux/Windows nodes, FTP for a jailbroken console (a PS3's webMAN FTPd
            # speaks ftp://, not SMB). One field carries either scheme; the frontend
            # just hands the URL to the OS. SMB wins if a node somehow declares both.
            smb   = (console_cfg.get("SMB_PATH", "").strip()
                     or console_cfg.get("FTP_PATH", "").strip() or None)
            alias    = console_cfg.get("CUSTOM_SSH_ALIAS", "").strip()
            ssh_user = console_cfg.get("SSH_USER", "").strip()
            ssh_key  = console_cfg.get("SSH_KEY_PATH", "").strip()
            # USB-flashed pico nodes deploy with just the engine (local mpremote flash),
            # but still need their real .env (the flash injects SSID/port from it); SSH
            # nodes need ip + creds.
            deployable = deploy_engine and (
                (node_id in pico_flash_nodes and has_env)
                or bool(ip and (alias or (ssh_user and ssh_key))))
            # CODE opens the source in the IDE on THIS host, so only surface it
            # where the checkout actually exists — true on the dev workstation,
            # false on the deployed headless box. Deterministic (no build flag).
            ws         = os.path.expanduser(console_cfg.get("WORKSPACE_PATH", "").strip())
            has_code   = bool(ws) and os.path.isdir(ws)
            configured = (has_env and bool(ip)) or name == "Pluto C2"
            up, det_os = pinged.get(ip, (False, None)) if configured else (False, None)
            status = ("up" if up else "down") if configured else "unconfigured"
            nodes[node_id] = {
                "id":     node_id,
                "name":   name,
                "ip":     ip,
                "color":  color,
                "status": status,
                "smb":    smb,
                "deploy": deployable,
                "folder": bool(smb),
                # Set = this console's saves live on a card read via the Pi hub.
                "sd":     (console_cfg.get("SD_LABEL") or "").strip() or None,
                # Set = this console's drive (the PS2 HDD) is plugged into the Pi hub.
                "hdd":    bool((console_cfg.get("PS2_HDD_HOST") or "").strip() and (console_cfg.get("PS2_HDD_BYTES") or "").strip()),
                # Set = the Media tab can send games to this node (catalogue send strategy:
                # PS2 drive, or an SD card with SD_ROMS_DIR). sendSystems narrows which of
                # the node's systems (SD_SEND_SYSTEMS), None = all it hosts.
                "send":   bool(catalogue_send.strategy_for(console_cfg, node_id)),
                "sendSystems": [x.strip() for x in (console_cfg.get("SD_SEND_SYSTEMS") or "").split(",") if x.strip()] or None,
                "code":   has_code,
                # Precedence: .env OS= override > known-by-definition > probe TTL.
                # (e.g. OS=native on a Wii homebrew build to drop the Tux.)
                "os":     _detect_os(console_cfg, KNOWN_OS.get(node_id) or det_os),
                # Declared Pico fleet (PICO_<chipid>=... lines); [] for nodes without.
                # deploy ownership is derived against the firmware tree (fw_root).
                "picos":  picos_from_env(console_cfg, fw_root),
                # Control-rail grouping: nodes sharing a CONTROL_TARGET become the
                # subtargets of that target (e.g. 'roomba' -> Roomba Rally + Crazy
                # Roomba). None for nodes that aren't a control subtarget.
                "controlTarget": console_cfg.get("CONTROL_TARGET", "").strip() or None,
            }

        # The Lab node -- Pluto's workspace instance (this repo checkout: the bench
        # that builds, deploys and opens code). Config-gated like every other node:
        # the Lab always sees itself (deploy_engine present -> 'up', it's localhost);
        # the C2 sees it only when pluto/.env declares LAB_IP, then pings it like a
        # LAN host (offline workstation -> 'down'). No LAB_IP on the C2 -> no Lab.
        if deploy_engine or lab_ip:
            if deploy_engine:
                # The Lab IS this machine -- read its real OS for the bubble badge.
                lab_status = "up"
                lab_os = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}.get(platform.system())
            else:
                lab_up, lab_det = pinged.get(lab_ip, (False, None))
                lab_status = "up" if lab_up else "down"
                lab_os = lab_det   # best-effort guess from the ping TTL
            nodes["lab"] = {
                "id":     "lab",
                "name":   "Pluto Lab",
                # '' on the Lab itself (it's localhost -- the frontend falls back to
                # the current host); the real LAB_IP when the C2 is looking at it.
                "ip":     "" if deploy_engine else lab_ip,
                "color":  cfg.get("UI_PRIMARY_COLOR") or None,
                "status": lab_status,
                "smb":    None,
                "deploy": False,
                "folder": False,
                "code":   False,
                "os":     lab_os,
                "lab":    True,
                # the Lab takes games into its own library (send strategy "local")
                "send":   bool(deploy_engine and (cfg.get("ROMS_PATH") or "").strip()),
            }

        # The 'cloud' hub is virtual -- like 'gateway' it has no config dir. Cloud
        # connectors are always shown, so draw the hub whenever >=1 of them exists.
        if any(n.get("cloud") for n in nodes.values()):
            nodes["cloud"] = {
                "id": "cloud", "name": "Cloud", "ip": "", "color": None,
                "status": "cloud",
                "cloud": True, "smb": None, "deploy": False, "folder": False, "os": None,
            }

        return nodes

    def _build_connections(self):
        base_dir = self.__class__.base_dir
        connections_path = os.path.join(base_dir, "config", "connections.json")
        if not os.path.exists(connections_path):
            return []
        with open(connections_path) as f:
            return json.load(f)

    def _build_control_config(self):
        # Control hosts (Pluto Lab / Raspberry Pi) + the sources/targets scoped to
        # each -- config/control.json. Show-everything: the UI lists all of them and
        # the drive API fails loudly if a picked one is missing/misconfigured.
        base_dir = self.__class__.base_dir
        path = os.path.join(base_dir, "config", "control.json")
        if not os.path.exists(path):
            return {"hosts": []}
        with open(path) as f:
            return json.load(f)


# ── Startup ──────────────────────────────────────────────────────────────────

def run():
    global _log_path

    script_dir = os.path.dirname(os.path.abspath(__file__))
    parent_dir = os.path.dirname(script_dir)
    env_path   = os.path.join(parent_dir, ".env")

    if not os.path.exists(env_path):
        print("\n  ERROR: .env not found at: %s" % env_path)
        print("  Copy .env.sample to .env and fill in the values.\n")
        sys.exit(1)

    config = load_env(env_path)

    missing_keys = [v for v in REQUIRED_VARS if not config.get(v, "").strip()]
    if missing_keys:
        print("\n  ERROR: missing required config values in %s:" % env_path)
        for k in missing_keys:
            print("    %s=" % k)
        print()
        sys.exit(1)

    # Optional log file — stored alongside the env
    _log_path = os.path.join(parent_dir, "messages.log")
    # Rehydrate the recent feed from the log so a restart/deploy doesn't wipe chat.
    _load_recent_messages()
    if _messages:
        print("  chat: restored %d recent message(s) from the log" % len(_messages))

    # Shared client-side chat config (commands, mention tokens) — one source of
    # truth in config/, also imported by the Vue app; inlined into the /retro page.
    # Lives at config/chat.json in both the repo and the deploy (deploy ships config/).
    chat_path = os.path.join(parent_dir, "config", "chat.json")
    try:
        with open(chat_path) as f:
            Handler.chat_config = json.load(f)
        print("  chat.json: %d nodes with actions" % len(Handler.chat_config.get("nodeActions", {})))
    except Exception as exc:
        print("  chat.json: not loaded (%s)" % exc)

    # Canonical save namespace: real console folder names + node->console map. Pluto
    # owns this list (the @dropbox dropup shows it); also imported by the Vue app.
    consoles_path = os.path.join(parent_dir, "config", "consoles.json")
    try:
        with open(consoles_path) as f:
            Handler.consoles_config = json.load(f)
        _load_save_formats(Handler.consoles_config)
        print("  consoles.json: %d systems" % len(Handler.consoles_config.get("systems", {})))
    except Exception as exc:
        print("  consoles.json: not loaded (%s)" % exc)

    global _bot_key, _bot_model, _bot_broke
    _bot_key = config.get("ANTHROPIC_API_KEY", "").strip() or None
    _bot_model = config.get("ANTHROPIC_MODEL", "").strip() or _bot_model
    _bot_broke = (not _bot_key) and \
        config.get("CLAUDE_BROKE_MODE", "").strip().lower() in ("1", "true", "yes", "on")
    if _bot_key:
        print("  @claude bot: enabled (%s)" % _bot_model)
    elif _bot_broke:
        print("  @claude bot: BROKE MODE (no key, no cost -- always broke, for laughs)")
    else:
        print("  @claude bot: disabled (set ANTHROPIC_API_KEY, or CLAUDE_BROKE_MODE=1 for the gag)")

    Handler.config   = config
    Handler.base_dir = parent_dir
    # Instance identity (deterministic, no build flag): the Lab is the host that holds
    # the deploy engine (deploy.sh at the repo root); the C2 is the deployed box.
    Handler.is_lab = os.path.isfile(os.path.join(os.path.dirname(parent_dir), "deploy.sh"))
    Handler.lab_ip = config.get("LAB_IP", "").strip()
    print("  instance: %s%s" % ("Lab" if Handler.is_lab else "C2",
                                 ("  (lab @ %s)" % Handler.lab_ip) if Handler.lab_ip else ""))

    # Discover the node roster ONCE: nodes/local + nodes/cloud dirs + pluto (the host).
    roster = discover_nodes(parent_dir)
    roster["pluto"] = config
    Handler.node_roster = roster
    n_cloud = sum(1 for c in roster.values() if c.get("_kind") == "cloud")
    print("  nodes: %d discovered (%d local + %d cloud): %s" % (
        len(roster), len(roster) - n_cloud, n_cloud, ", ".join(sorted(roster))))

    # Drive mappings live in config/mappings (shipped as part of config/). Point the
    # controller there unless the env already set CPC_MAPPINGS.
    os.environ.setdefault("CPC_MAPPINGS", os.path.join(parent_dir, "config", "mappings"))

    # The drive engine is a SEPARATE local service now (pluto-drive), not handled in
    # this API -- the frontend posts /control/drive straight to it. Launch it as a
    # child so it comes up with the backend (dev + deployed). It releases its held keys
    # on SIGTERM, so terminating it on our shutdown fails safe.
    repo_root = os.path.dirname(parent_dir)
    # pluto-drive sits beside the pluto contents: repo/pluto-drive on the Lab, or
    # <root>/pluto-drive on a deployed box (where pluto/ is flattened into the root).
    drive_run = ""
    for cand in (os.path.join(repo_root, "pluto-drive", "run.sh"),
                 os.path.join(parent_dir, "pluto-drive", "run.sh")):
        if os.path.isfile(cand):
            drive_run = cand
            break
    drive_proc = None
    if drive_run:
        try:
            drive_proc = subprocess.Popen(
                ["bash", drive_run],
                env=dict(os.environ, CPC_MAPPINGS=os.environ["CPC_MAPPINGS"],
                         CPC_NODES_DIR=os.path.join(repo_root, "nodes")))
            print("  drive service: launched (pluto-drive)")
        except Exception as exc:
            print("  drive service: failed to launch (%s)" % exc)
    else:
        print("  drive service: pluto-drive/run.sh not found -- /control/drive unavailable")

    def _stop_drive():
        if drive_proc and drive_proc.poll() is None:
            drive_proc.terminate()
            try:
                drive_proc.wait(2)
            except Exception:
                try:
                    drive_proc.kill()
                except Exception:
                    pass

    host_ip = config.get("HOST_IP", "").strip()

    class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        allow_reuse_address = True
        daemon_threads      = True

    server = _Server(("0.0.0.0", PORT), Handler)

    # Stop the drive service on our shutdown so it releases held keys and frees its
    # port. atexit covers normal exit + Ctrl-C; the SIGTERM handler covers `kill`.
    atexit.register(_stop_drive)

    def _on_term(_sig, _frame):
        _stop_drive()
        os._exit(0)

    signal.signal(signal.SIGTERM, _on_term)

    # Pillow is optional for MOST of Pluto (nodes, chat, deploys need none of it), so
    # this doesn't exit -- but it must never degrade QUIETLY again. Without it every
    # capture render falls back to the raw 1280x720 frame, so the Kindle silently gets
    # an unrotated, full-size, full-colour picture and the code looks blameless. That
    # cost a whole debugging session. Say so, loudly, and name the interpreter, because
    # the usual cause is `python3` resolving to a build that lacks it.
    if not _PIL_OK:
        print("")
        print("  " + "!" * 66)
        print("  !! PILLOW MISSING -- capture renders are DEGRADED")
        print("  !!")
        print("  !! interpreter: %s" % sys.executable)
        print("  !! effect:      /control/frame/kindle[/stream] and latest-processed.jpg")
        print("  !!              fall back to the RAW frame: no rotation, no downscale,")
        print("  !!              no greyscale. The Kindle view will look wrong.")
        print("  !! fix:         run under a python that has Pillow, e.g. python3.11,")
        print("  !!              or set PLUTO_PYTHON to one in serve.sh")
        print("  " + "!" * 66)
        print("")

    print("  api listening on 0.0.0.0:%d" % PORT)
    if host_ip:
        print("  LAN: http://%s:%d" % (host_ip, PORT))
    print("  pillow: %s" % ("yes" if _PIL_OK else "NO -- renders degraded"))
    print("  logs: %s" % _log_path)
    print("  ctrl-c to stop")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopping...")
        _stop_drive()
        server.server_close()


if __name__ == "__main__":
    run()
