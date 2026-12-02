#!/usr/bin/env python3
"""Unit tests for the catalogue matcher: names, headers, merge.

The risk worth testing is silent mis-grouping: a mod filed as its own game, two
regions split apart, or a failed read wiping a node's list. Headers are synthesised
here rather than committed as ROM fixtures.

    python3 test_catalogue.py     # plain asserts, no pytest
"""
import json
import os
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gamelist
import covers
import headers
import metadata
import names
import scan
import send
import service
import sfo
import shutil
import store
import subprocess

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

NOW, LATER = "2026-09-14T10:00:00", "2026-09-15T10:00:00"


# -- names -------------------------------------------------------------------

def test_plain_no_intro_name():
    p = names.parse("roms/megadrive/Sonic the Hedgehog (USA, Europe).md")
    assert p == {"title": "Sonic the Hedgehog", "version": None, "tags": ["USA, Europe"], "variants": []}
    assert names.variant_label(p["variants"]) == "original"


def test_translation_and_versioned_mod():
    p = names.parse("Sonic the Hedgehog (Europe) [T-Cat v0.6-Beta][Boss Versus v0.3].md")
    assert p["variants"] == [{"kind": "translation", "name": "Ca", "version": "0.6-Beta", "lang": "ca"},
                             {"kind": "mod", "name": "Boss Versus", "version": "0.3"}]
    assert names.variant_label(p["variants"]) == "T-Ca + Boss Versus"
    assert names.variant_key("sonic-the-hedgehog", p["variants"][1]) == "sonic-the-hedgehog/Boss Versus"


def test_translation_by_author_is_credited():
    p = names.parse("Mother 3 (Japan) [T-En by Chewy & Jeffman & Tomato v1.3].zip")
    assert p["variants"] == [{"kind": "translation", "name": "En", "version": "1.3", "author": "Chewy & Jeffman & Tomato", "lang": "en"}]


def test_language_synonyms_and_stray_language_words():
    ca = names.parse("Boku Doraemon (Japan) Català [T-Cat] (v1.0)/Boku Doraemon (Japan) Català [T-Cat] (v1.0).gdi")
    en = names.parse("Boku Doraemon (Japan) English [T-Eng] (v1.0).gdi")
    assert ca["title"] == en["title"] == "Boku Doraemon"
    assert ca["variants"] == [{"kind": "translation", "name": "Ca", "version": "1.0", "lang": "ca"}] and ca["version"] is None
    assert names.variant_label(en["variants"]) == names.variant_label(names.parse("Boku Doraemon (Japan) [T-En].gdi")["variants"]) == "T-En"
    assert names.key("Pokémon") == "pokemon"
    assert names.parse("Street Fighter (Japan) [T-Klingon v1].zip")["variants"][0]["name"] == "Klingon"   # unknown: kept


def test_every_other_bracket_is_a_mod():
    # [!] is the one exception (a verified-dump flag, see test_a_verified_dump_flag_is_not_a_mod)
    p = names.parse("Phantasy Star II (J) [!] [T+Eng] [b1] [h].bin")
    assert [v["name"] for v in p["variants"]] == ["T+Eng", "b1", "h"]
    assert all(v["kind"] == "mod" for v in p["variants"])


def test_release_version_is_split_off_the_title():
    tosec = names.parse("Cannon Spike v1.001 (2000)(Capcom)(US)[!].zip")
    assert tosec["title"] == "Cannon Spike" and tosec["version"] == "1.001"
    assert names.parse("Dreamkey 3.1 v1.000 (2002)(Sega)(PAL)(ES)[!].zip")["title"] == "Dreamkey 3.1"
    rev = names.parse("Grand Theft Auto 2 (Europe) (EnFrDeEsIt) (Rev 1).cue")
    assert rev["title"] == "Grand Theft Auto 2" and rev["version"] == "1" and "Rev 1" in rev["tags"]
    assert names.parse("Game (USA) (v1.1).gba")["version"] == "1.1"
    assert names.parse("Street Fighter III 3rd Strike (Japan).cdi")["version"] is None


def test_generic_file_name_uses_the_folder():
    p = names.parse("SGGG - Segagaga v1.022 (JP) [ENG]/disc.gdi")
    assert p["title"] == "SGGG - Segagaga" and p["version"] == "1.022"


def test_wbfs_file_named_by_its_game_id_uses_the_folder_title():
    p = names.parse("wbfs/Super Mario Galaxy [RMGP01]/RMGP01.wbfs")
    assert p["title"] == "Super Mario Galaxy" and p["variants"] == []


def test_scan_skip_names_leave_a_loaders_config_out():
    skip = scan.skip_rules({"scanSkipNames": ["nincfg.bin"]})
    assert scan._skipped("nincfg.bin", skip) and not scan._skipped("game.iso", skip)


def test_nkit_double_extension():
    assert names.parse("Super Mario Sunshine (USA).nkit.iso")["title"] == "Super Mario Sunshine"


def test_key_matches_the_frontend_mirror():
    """Same cases as src/lib/catalogueNames.test.ts: change one side, change both."""
    assert names.key("Legend of Zelda, The - A Link to the Past") == "the-legend-of-zelda-a-link-to-the-past"
    assert names.key("L.O.L. - Lack of Love") == "l-o-l-lack-of-love"
    assert names.key("Pokémon Català") == "pokemon-catala"


def test_key_folds_trailing_article():
    assert names.key("Legend of Zelda, The - A Link to the Past") == \
        names.key("The Legend of Zelda: A Link to the Past")


def test_canonical_name_round_trips_through_parse():
    for path in ("Sonic the Hedgehog (Europe) [T-Cat v0.6-Beta][Boss Versus v0.3].md",
                 "Mother 3 (Japan) [T-En by Chewy & Jeffman & Tomato v1.3].zip",
                 "Game (USA) (v1.1).gba", "Kunoichi (Japan).7z"):
        p = names.parse(path)
        f = {"regions": [], "tags": p["tags"], "version": p["version"], "variants": p["variants"]}
        back = names.parse(names.canonical_name(p["title"], f) + ".iso")
        assert (back["title"], back["variants"]) == (p["title"], p["variants"]), (path, back)
    assert names.canonical_name("Game", {"tags": ["USA", "v1.1"], "variants": []}) == "Game (USA) (v1.1)"
    assert names.canonical_name("Game", {"tags": ["Rev 1"], "variants": [{"kind": "mod", "name": "Hack", "version": "2"}]}) == "Game (Rev 1) [Hack v2]"
    p = names.parse("Front Mission 5 - Scars of the War (Patch 4 Complete)(Translated OP addendum).7z")
    f = {"regions": ["Japan"], "tags": p["tags"], "version": None, "variants": []}
    assert names.canonical_name("Front Mission 5 - Scars of the War", f) == "Front Mission 5 - Scars of the War (Japan)"


# -- headers -----------------------------------------------------------------

def md_rom(serial, title, region=b"JUE"):
    h = bytearray(0x200)
    h[0x100:0x110] = b"SEGA MEGA DRIVE "
    h[0x150:0x150 + len(title)] = title
    h[0x180:0x18E] = serial
    h[0x1F0:0x1F0 + len(region)] = region
    return bytes(h)


def test_megadrive_header():
    got = headers.read("megadrive", md_rom(b"GM 00001009-00", b"SONIC THE HEDGEHOG"))
    assert got == {"id": "GM 00001009-00", "title": "SONIC THE HEDGEHOG", "regions": ["Japan", "USA", "Europe"]}


def test_megadrive_hex_region_and_letter_e():
    assert headers.read("megadrive", md_rom(b"GM T-00000-00", b"X", b"8"))["regions"] == ["Europe"]
    assert headers.read("megadrive", md_rom(b"GM T-00000-00", b"X", b"E"))["regions"] == ["Europe"]
    assert headers.read("megadrive", md_rom(b"GM T-00000-00", b"X", b"5"))["regions"] == ["Japan", "USA"]


def test_gba_header():
    h = bytearray(0xC0)
    h[0xA0:0xAC] = b"POKEMON EMER"
    h[0xAC:0xB0] = b"BPEE"
    assert headers.read("gba", h) == {"id": "BPEE", "title": "POKEMON EMER", "regions": ["USA"]}


def test_sms_product_code_bcd():
    h = bytearray(0x8000)
    h[0x7FF0:0x7FF8] = b"TMR SEGA"
    h[0x7FFC], h[0x7FFD], h[0x7FFE], h[0x7FFF] = 0x05, 0x70, 0x40, 0x4C   # 47005, export
    assert headers.read("sms", h) == {"id": "47005", "title": "", "regions": ["Export"]}


def ipbin(magic, id_off, pid, title_off, title, raw, area_off, area):
    s = bytearray(0x200)
    s[0:16] = magic
    s[area_off:area_off + len(area)] = area
    s[id_off:id_off + 10] = pid.ljust(10)
    s[title_off:title_off + len(title)] = title
    return bytes(bytearray(0x10) + s) if raw else bytes(s)


def test_disc_ipbin_cooked_and_raw():
    for raw in (False, True):
        sat = ipbin(b"SEGA SEGASATURN ", 0x20, b"GS-9170", 0x60, b"NIGHTS", raw, 0x40, b"JTUE")
        assert headers.read("saturn", sat) == {"id": "GS-9170", "title": "NIGHTS",
                                               "regions": ["Japan", "Asia", "USA", "Europe"]}
        dc = ipbin(b"SEGA SEGAKATANA ", 0x40, b"HDR-0073", 0x80, b"SHENMUE", raw, 0x30, b"J  ")
        assert headers.read("dreamcast", dc) == {"id": "HDR-0073", "title": "SHENMUE", "regions": ["Japan"]}


def test_real_config_formats_are_all_known():
    with open(os.path.join(FIXTURES, "..", "..", "..", "..", "config", "consoles.json")) as f:
        cfg = json.load(f)
    fmts = service.header_formats(cfg)
    assert fmts["mastersystem"] == fmts["gamegear"] == "sms"
    assert all(headers.read(fmt, b"") is None and fmt in headers._READERS for fmt in fmts.values())


def test_no_header_means_name_match():
    assert headers.read("megadrive", b"\x00" * 0x200) is None
    assert headers.read(None, b"\x00" * 0x200) is None


# -- merge -------------------------------------------------------------------

SONIC_H = {"id": "GM 00001009-00", "title": "SONIC THE HEDGEHOG", "regions": ["Japan", "USA", "Europe"]}


def test_mod_with_base_header_joins_base_game():
    doc = store.empty("megadrive")
    _, warn, _ = store.merge(doc, "batocera", [
        {"path": "Sonic the Hedgehog (USA, Europe).md", "header": SONIC_H},
        {"path": "Sonic 1 Boss Mod [Boss Versus].md",   "header": SONIC_H},
    ], NOW)
    assert list(doc["games"]) == ["sonic-the-hedgehog"]
    assert [w["code"] for w in warn] == ["id-name-mismatch"]
    assert sorted(store.variants(doc["games"]["sonic-the-hedgehog"])) == ["Boss Versus", "original"]


def test_placeholder_header_id_shared_by_two_dumps_is_ignored():
    """A pre-loaded card's junk ID (00000 on 16 Master System games) must not group them."""
    doc = store.empty("mastersystem")
    counts, _, _ = store.merge(doc, "sms", [
        {"path": "Altered Beast (USA, Europe).sms", "header": {"id": "00000", "title": "", "regions": []}},
        {"path": "Bomber Raid (World).sms", "header": {"id": "00000", "title": "", "regions": []}},
        {"path": "Micro Machines (Europe).sms", "header": {"id": "00000", "title": "", "regions": []}},
    ], NOW)
    assert counts["added"] == 3
    assert sorted(doc["games"]) == ["altered-beast", "bomber-raid", "micro-machines"]
    assert all(not g["ids"] for g in doc["games"].values())


def test_one_id_two_region_dumps_of_the_same_game_still_groups():
    doc = store.empty("mastersystem")
    store.merge(doc, "sms", [
        {"path": "Fantasy Zone (World) (v1.2).sms", "header": {"id": "05110", "title": "", "regions": []}},
        {"path": "Fantasy Zone (Japan).sms", "header": {"id": "05110", "title": "", "regions": []}},
    ], NOW)
    assert list(doc["games"]) == ["fantasy-zone"]
    assert doc["games"]["fantasy-zone"]["ids"] == ["05110"]


def test_strip_cuts_a_cards_number_prefix_off_the_title_only():
    """The EverDrive card numbers its games: the path stays, the title loses the number."""
    doc = store.empty("mastersystem")
    store.merge(doc, "sms", [
        {"path": "ROM A-Z/157 Golden Axe Warrior (USA, Europe).sms", "header": None},
        {"path": "ROM- SG1000 SC3000/007 James Bond (Japan).sg", "header": None},
    ], NOW, strip=r"(?<=ROM A-Z/)[0-9]{3}\s")
    # folder-scoped: the numbered card folder loses its number, a game that really starts
    # with digits, in another folder, keeps them
    assert sorted(doc["games"]) == ["007-james-bond", "golden-axe-warrior"]
    f = doc["games"]["golden-axe-warrior"]["files"][0]
    assert f["path"] == "ROM A-Z/157 Golden Axe Warrior (USA, Europe).sms"
    assert f["tags"] == ["USA, Europe"]


def test_unbracketed_hack_is_a_mod_and_does_not_name_the_game():
    doc = store.empty("megadrive")
    _, warn, _ = store.merge(doc, "batocera", [
        {"path": "Crazy Sonic.zip", "header": SONIC_H},
        {"path": "Shadow The Hedgehog (S1 Hack).bin", "header": SONIC_H},
        {"path": "Sonic The Hedgehog (USA, Europe).zip", "header": SONIC_H},
        {"path": "Sonic The Hedgehog (Japan, Korea).zip", "header": SONIC_H},
        {"path": "Sonic the Hedgehog.bin", "header": SONIC_H},
    ], NOW)
    assert list(doc["games"]) == ["sonic-the-hedgehog"]
    by = {f["path"]: names.variant_label(f["variants"]) for f in doc["games"]["sonic-the-hedgehog"]["files"]}
    assert by["Crazy Sonic.zip"] == "Crazy Sonic" and by["Sonic The Hedgehog (Japan, Korea).zip"] == "original"
    assert by["Sonic the Hedgehog.bin"] == "original" and by["Shadow The Hedgehog (S1 Hack).bin"] == "Shadow The Hedgehog"
    assert sorted(w["code"] for w in warn) == ["unbracketed-mod", "unbracketed-mod"]


def test_region_named_dump_from_a_later_scan_takes_the_game_over():
    doc = store.empty("saturn")
    h = {"id": "T-1805G", "title": "SOUKYU GURENTAI", "regions": ["Japan"]}
    store.merge(doc, "batocera", [{"path": "Soukyuu Gurentai (Japan)/SOUKYU_GURENTAI.cue", "header": h}], NOW)
    assert list(doc["games"]) == ["soukyu-gurentai"]
    _, warn, renames = store.merge(doc, "lab", [{"path": "Soukyuu Gurentai (Japan)/Soukyuu Gurentai (Japan).cue", "header": h}], LATER)
    assert list(doc["games"]) == ["soukyuu-gurentai"] and renames == {"soukyu-gurentai": "soukyuu-gurentai"}
    by = {f["node"]: names.variant_label(f["variants"]) for f in doc["games"]["soukyuu-gurentai"]["files"]}
    assert by == {"lab": "original", "batocera": "original"}          # same game, badly named: not a mod
    assert names.same_title("SOUKYU_GURENTAI", "Soukyuu Gurentai") and not names.same_title("Crazy Sonic", "Sonic The Hedgehog")


def test_reused_product_id_with_a_different_header_title_is_another_game():
    doc = store.empty("saturn")
    store.merge(doc, "batocera", [
        {"path": "Virtua Fighter 2 (Japan)/Virtua Fighter 2 (Japan).cue", "header": {"id": "GS-9079", "title": "VIRTUA FIGHTER 2", "regions": ["Japan"]}},
        {"path": "Virtua Fighter Kids (Japan)/Virtua Fighter Kids (Japan).cue", "header": {"id": "GS-9079", "title": "VF. KIDS", "regions": ["Japan"]}},
    ], NOW)
    assert sorted(doc["games"]) == ["virtua-fighter-2", "virtua-fighter-kids"]


def test_name_fallback_joins_across_nodes():
    doc = store.empty("megadrive")
    store.merge(doc, "batocera",  [{"path": "Sonic the Hedgehog (USA, Europe).md", "header": SONIC_H}], NOW)
    store.merge(doc, "megadrive", [{"path": "Sonic the Hedgehog (Japan).chd",      "header": None}], NOW)
    g = doc["games"]["sonic-the-hedgehog"]
    assert sorted(f["node"] for f in g["files"]) == ["batocera", "megadrive"]
    assert [f["regions"] for f in g["files"]] == [["Japan", "USA", "Europe"], []]   # none from the name


def test_variant_with_no_base_warns():
    doc = store.empty("megadrive")
    _, warn, _ = store.merge(doc, "batocera", [{"path": "Sonic Boss Rush [Boss Versus].md", "header": None}], NOW)
    assert [w["code"] for w in warn] == ["new-game-variant"]
    _, warn, _ = store.merge(doc, "batocera", [{"path": "Sonic Boss Rush [Boss Versus].md", "header": None}], LATER)
    assert warn == []


def test_first_original_retitles_and_rekeys_a_mod_only_game():
    doc = store.empty("megadrive")
    store.merge(doc, "megadrive", [{"path": "Sonic 1 Boss Mod [Boss Versus].md", "header": SONIC_H}], NOW)
    assert list(doc["games"]) == ["sonic-1-boss-mod"]
    favs = {"games": {"megadrive": ["sonic-1-boss-mod"]}, "imported": {}}
    credits = {"sonic-1-boss-mod/Boss Versus": {"author": "francesc"}}

    _, warn, renames = store.merge(doc, "batocera", [{"path": "Sonic the Hedgehog (Japan).md", "header": SONIC_H}], LATER)
    assert renames == {"sonic-1-boss-mod": "sonic-the-hedgehog"}
    assert [w["code"] for w in warn] == ["game-rekeyed"]
    g = doc["games"]["sonic-the-hedgehog"]
    assert g["title"] == "Sonic the Hedgehog" and len(g["files"]) == 2 and list(doc["games"]) == ["sonic-the-hedgehog"]

    store.rekey_refs(favs, credits, "megadrive", renames)
    assert favs["games"]["megadrive"] == ["sonic-the-hedgehog"]
    assert credits == {"sonic-the-hedgehog/Boss Versus": {"author": "francesc"}}


def test_delete_is_marked_kept_and_restored():
    doc = store.empty("megadrive")
    store.merge(doc, "batocera", [{"path": "A.md", "header": None}, {"path": "B.md", "header": None}], NOW)
    c, _, _ = store.merge(doc, "batocera", [{"path": "A.md", "header": None}], LATER)
    b = doc["games"]["b"]["files"][0]
    assert c["deleted"] == 1 and b["status"] == "deleted" and b["lastSeen"] == NOW
    c, _, _ = store.merge(doc, "batocera", [{"path": "A.md", "header": None}, {"path": "B.md", "header": None}], LATER)
    assert c["restored"] == 1 and b["status"] == "present" and b["lastSeen"] == LATER


def test_other_nodes_untouched_by_a_scan():
    doc = store.empty("megadrive")
    store.merge(doc, "megadrive", [{"path": "A.md", "header": None}], NOW)
    store.merge(doc, "batocera", [], LATER)
    assert doc["games"]["a"]["files"][0]["status"] == "present"


def test_save_load_roundtrip():
    root = tempfile.mkdtemp()
    doc = store.empty("megadrive")
    store.merge(doc, "batocera", [{"path": "Sonic the Hedgehog (USA, Europe).md", "header": SONIC_H}], NOW)
    store.save(root, doc)
    assert store.load(root, "megadrive") == doc
    assert store.load(root, "saturn") == store.empty("saturn")


# -- batocera sync (scan + gamelist + favourites) ----------------------------

def batocera_megadrive():
    """A fake /userdata/roms/megadrive: fixture gamelist + synthesised ROMs + media."""
    d = tempfile.mkdtemp()
    shutil.copy(os.path.join(FIXTURES, "batocera", "megadrive", "gamelist.xml"), d)
    rom = md_rom(b"GM 00001009-00", b"SONIC THE HEDGEHOG")
    for name, data in [("Sonic the Hedgehog (USA, Europe).md", rom),
                       ("Sonic 1 Boss Mod [Boss Versus v0.3].md", rom),
                       ("Streets of Rage 2 (USA).zip", b"PK\x03\x04"),
                       ("CDRomance.url", b"[InternetShortcut]"), ("gamelist.xml.old", b"<x/>")]:
        with open(os.path.join(d, name), "wb") as f:
            f.write(data)
    os.makedirs(os.path.join(d, "images"))
    open(os.path.join(d, "images", "Sonic the Hedgehog (USA, Europe)-image.png"), "wb").close()
    return d


def test_scan_skips_media_and_reads_headers():
    got = {g["path"]: g for g in scan.scan_dir(batocera_megadrive(), "megadrive")}
    assert sorted(got) == ["Sonic 1 Boss Mod [Boss Versus v0.3].md",
                           "Sonic the Hedgehog (USA, Europe).md", "Streets of Rage 2 (USA).zip"]
    assert got["Sonic the Hedgehog (USA, Europe).md"]["header"]["id"] == "GM 00001009-00"
    assert got["Streets of Rage 2 (USA).zip"]["header"] is None


def test_scan_disc_descriptors_consume_tracks():
    d = tempfile.mkdtemp()
    ip = ipbin(b"SEGA SEGAKATANA ", 0x40, b"HDR-0073", 0x80, b"SHENMUE", True, 0x30, b"J  ")
    with open(os.path.join(d, "Shenmue (Japan).gdi"), "w") as f:
        f.write('3\n1 0 4 2352 track01.bin 0\n2 756 0 2352 "track 02.raw" 0\n3 45000 4 2352 track03.bin 0\n')
    for fn, data in [("track01.bin", b""), ("track 02.raw", b""), ("track03.bin", ip)]:
        with open(os.path.join(d, fn), "wb") as f:
            f.write(data)
    got = scan.scan_dir(d, "dreamcast")
    assert [g["path"] for g in got] == ["Shenmue (Japan).gdi"]
    assert got[0]["header"]["id"] == "HDR-0073"


def test_remote_script_runs_standalone():
    """The SSH path: the packed program must run with nothing but python3 and argv."""
    d = batocera_megadrive()
    out = subprocess.run([sys.executable, "-c", scan.remote_script(), d, "megadrive"],
                         stdout=subprocess.PIPE, cwd=tempfile.gettempdir())
    got = scan.parse_output("banner noise\n" + out.stdout.decode())
    assert got == scan.scan_dir(d, "megadrive")


def test_failed_scan_raises_instead_of_merging():
    try:
        scan.parse_output("ssh: connect to host batocera port 22: Connection refused")
    except ValueError:
        return
    assert False, "a failed scan must not look like an empty one"


def test_gamelist_and_one_time_favourite_import():
    d = batocera_megadrive()
    with open(os.path.join(d, "gamelist.xml")) as f:
        gl = gamelist.parse(f.read())
    doc = store.empty("megadrive")
    store.merge(doc, "batocera", scan.scan_dir(d, "megadrive"), NOW)
    store.apply_scraped(doc, "batocera", gl)
    sonic = [f for f in doc["games"]["sonic-the-hedgehog"]["files"] if not f["variants"]][0]
    assert sonic["scraped"]["image"] == "images/Sonic the Hedgehog (USA, Europe)-image.png"

    favs = {"games": {}, "imported": {}}
    assert store.import_favourites(favs, doc, "batocera", gl, NOW) == 1   # "Gone From Disk" has no file
    assert favs["games"] == {"megadrive": ["sonic-the-hedgehog"]}
    favs["games"]["megadrive"] = []                                      # un-starred in Pluto
    assert store.import_favourites(favs, doc, "batocera", gl, LATER) is None
    assert favs["games"]["megadrive"] == []


def test_broken_gamelist_is_empty():
    assert gamelist.parse("<gameList><game>") == {}


# -- service: sync over a fake ssh + the merged view -------------------------

def fake_ssh(node, argv, stdin=None):
    """Run the would-be-remote program locally, exactly as ssh would hand it argv + stdin."""
    assert len(" ".join(argv)) < 9000, "remote command too long for dropbear"
    r = subprocess.run([sys.executable] + argv[1:], input=stdin.encode() if stdin else None,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return r.returncode, "motd banner\n" + r.stdout.decode()


CONFIG = {"nodeConsoles": {"batocera": ["*"], "megadrive": ["megadrive"], "dc": ["dreamcast"]},
          "systems": {"megadrive": {"name": "Mega Drive", "header": "megadrive"}, "snes": {"name": "Super Nintendo"}}}


def test_sync_all_then_view_merges_physical_into_one_row():
    roms, root = tempfile.mkdtemp(), tempfile.mkdtemp()
    os.rename(batocera_megadrive(), os.path.join(roms, "megadrive"))
    os.makedirs(os.path.join(roms, "snes"))                     # empty system: not listed
    os.makedirs(os.path.join(roms, "pygame"))                   # ignored system: never listed
    open(os.path.join(roms, "pygame", "game.pygame"), "w").write("x")
    lines = []
    assert service.sync(root, "*", dict(CONFIG, ignoreSystems=["pygame"]), fake_ssh, lambda s: {"sonic the hedgehog (usa, europe)": ["batocera"]},
                        lines.append, NOW, roms=roms)["merged"] == 1
    assert any(l.startswith("batocera/megadrive: 3 added") for l in lines), lines
    assert any("favourites imported" in l for l in lines)

    with open(os.path.join(root, "megadrive", "physical.json"), "w") as f:
        f.write('{"items": [{"title": "Sonic the Hedgehog", "id": "GM 00001009-00", "format": "Cartridge"},'
                ' {"title": "Ecco the Dolphin", "format": "Cartridge"}]}')
    view = service.system_view(root, "megadrive")
    by = {g["key"]: g for g in view["games"]}
    assert [g["title"] for g in view["games"]] == ["Ecco the Dolphin", "Sonic the Hedgehog", "Streets of Rage 2"]
    sonic = by["sonic-the-hedgehog"]
    assert len(sonic["files"]) == 2 and len(sonic["physical"]) == 1          # ROM + mod + shelf copy, one row
    assert sonic["favourite"] and sonic["saves"] == ["batocera"] and sonic["nodes"] == ["batocera"]
    assert by["ecco-the-dolphin"]["files"] == [] and by["ecco-the-dolphin"]["physical"]
    assert [s["system"] for s in service.systems(root)] == ["megadrive"]


def test_sync_all_marks_an_emptied_system_deleted():
    roms, root = tempfile.mkdtemp(), tempfile.mkdtemp()
    os.rename(batocera_megadrive(), os.path.join(roms, "megadrive"))
    service.sync(root, "*", CONFIG, fake_ssh, None, lambda l: None, NOW, roms=roms)
    shutil.rmtree(os.path.join(roms, "megadrive"))
    service.sync(root, "*", CONFIG, fake_ssh, None, lambda l: None, LATER, roms=roms)
    files = [f for g in store.load(root, "megadrive")["games"].values() for f in g["files"]]
    assert files and all(f["status"] == "deleted" for f in files)


def test_unreachable_batocera_warns_and_the_rest_still_syncs():
    lib, root, lines = tempfile.mkdtemp(), tempfile.mkdtemp(), []
    os.makedirs(os.path.join(lib, "megadrive", "roms"))
    open(os.path.join(lib, "megadrive", "roms", "Ecco the Dolphin (USA).md"), "wb").close()
    cfg = dict(CONFIG, nodeConsoles={"batocera": ["*"], "lab": ["*"], "megadrive": ["megadrive"]})
    got = service.sync(root, "megadrive", cfg, lambda n, a, stdin=None: (255, "ssh: Connection refused"),
                       None, lines.append, NOW, lab_roms=lib)
    assert got == {"merged": 1, "skipped": 1}, lines
    assert any(l.startswith("WARN batocera: scan failed, skipped") for l in lines)
    assert "megadrive: not built yet, skipped" in lines
    files = [f for g in store.load(root, "megadrive")["games"].values() for f in g["files"]]
    assert [f["node"] for f in files] == ["lab"]


def test_one_bad_system_does_not_stop_the_others():
    root, lines = tempfile.mkdtemp(), []
    found = {"megadrive": {"files": [{"path": "A.md", "header": None}], "gamelist": ""},
             "snes": {"files": [{"path": "B.sfc"}], "gamelist": "<gameList><game><path>./B.sfc"}}
    real_merge = store.merge
    def flaky(doc, node, scan_, now, scope=None, strip=None):
        if doc["system"] == "megadrive":
            raise IOError("disk hiccup")
        return real_merge(doc, node, scan_, now, scope, strip)
    store.merge = flaky
    try:
        got = service.sync(root, "*", dict(CONFIG, nodeConsoles={"batocera": ["*"]}),
                           lambda n, a, stdin=None: (0, "--CPC-GAMELIST--\n%s\n--CPC-GAMELIST--" % json.dumps(found)),
                           None, lines.append, NOW)
    finally:
        store.merge = real_merge
    assert got == {"merged": 1, "skipped": 1}, lines
    assert any("WARN batocera/megadrive: merge failed" in l for l in lines)
    assert store.load(root, "snes")["games"]


def _sfo(serial, name, category="HG"):
    """A PARAM.SFO carrying CATEGORY + TITLE + TITLE_ID, as the PS3 writes one."""
    import struct
    keys, vals, idx = b"", b"", b""
    entries = [("CATEGORY", category), ("TITLE", name), ("TITLE_ID", serial)]
    for k, v in entries:
        kb, vb = k.encode() + b"\0", v.encode() + b"\0"
        idx += struct.pack("<HHIII", len(keys), 0x0204, len(vb), len(vb), len(vals))
        keys += kb; vals += vb
    head = b"\x00PSF" + struct.pack("<I", 0x101)
    key_off = len(head) + 12 + len(idx)
    return head + struct.pack("<III", key_off, key_off + len(keys), len(entries)) + idx + keys + vals


def test_favourite_games_lists_every_system_and_skips_stale_stars():
    root = tempfile.mkdtemp()
    doc = store.empty("psx")
    store.merge(doc, "batocera", [{"path": "Oddworld - Abe's Oddysee (Europe).chd", "header": None}], NOW)
    store.save(root, doc)
    store.save_favourites(root, {"games": {"psx": ["oddworld-abe-s-oddysee", "a-game-long-gone"]},
                                 "imported": {}})
    got = service.favourite_games(root)["games"]
    assert got == [{"system": "psx", "key": "oddworld-abe-s-oddysee", "title": "Oddworld - Abe's Oddysee"}]
    shutil.rmtree(root)


def test_mame_titles_come_from_the_scrape_not_the_romset():
    """mslug2 is how MAME finds the file, not what the game is called."""
    root = tempfile.mkdtemp()
    doc = store.empty("mame")
    store.merge(doc, "batocera", [{"path": "mslug2.zip", "header": None}], NOW)
    # the scraper's tag in brackets is not part of the name
    store.apply_scraped(doc, "batocera", {"mslug2.zip": {"name": "Metal Slug 2 (Neo-Geo)", "image": "", "thumbnail": ""}})
    store.save(root, doc)
    g = service.system_view(root, "mame")["games"][0]
    assert g["title"] == "Metal Slug 2" and g["fileTitle"] == "mslug2"
    assert g["key"] == "mslug2"                    # covers, favourites, labels still key on it
    shutil.rmtree(root)


def test_send_to_a_card_skips_an_archive_it_cannot_unpack():
    """A .7z copied verbatim into SAROO/ISO stopped the cart booting: skip, do not copy."""
    put = []
    card = {"mount": lambda: None, "exists": lambda n: False,
            "put": lambda src, name: put.append(name), "finish": lambda: []}
    plan = {"copies": [{"game": "densha", "name": "Densha de Go! EX (Japan)", "kind": "game",
                        "source": {"node": "lab", "path": "Densha de Go! EX (Japan).7z"}}], "skipped": []}
    ctx = {"target": "saturn", "system": "saturn", "locate": lambda src: "/lab/" + src["path"],
           "emit": None, "rom_ext": lambda src: "." + src["path"].rsplit(".", 1)[-1], "unpack": True,
           "card": card, "members": None}
    send._files(plan, ctx)
    assert put == []
    assert plan["skipped"] and ".7z can't be unpacked here" in plan["skipped"][0]["why"]


def test_send_writes_a_tool_into_the_kind_folder_and_games_where_they_were():
    """SD_SEND_DIRS=tool:Mega Drive/Tools: a tool lands in Tools/, a game still in the root."""
    put, have = [], set()
    card = {"mount": lambda: None, "exists": lambda n: n in have,
            "put": lambda src, name: put.append(name), "finish": lambda: []}
    plan = {"copies": [
        {"game": "sonic", "name": "Sonic The Hedgehog (USA, Europe)", "kind": "game",
         "source": {"node": "lab", "path": "Sonic.md"}},
        {"game": "md-test", "name": "MD Test Cart", "kind": "tool",
         "source": {"node": "lab", "path": "MD Test Cart.bin"}},
    ], "skipped": []}
    ctx = {"target": "megadrive", "system": "megadrive", "locate": lambda src: "/lab/" + src["path"],
           "emit": None, "rom_ext": lambda src: "." + src["path"].rsplit(".", 1)[-1], "unpack": False,
           "card": card, "members": None, "kind_dirs": {"tool": "Tools"}}
    send._files(plan, ctx)
    assert put == ["Sonic The Hedgehog (USA, Europe).md", "Tools/MD Test Cart.bin"]
    # no kind folder configured: everything where it always went (backwards compatible)
    put.clear()
    send._files(plan, dict(ctx, kind_dirs={}))
    assert put == ["Sonic The Hedgehog (USA, Europe).md", "MD Test Cart.bin"]


def test_send_skips_an_unreachable_source_and_still_copies_the_rest():
    """Batocera off: its games are skipped with the reason (one SSH timeout, not one each), and
    the lab copies still land. One failed source read used to abort the whole send."""
    put, reads = [], []
    def put_fn(src, name):
        reads.append(src)
        if src.startswith("batocera:"):
            raise send.SourceUnavailable("could not read %s from batocera: ssh: connect to host "
                                         "192.0.2.57 port 22: Operation timed out" % name)
        put.append(name)
    card = {"mount": lambda: None, "exists": lambda n: False, "put": put_fn, "finish": lambda: []}
    plan = {"copies": [
        {"game": "ninjas", "name": "3 Ninjas Kick Back (USA)", "kind": "game",
         "source": {"node": "batocera", "path": "3 Ninjas.md"}},
        {"game": "aladdin", "name": "Aladdin (USA)", "kind": "game",
         "source": {"node": "batocera", "path": "Aladdin.md"}},
        {"game": "justifier", "name": "Justifier Test", "kind": "tool",
         "source": {"node": "lab", "path": "Justifier Test.bin"}},
    ], "skipped": []}
    ctx = {"target": "megadrive", "system": "megadrive",
           "locate": lambda src: ("batocera:/userdata/" if src["node"] == "batocera" else "/lab/") + src["path"],
           "emit": None, "rom_ext": lambda src: "." + src["path"].rsplit(".", 1)[-1], "unpack": False,
           "card": card, "members": None, "kind_dirs": {"tool": "Tools"}}
    r = send._files(plan, ctx)
    assert put == ["Tools/Justifier Test.bin"] and r["count"] == 1
    assert len([s for s in reads if s.startswith("batocera:")]) == 1     # the second never waits
    assert [s["game"] for s in plan["skipped"]] == ["3 Ninjas Kick Back (USA)", "Aladdin (USA)"]
    assert "Operation timed out" in plan["skipped"][0]["why"]
    assert plan["skipped"][1]["why"] == "batocera is off or unreachable"


def test_a_gdemu_card_is_read_by_slot_from_its_text_files():
    """GDEMU: 01 is the menu (skipped), every other slot is NN/disc.gdi or NN/disc.cdi named
    by name.txt, with serial.txt standing in when the disc has no readable header (.cdi)."""
    root = tempfile.mkdtemp()
    def slot(n, files):
        os.makedirs(os.path.join(root, n))
        for name, data in files.items():
            with open(os.path.join(root, n, name), "wb") as f:
                f.write(data)
    gdi = b"3\n1 0 4 2352 track01.bin 0\n2 756 0 2352 track02.raw 0\n3 45000 4 2048 track03.bin 0\n"
    slot("01", {"disc.gdi": gdi, "track01.bin": b"x", "track02.raw": b"x", "track03.bin": b"x", "name.txt": b"openMenu"})
    slot("02", {"disc.gdi": gdi, "track01.bin": b"x", "track02.raw": b"x", "track03.bin": b"x",
                "name.txt": b"Sonic Adventure\r\n", "serial.txt": b"MK-51000"})
    slot("03", {"disc.cdi": b"x" * 10, "name.txt": b"Ghetto Blaster", "serial.txt": b"HB_GHETTO"})
    slot("04", {"disc.mds": b"x", "disc.mdf": b"x", "name.txt": b"Ikaruga"})
    slot("05", {"disc.ccd": b"x", "disc.img": b"x", "disc.sub": b"x", "name.txt": b"Rez"})
    found = scan.scan_dir(root, None, {"dirs": ["01"], "exts": [".sub"]})
    by = {f["path"]: f for f in found}
    # tracks and pair data files consumed, menu skipped: one game per slot
    assert sorted(by) == ["02/disc.gdi", "03/disc.cdi", "04/disc.mds", "05/disc.ccd"], sorted(by)
    assert by["02/disc.gdi"]["name"] == "Sonic Adventure.gdi"
    assert by["02/disc.gdi"]["header"]["id"] == "MK-51000"
    assert by["03/disc.cdi"]["name"] == "Ghetto Blaster.cdi"
    assert by["03/disc.cdi"]["header"] == {"id": "HB_GHETTO", "title": "Ghetto Blaster", "regions": []}
    doc = store.empty("dreamcast")
    store.merge(doc, "dc", [dict(f, path="GDEMU/" + f["path"]) for f in found], NOW, scope="GDEMU/")
    assert sorted(g["title"] for g in doc["games"].values()) == ["Ghetto Blaster", "Ikaruga", "Rez", "Sonic Adventure"]
    # the generic card writer must never be used on it: a GDEMU card has its own strategy
    assert send.strategy_for({"SD_LABEL": "GDEMU", "SD_ROMS_DIR": ".", "SD_LAYOUT": "gdemu"}) == "gdemu"
    assert send.strategy_for({"SD_LABEL": "EDMD", "SD_ROMS_DIR": "Mega Drive"}) == "sd"
    shutil.rmtree(root)


def test_a_gdemu_slot_that_now_holds_another_disc_is_another_copy():
    """A GDEMU card is numbered slots (GDEMU/NN/disc.gdi): the path says the slot, never the game. When slots are deleted or renumbered,
    a path that held one disc holds another, and the sync used to call it "present" and keep the old name, so the Media tab named slots
    for games that were no longer there (and a send could not tell what it already had). A copy is told apart by its disc id and its
    mod (variant) name; one that only moved to another slot is the same copy and keeps its first-seen date."""
    def card(slots):
        out = []
        for n, (name, gid) in slots.items():
            out.append({"path": "GDEMU/%02d/disc.gdi" % n, "name": name + ".gdi", "header": {"id": gid, "title": name.split(" [")[0], "regions": []}})
        return out
    first = {2: ("Densha De Go 2", "T1102M"), 3: ("Tokyo Bus Guide", "T35402M"), 4: ("Crazy Taxi (Europe) [Sandbox by CPC]", "MK-51035"),
             5: ("Virtua Tennis 2 (Europe)", "MK-5118650"), 6: ("Crazy Taxi (Europe) [Walking Tour by cpc]", "MK-51035"),
             7: ("Crazy Taxi (Europe) [Decomp by cpc]", "MK-51035")}
    doc = store.empty("dreamcast")
    store.merge(doc, "dc", card(first), "2026-10-20T10:00:00Z", scope="GDEMU/")
    # the Sandbox slot is deleted and the slots after it move down: 4 = Virtua Tennis 2, 5 = Walking Tour, 6 = Decomp
    second = {2: first[2], 3: first[3], 4: first[5], 5: first[6], 6: first[7]}
    counts, _, _ = store.merge(doc, "dc", card(second), "2026-10-25T10:00:00Z", scope="GDEMU/")
    present = {f["path"]: f for g in doc["games"].values() for f in g["files"] if f["node"] == "dc" and f["status"] == "present"}
    named = {p: (next(g["title"] for g in doc["games"].values() if f in g["files"]), [v["name"] for v in f["variants"]])
             for p, f in present.items()}
    assert named["GDEMU/04/disc.gdi"] == ("Virtua Tennis 2", []), named["GDEMU/04/disc.gdi"]
    assert named["GDEMU/05/disc.gdi"] == ("Crazy Taxi", ["Walking Tour"]), named["GDEMU/05/disc.gdi"]
    assert named["GDEMU/06/disc.gdi"] == ("Crazy Taxi", ["Decomp"]), named["GDEMU/06/disc.gdi"]
    assert "GDEMU/07/disc.gdi" not in present                                    # the last slot is gone
    sandbox = [f for g in doc["games"].values() for f in g["files"] if [v["name"] for v in f["variants"]] == ["Sandbox"]]
    assert [f["status"] for f in sandbox] == ["deleted"], sandbox                 # deleted for good, not renamed into another game
    # a copy that only changed slot keeps one record and its first-seen date
    walking = [f for g in doc["games"].values() for f in g["files"] if [v["name"] for v in f["variants"]] == ["Walking Tour"]]
    assert len(walking) == 1 and walking[0]["path"] == "GDEMU/05/disc.gdi" and walking[0]["firstSeen"] == "2026-10-20T10:00:00Z", walking
    assert counts["moved"] >= 2, counts
    # and the same card scanned again changes nothing
    again, _, _ = store.merge(doc, "dc", card(second), "2026-10-25T11:00:00Z", scope="GDEMU/")
    assert (again["added"], again["deleted"], again["moved"]) == (0, 0, 0), again


def test_a_file_in_a_cards_tools_folder_is_filed_as_a_tool_unless_you_said_otherwise():
    root = tempfile.mkdtemp()
    doc = store.empty("megadrive")
    store.merge(doc, "megadrive", [
        {"path": "EDMD/Tools/MD Test Cart.bin", "header": None},
        {"path": "EDMD/Sonic The Hedgehog (USA, Europe).md", "header": None},
        {"path": "EDMD/Tools/Controller Test.bin", "header": None},
    ], NOW, scope="EDMD/")
    store.save(root, doc)
    service.set_kind(root, "megadrive", "controller-test", "game")    # a choice made in the drawer...
    kinds = store.load_kinds(root); kinds.setdefault("megadrive", {})["controller-test"] = "game"
    store.save_kinds(root, kinds)
    service._mark_kind_dirs(root, "megadrive", "megadrive", "EDMD", {"tool": "Tools"})
    k = store.load_kinds(root)["megadrive"]
    assert k["md-test-cart"] == "tool"
    assert "sonic-the-hedgehog" not in k
    assert k["controller-test"] == "game"                              # ...is never overridden
    shutil.rmtree(root)


def test_set_kind_files_a_game_as_a_tool_and_back():
    """From the drawer: what a thing IS is decided while looking at it, not in a JSON file."""
    root = tempfile.mkdtemp()
    assert service.set_kind(root, "ps3", "pkgi-ps3", "tool") == "tool"
    assert store.load_kinds(root)["ps3"] == {"pkgi-ps3": "tool"}
    assert service.set_kind(root, "ps3", "pkgi-ps3", "game") == "game"
    assert store.load_kinds(root).get("ps3") in ({}, None)      # empty system, not a stray key
    try:
        service.set_kind(root, "ps3", "pkgi-ps3", "gadget")
        raise AssertionError("an unknown kind must be refused")
    except ValueError:
        pass
    shutil.rmtree(root)


def test_sfo_reads_a_ps3_title_and_ignores_a_short_read():
    assert sfo.title(_sfo("BLES00107", "SEGA Rally", "GD")) == ("BLES00107", "SEGA Rally", "GD")
    assert sfo.title(_sfo("BLES00107", "SEGA Rally")[:24]) == ("", "", "")
    assert sfo.title(b"not a sfo at all") == ("", "", "")
    # GD is the install half of a disc game: mounting it boots nothing
    assert "HG" in sfo.BOOTABLE and "GD" not in sfo.BOOTABLE


def test_scan_ftp_reads_isos_and_installed_titles():
    """The PS3 has no shell: games come off it as an ISO listing plus PARAM.SFO reads."""
    tree = {
        "/dev_hdd0/PS3ISO": [("Sonic Unleashed (Europe).iso", False, 4096), ("notes.txt", False, 10)],
        "/dev_hdd0/GAMES": [("BLES00229-[GTA IV]", True, 0)],
        "/dev_hdd0/game": [("BLES00107", True, 0), ("RXMSL0212", True, 0), ("PS3XPLOIT", True, 0)],
    }
    sfos = {
        "/dev_hdd0/GAMES/BLES00229-[GTA IV]/PS3_GAME/PARAM.SFO": _sfo("BLES00229", "Grand Theft Auto IV"),
        # a real install: the folder is the serial, PARAM.SFO carries a dev placeholder
        "/dev_hdd0/game/BLES00107/PARAM.SFO": _sfo("SR12345", "SEGA Rally\u2122", "GD"),
        "/dev_hdd0/game/RXMSL0212/PARAM.SFO": _sfo("", "Metal Slug 5"),
        "/dev_hdd0/game/PS3XPLOIT/PARAM.SFO": _sfo("", "PKG/ROM Launcher"),
    }
    client = {"list": lambda h, p: tree.get(p, []), "read": lambda h, p: sfos[p]}
    got = service._scan_ftp(client, "ps3.lan", [("/dev_hdd0/PS3ISO", "iso"),
                                                ("/dev_hdd0/GAMES", "folder"),
                                                ("/dev_hdd0/game", "installed")])
    by = {g["path"]: g for g in got}
    assert sorted(by) == ["GAMES/BLES00229-[GTA IV]", "PS3ISO/Sonic Unleashed (Europe).iso",
                          "game/BLES00107", "game/PS3XPLOIT", "game/RXMSL0212"]
    assert by["PS3ISO/Sonic Unleashed (Europe).iso"]["header"] is None        # name says it all
    assert by["game/BLES00107"]["header"]["id"] == "BLES00107"   # folder name, not the SFO
    assert by["game/BLES00107"]["header"]["title"] == "SEGA Rally\u2122"   # header keeps it raw
    # an arcade PKG and a HEN tool have no Sony serial, but they still come through: a
    # title has to be in the catalogue to be booted from Pluto
    assert by["game/RXMSL0212"]["header"]["id"] == "RXMSL0212"
    # the name merge reads the title from, not the folder: PARAM.SFO's TITLE plus the
    # region the serial implies, with a slash in a title kept out of the path
    assert by["game/BLES00107"]["name"] == "SEGA Rally (Europe).ps3"   # (tm) dropped
    assert by["game/RXMSL0212"]["name"] == "Metal Slug 5.ps3"
    assert by["game/PS3XPLOIT"]["name"] == "PKG-ROM Launcher.ps3"
    assert service.ps3_region("BLUS30068") == "USA" and service.ps3_region("RXMSL0212") == ""
    assert service.PS3_SERIAL.match("BLES00107") and not service.PS3_SERIAL.match("RXMSL0212")
    # the category travels with the file, so a boot can refuse an install honestly
    assert by["game/BLES00107"]["category"] == "GD" and by["game/RXMSL0212"]["category"] == "HG"


def test_scan_ftp_survives_a_folder_the_plugin_hides():
    client = {"list": lambda h, p: (_ for _ in ()).throw(IOError("550 no access")),
              "read": lambda h, p: b""}
    assert service._scan_ftp(client, "ps3.lan", [("/dev_hdd0/PS3ISO", "iso")]) == []


# -- covers ------------------------------------------------------------------


def test_cover_falls_back_to_the_same_game_under_another_system():
    """An arcade title bought again as a PS3 PKG: use the art we already hold for MAME."""
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, "mame", "covers"))
    os.makedirs(os.path.join(root, "ps3", "covers"))
    with open(os.path.join(root, "mame", "covers", "snowbros.png"), "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\nsnowbros art")
    got = covers.from_other_system(root, "ps3", "snowbros")
    assert got and got.endswith("ps3/covers/snowbros.png")
    assert open(got, "rb").read().endswith(b"snowbros art")
    assert covers.from_other_system(root, "ps3", "a-game-nobody-has") is None
    shutil.rmtree(root)


def test_cover_matches_a_differently_spaced_art_name():
    """libretro writes OutRun, Space Harrier 3D, NewZealand Story: same game, own spelling."""
    art = ["OutRun (USA, Europe)", "Space Harrier 3D (World)", "NewZealand Story, The (Europe)",
           "Wimbledon (Europe)"]
    def game(title):
        return {"key": names.key(title), "title": title, "files": [], "physical": []}
    assert covers.best_match(game("Out Run"), art) == "OutRun (USA, Europe)"
    assert covers.best_match(game("Space Harrier 3-D"), art) == "Space Harrier 3D (World)"
    assert covers.best_match(game("New Zealand Story, The"), art) == "NewZealand Story, The (Europe)"
    assert covers.best_match(game("Wimbledon II"), art) is None      # a sequel is another game

class _NotFound(Exception):
    code = 404


class _Resp(object):
    def __init__(self, data): self.data = data
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self.data


def test_cover_candidates_and_cache():
    game = {"key": "sonic-the-hedgehog", "title": "Sonic the Hedgehog", "files": [
        {"path": "hacks/Sonic [Boss Versus].md", "status": "present", "variants": [{"kind": "mod", "name": "Boss Versus"}]},
        {"path": "Sonic the Hedgehog (USA, Europe) [!].md", "status": "present", "variants": [{"kind": "mod", "name": "!"}]},
        {"path": "Sonic the Hedgehog (Japan).md", "status": "present", "variants": []},
        {"path": "Gone: Deleted (Japan).md", "status": "deleted", "variants": []}]}
    c = covers.candidates(game)
    assert c[0] == "Sonic the Hedgehog (Japan)"                      # originals first, deleted skipped
    assert "Sonic the Hedgehog (USA, Europe)" in c and c[-1] == "Sonic the Hedgehog"

    root, asked = tempfile.mkdtemp(), []
    def opener(req, timeout):
        asked.append(req.full_url)
        if "git/trees" in req.full_url:
            raise IOError("rate limited")        # no index: exact candidates only
        if "USA" in req.full_url:
            return _Resp(b"\x89PNG\r\n\x1a\nart")
        raise _NotFound()
    path = covers.fetch(root, "megadrive", game, "Sega_-_Mega_Drive_-_Genesis", opener)
    assert path and open(path, "rb").read().endswith(b"art") and "Sega_-_Mega_Drive_-_Genesis" in asked[0]
    n = len(asked)
    assert covers.fetch(root, "megadrive", game, "x", opener) == path and len(asked) == n   # cached, no refetch

    assert covers.fetch(root, "megadrive", dict(game, key="norepo"), None, opener) is None
    assert covers.cached(root, "megadrive", "norepo") is None          # no repo: not a miss
    with open(os.path.join(root, "megadrive", "covers", "_index.json"), "w") as f:
        json.dump([], f)                                             # art list loaded: a clean miss
    lost = dict(game, key="lost", files=[], title="Nope")
    assert covers.fetch(root, "megadrive", lost, "x", opener) is None and covers.cached(root, "megadrive", "lost") == "miss"
    covers.clear_misses(root, "megadrive")
    assert covers.cached(root, "megadrive", "lost") is None


def test_uploaded_cover_wins_and_is_validated():
    root = tempfile.mkdtemp()
    game = {"key": "akira", "title": "AkiraGBC", "files": []}
    def never(req, timeout):
        raise AssertionError("uploaded art must not hit the network")
    try:
        covers.save_custom(root, "gbc", "akira", b"<html>nope")
        assert False, "non-image accepted"
    except ValueError:
        pass
    covers.save_custom(root, "gbc", "akira", b"\x89PNG\r\n\x1a\nfirst")
    jpg = covers.save_custom(root, "gbc", "akira", b"\xff\xd8\xff\xe0second")      # replace, new type
    assert os.listdir(os.path.join(root, "gbc", "art")) == ["akira.jpg"]
    assert covers.fetch(root, "gbc", game, "Nintendo_-_Game_Boy_Color", never) == jpg
    covers.clear_misses(root, "gbc")
    assert covers.custom(root, "gbc", "akira") == jpg


def test_network_trouble_is_not_cached_as_a_miss():
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, "sms", "covers"))
    with open(os.path.join(root, "sms", "covers", "_index.json"), "w") as f:
        json.dump(["Zillion (USA, Europe) (Rev 1)"], f)
    game = {"key": "zillion", "title": "Zillion", "files": [{"path": "Zillion (USA, Europe) (Rev 1).zip", "status": "present", "variants": []}]}
    def offline(req, timeout):
        raise IOError("timed out")
    assert covers.fetch(root, "sms", game, "Sega_-_Master_System_-_Mark_III", offline) is None
    assert covers.cached(root, "sms", "zillion") is None           # retried next time, not a miss


def test_batocera_scraped_image_is_a_cover_source():
    root = tempfile.mkdtemp()
    doc = store.empty("mame")
    store.merge(doc, "batocera", [{"path": "sf2.zip", "header": None}], NOW)
    store.apply_scraped(doc, "batocera", {"sf2.zip": {"name": "Street Fighter II", "image": "images/sf2-image.png", "thumbnail": "images/sf2-thumb.jpg"}})
    store.save(root, doc)
    asked = []
    def read(node, path):
        asked.append((node, path))
        return b"\xff\xd8\xff\xe0jpegdata"
    path = service.cover(root, "mame", "sf2", {"systems": {}}, read)
    assert path and path.endswith("sf2.jpg") and asked == [("batocera", "/userdata/roms/mame/images/sf2-thumb.jpg")]   # box art, never the screenshot
    assert service.cover(root, "mame", "sf2", {"systems": {}}, read) == path and len(asked) == 1     # cached
    assert covers.linked(root, "mame", "sf2")


def test_cover_linked_is_local_only():
    root = tempfile.mkdtemp()
    assert covers.linked(root, "gbc", "akira") is False
    covers.save_custom(root, "gbc", "akira", b"\x89PNG\r\n\x1a\nx")
    assert covers.linked(root, "gbc", "akira") is True


def test_cover_index_matches_on_title_and_tags():
    game = {"key": "sonic-the-hedgehog", "title": "Sonic The Hedgehog", "files": [
        {"path": "Sonic The Hedgehog (USA, Europe).zip", "status": "present", "variants": []}]}
    art = ["Sonic The Hedgehog (Japan)", "Sonic The Hedgehog (USA, Europe, Brazil) (En)",
           "Sonic The Hedgehog 2 (Europe, Brazil) (En)", "Sonic Chaos (Europe, Brazil) (En)"]
    assert covers.best_match(game, art) == "Sonic The Hedgehog (USA, Europe, Brazil) (En)"
    assert covers.best_match(dict(game, title="Sonic Blast"), art) is None
    root, served = tempfile.mkdtemp(), {"Real (Europe).png": b"\x89PNG\r\n\x1a\nreal", "Dup (Europe).png": b"Real (Europe).png"}
    def opener(req, timeout):
        name = req.full_url.rsplit("/", 1)[-1].replace("%20", " ").replace("%28", "(").replace("%29", ")")
        if "git/trees" in req.full_url:
            raise IOError("no index")
        if name in served:
            return _Resp(served[name])
        raise _NotFound()
    dup = {"key": "dup", "title": "Dup", "files": [{"path": "Dup (Europe).bin", "status": "present", "variants": []}]}
    path = covers.fetch(root, "psx", dup, "Sony_-_PlayStation", opener)
    assert path and open(path, "rb").read().endswith(b"real")                  # symlink followed
    lol = {"title": "L.O.L. - Lack of Love", "files": []}
    assert covers.best_match(lol, ["L.O.L. - Lack of Love (Japan)"]) == "L.O.L. - Lack of Love (Japan)"


# -- local library (lab): roms/ only, saves skipped, zips opened --------------

def test_lab_scans_roms_dirs_only_with_zip_headers_and_no_saves():
    import zipfile
    lib, root = tempfile.mkdtemp(), tempfile.mkdtemp()
    rom = md_rom(b"GM 00001009-00", b"SONIC THE HEDGEHOG")
    os.makedirs(os.path.join(lib, "megadrive", "roms"))
    os.makedirs(os.path.join(lib, "megadrive", "bios"))
    os.makedirs(os.path.join(lib, "notasystem"))
    with zipfile.ZipFile(os.path.join(lib, "megadrive", "roms", "sonic.zip"), "w") as z:
        z.writestr("__MACOSX/._x", b"junk")
        z.writestr("Sonic the Hedgehog (USA, Europe).md", rom)
    for rel, data in [("megadrive/roms/Sonic the Hedgehog (USA, Europe).srm", b"save"),
                      ("megadrive/roms/Sonic the Hedgehog (USA, Europe).state1", b"state"),
                      ("megadrive/bios/bios.bin", b"bios"), ("notasystem/x.bin", b"x")]:
        with open(os.path.join(lib, rel), "wb") as f:
            f.write(data)
    cfg = dict(CONFIG, nodeConsoles={"lab": ["*"]}, savePatterns={"megadrive": [".srm"]},
               saveFormats={"stateContains": [".state"]})
    lines = []
    service.sync(root, "*", cfg, None, None, lines.append, NOW, lab_roms=lib)
    files = [f for g in store.load(root, "megadrive")["games"].values() for f in g["files"]]
    assert [f["path"] for f in files] == ["sonic.zip"], lines
    assert files[0]["inner"] == "Sonic the Hedgehog (USA, Europe).md" and files[0]["id"] == "GM 00001009-00"
    assert sorted(os.listdir(root)) == ["favourites.json", "megadrive"]


# -- metadata ----------------------------------------------------------------

DAT_GENRE = """clrmamepro (
\tname "Sega - Mega Drive - Genesis"
)

game (
\tcomment "Sonic The Hedgehog (USA, Europe)"
\tgenre "Platform"
\trom ( crc F9394E97 )
)

game (
\tcomment "Sonic The Hedgehog (Japan, Korea)"
\tgenre "Platform (JP)"
\trom ( crc AFE05EEE )
)

game (
   developer "Toys for Bob"
\tserial "T-36813D-05"
\trom ( name "102 Dalmatians (UK) (Track 1).bin" size 1 crc CDCC8DB8 serial "T-36813D-05" )
)
"""


def test_metadata_parse_and_match():
    genre = metadata.parse_dat(DAT_GENRE, "genre")
    assert [e["value"] for e in genre] == ["Platform", "Platform (JP)"]
    dev = metadata.parse_dat(DAT_GENRE, "developer")
    assert dev == [{"name": "102 Dalmatians (UK)", "value": "Toys for Bob", "serial": "T-36813D-05"}]

    sonic = {"title": "Sonic The Hedgehog", "ids": [], "files": [
        {"path": "Sonic The Hedgehog (USA, Europe) [Knuckles].bin", "status": "present", "variants": [{"kind": "mod", "name": "Knuckles"}]}]}
    assert metadata.lookup(sonic, metadata.index(genre)) == "Platform"            # key + shared tags
    by_id = {"title": "Anything", "ids": ["T36813D05"], "files": []}                 # dashes ignored
    assert metadata.lookup(by_id, metadata.index(dev)) == "Toys for Bob"          # serial wins


def test_metadata_annotate_caches_and_tolerates_missing_files():
    import urllib.error
    root, asked = tempfile.mkdtemp(), []
    def opener(req, timeout):
        asked.append(req.full_url)
        if "/genre/" in req.full_url:
            return _Resp(DAT_GENRE.encode())
        raise urllib.error.HTTPError(req.full_url, 404, "nf", None, None)
    doc = store.empty("megadrive")
    store.merge(doc, "lab", [{"path": "Sonic The Hedgehog (USA, Europe).md", "header": None}], NOW)
    assert metadata.annotate(root, "megadrive", doc, "Sega_-_Mega_Drive_-_Genesis", opener) == 1
    assert doc["games"]["sonic-the-hedgehog"]["meta"] == {"genre": "Platform"}
    assert "Sega%20-%20Mega%20Drive%20-%20Genesis" in asked[0]
    n = len(asked)
    metadata.annotate(root, "megadrive", doc, "Sega_-_Mega_Drive_-_Genesis", opener)
    assert len(asked) == n                                                       # cached, incl. the 404s


def test_sd_cards_on_one_node_never_delete_each_other():
    doc = store.empty("saturn")
    store.merge(doc, "saturn", [{"path": "SAROO/ISO/A/A.cue", "header": None}], NOW, scope="SAROO/")
    store.merge(doc, "saturn", [{"path": "SAROO2/ISO/B/B.cue", "header": None}], NOW, scope="SAROO2/")
    c, _, _ = store.merge(doc, "saturn", [], LATER, scope="SAROO2/")          # SAROO2 emptied
    status = {f["path"]: f["status"] for g in doc["games"].values() for f in g["files"]}
    assert c["deleted"] == 1 and status == {"SAROO/ISO/A/A.cue": "present", "SAROO2/ISO/B/B.cue": "deleted"}


def test_sd_sync_scans_each_card_through_the_hub():
    root, lines, calls = tempfile.mkdtemp(), [], []
    card = tempfile.mkdtemp()
    os.makedirs(os.path.join(card, "ISO", "Wing Arms (Europe)"))
    open(os.path.join(card, "ISO", "Wing Arms (Europe)", "Wing Arms (Europe).cue"), "w").write('FILE "t.bin" BINARY\n')
    def run_ssh(node, argv, stdin=None):
        calls.append((node, argv[2]))
        if argv[2] == "SAROO2":
            return 2, "no card labelled SAROO2 in the hub"
        files = scan.scan_dir(os.path.join(card, argv[3]), None, json.loads(argv[5]))   # what the Pi would return
        return 0, scan.BEGIN + "\n" + json.dumps(files) + "\n" + scan.END
    cfg = dict(CONFIG, nodeConsoles={"saturn": ["saturn"]})
    got = service.sync(root, "saturn", cfg, run_ssh, None, lines.append, NOW,
                       sd_nodes={"saturn": {"labels": ["SAROO", "SAROO2"], "roms_dir": "ISO", "hub": "pi"}})
    assert calls == [("pi", "SAROO"), ("pi", "SAROO2")] and got["merged"] == 1, lines
    assert any("card SAROO2" in l for l in lines)
    files = [f["path"] for g in store.load(root, "saturn")["games"].values() for f in g["files"]]
    assert files == ["SAROO/Wing Arms (Europe)/Wing Arms (Europe).cue"]
    assert [f["card"] for g in store.load(root, "saturn")["games"].values() for f in g["files"]] == ["SAROO"]


def test_label_is_global_names_the_game_and_drives_its_art():
    root = tempfile.mkdtemp()
    doc = store.empty("saturn")
    store.merge(doc, "saturn", [{"path": "SAROO/kof95.bin", "header": None}], NOW)
    os.makedirs(os.path.join(root, "saturn", "covers"))
    store.save(root, doc)
    open(os.path.join(root, "saturn", "covers", "kof95.miss"), "w").close()
    service.set_label(root, "saturn", "kof95", "King of Fighters '95, The (Japan)")
    g = service.system_view(root, "saturn")["games"][0]
    assert (g["key"], g["title"], g["fileTitle"]) == ("kof95", "King of Fighters '95, The (Japan)", "kof95")
    assert g["cover"] is None                                   # the old miss is forgotten
    assert covers.candidates(g)[0] == "King of Fighters '95, The (Japan)"
    art = ["King of Fighters '95, The (Japan) (1M)", "King of Fighters '95, The (Europe)"]
    assert covers.best_match(g, art) in art
    assert store.load_labels(root) == {"saturn": {"kof95": "King of Fighters '95, The (Japan)"}}
    # follows a rekey; empty clears
    labels = store.load_labels(root)
    store.rekey_labels(labels, "saturn", {"kof95": "kof-95"})
    assert labels == {"saturn": {"kof-95": "King of Fighters '95, The (Japan)"}}
    service.set_label(root, "saturn", "kof95", "")
    assert store.load_labels(root) == {} and service.system_view(root, "saturn")["games"][0]["title"] == "kof95"


def test_one_card_feeds_several_systems_by_extension():
    root = tempfile.mkdtemp()
    calls = []
    def run_ssh(node, argv, stdin=None):
        calls.append(json.loads(argv[4]) if argv[4] else None)
        files = [{"path": "01 USA Games (A-M)/Aladdin (USA).bin", "size": 1, "inner": None, "header": None},
                 {"path": "Master Games/Alex Kidd in Miracle World (USA, Europe).sms", "size": 1, "inner": None, "header": None}]
        return 0, "%s\n%s\n%s\n" % (scan.BEGIN, json.dumps(files), scan.END)
    cfg = dict(CONFIG, nodeConsoles={"megadrive": ["megadrive", "mastersystem"]},
               systems={"megadrive": {"header": "megadrive"}, "mastersystem": {"header": "sms", "extensions": [".sms"]}})
    got = service.sync(root, "*", cfg, run_ssh, None, lambda l: None, NOW,
                       sd_nodes={"megadrive": {"labels": ["EDMD"], "roms_dir": ".", "hub": "pi"}})
    assert calls == [{"*": "megadrive", ".sms": "sms"}] and got["merged"] == 2, (calls, got)
    md = [f["path"] for g in store.load(root, "megadrive")["games"].values() for f in g["files"]]
    ms = [f["path"] for g in store.load(root, "mastersystem")["games"].values() for f in g["files"]]
    assert md == ["EDMD/01 USA Games (A-M)/Aladdin (USA).bin"] and ms == ["EDMD/Master Games/Alex Kidd in Miracle World (USA, Europe).sms"]
    # one system's sync leaves the other system's list alone
    store.merge(store.load(root, "mastersystem"), "megadrive", [], NOW)
    service.sync(root, "megadrive", cfg, run_ssh, None, lambda l: None, LATER,
                 sd_nodes={"megadrive": {"labels": ["EDMD"], "roms_dir": ".", "hub": "pi"}})
    assert [f["status"] for g in store.load(root, "mastersystem")["games"].values() for f in g["files"]] == ["present"]


def test_physical_copy_joins_its_rom_and_lists_when_shelf_only():
    root = tempfile.mkdtemp()
    doc = store.empty("saturn")
    store.merge(doc, "batocera", [{"path": "Winter Heat (Japan).chd", "header": {"id": "GS-9177", "title": "WINTER HEAT", "regions": ["Japan"]}}], NOW)
    os.makedirs(os.path.join(root, "saturn"))
    store.save(root, doc)
    with open(os.path.join(root, "saturn", "physical.json"), "w") as f:
        json.dump({"items": [
            {"title": "Winter Heat (Japan)", "id": "GS-9177", "format": "CD", "status": "Complete", "notes": ""},
            {"title": "SimCity 2000 (Japan) (Rev A)", "id": "GS-9027", "format": "CD", "status": "Disc only", "notes": "two-disc case"},
        ]}, f)
    games = {g["key"]: g for g in service.system_view(root, "saturn")["games"]}
    assert set(games) == {"winter-heat", "simcity-2000"}
    assert games["winter-heat"]["nodes"] == ["batocera"] and games["winter-heat"]["physical"][0]["status"] == "Complete"
    sc = games["simcity-2000"]
    assert sc["title"] == "SimCity 2000" and sc["regions"] == ["Japan"] and sc["ids"] == ["GS-9027"] and not sc["files"]
    assert covers.candidates(sc)[0] == "SimCity 2000 (Japan) (Rev A)"
    assert service.physical_only(root) == {"games": [{"system": "saturn", "key": "simcity-2000", "title": "SimCity 2000"}]}


def test_kind_marks_tools_across_digital_and_physical():
    root = tempfile.mkdtemp()
    doc = store.empty("dreamcast")
    store.merge(doc, "batocera", [{"path": "Dreamkey 3.1 (Spain)/Dreamkey 3.1 (Spain).gdi", "header": None}], NOW)
    os.makedirs(os.path.join(root, "dreamcast"))
    store.save(root, doc)
    with open(os.path.join(root, "dreamcast", "physical.json"), "w") as f:
        json.dump({"items": [{"title": "Dreamkey 3.1 (Spain)", "format": "GD-ROM"}, {"title": "Maken X (Europe)"}]}, f)
    with open(os.path.join(root, "kinds.json"), "w") as f:
        json.dump({"dreamcast": {"dreamkey-3-1": "tool"}}, f)
    kinds = {g["key"]: (g["kind"], bool(g["nodes"]), len(g["physical"])) for g in service.system_view(root, "dreamcast")["games"]}
    assert kinds == {"dreamkey-3-1": ("tool", True, 1), "maken-x": ("game", False, 1)}


def test_admin_node_prints_its_command_and_a_posted_list_merges_like_a_scan():
    root, lines = tempfile.mkdtemp(), []
    cfg = dict(CONFIG, nodeConsoles={"ps2": ["ps2"]})
    service.sync(root, "ps2", cfg, fake_ssh, None, lines.append, NOW, admin_nodes={"ps2": "sudo ps2hdd.py sync"})
    assert "ps2: needs admin, run in Terminal: sudo ps2hdd.py sync" in lines, lines

    service.merge_posted(root, "ps2", "ps2", [{"path": "Futurama (USA).iso", "size": 1}, {"path": "Okami (Europe).iso", "size": 2}],
                         cfg, None, lines.append, NOW)
    service.merge_posted(root, "ps2", "ps2", [{"path": "Futurama (USA).iso", "size": 1}], cfg, None, lines.append, LATER)
    status = {f["path"]: f["status"] for g in store.load(root, "ps2")["games"].values() for f in g["files"]}
    assert status == {"Futurama (USA).iso": "present", "Okami (Europe).iso": "deleted"}, status
    game = next(k for k, g in store.load(root, "ps2")["games"].items() if g["title"] == "Okami")
    try:
        service.forget_file(root, "ps2", "futurama", "ps2", "Futurama (USA).iso")
        assert False, "a present copy can't be forgotten"
    except ValueError:
        pass
    service.forget_file(root, "ps2", game, "ps2", "Okami (Europe).iso")
    assert game not in store.load(root, "ps2")["games"]
    try:
        service.merge_posted(root, "megadrive", "ps2", [], cfg, None, lines.append, NOW)
        assert False, "a node may only post systems it hosts"
    except ValueError:
        pass


def test_systems_count_tools_translations_and_mods():
    root = tempfile.mkdtemp()
    doc = store.empty("megadrive")
    store.merge(doc, "batocera", [{"path": "Sonic the Hedgehog (USA, Europe).md", "header": None},
                                  {"path": "Sonic the Hedgehog (Europe) [T-Cat v0.6].md", "header": None},
                                  {"path": "Sonic the Hedgehog (Europe) [T-Cat v0.7].md", "header": None},
                                  {"path": "Sonic the Hedgehog (Europe) [Boss Versus v0.3].md", "header": None},
                                  {"path": "Everdrive Menu.md", "header": None}], NOW)
    os.makedirs(os.path.join(root, "megadrive")); store.save(root, doc)
    with open(os.path.join(root, "kinds.json"), "w") as f:
        json.dump({"megadrive": {"everdrive-menu": "tool"}}, f)
    s = service.systems(root)[0]
    assert (s["games"], s["tools"], s["translations"], s["mods"]) == (2, 1, 1, 1), s


def test_send_replaces_our_own_translation_but_not_a_third_party_one():
    """A cpc translation keeps its catalogue name from build to build while its bytes change, so
    "the target already has it" must NOT skip it. Someone else's release is immutable: still skipped."""
    root = tempfile.mkdtemp()
    doc = store.empty("dreamcast")
    store.merge(doc, "lab", [{"path": "Boku Doraemon (Japan) [T-Ca by cpc v1.0].gdi", "header": None},
                             {"path": "Kunoichi (Japan) [T-En by Someone v1.0].gdi", "header": None}], NOW)
    store.merge(doc, "sd", [{"path": "Boku Doraemon (Japan) [T-Ca by cpc v1.0].gdi", "header": None},
                            {"path": "Kunoichi (Japan) [T-En by Someone v1.0].gdi", "header": None}], NOW)
    os.makedirs(os.path.join(root, "dreamcast"))
    with open(os.path.join(root, "dreamcast", "variants.json"), "w") as fh:
        json.dump({"boku-doraemon/T-Ca": {"author": "cpc"},
                   "kunoichi/T-En": {"author": "Someone"}}, fh)
    store.save(root, doc)

    p = send.plan(root, "dreamcast", "sd", ["lab"], all_missing=True)
    assert [c["name"] for c in p["copies"]] == ["Boku Doraemon (Japan) [T-Ca by cpc v1.0]"], p["copies"]
    assert p["copies"][0]["replace"] is True
    assert [s["game"] for s in p["skipped"]] == ["Kunoichi"], p["skipped"]


def test_sd_strategy_overwrites_a_copy_marked_for_replacement():
    """The card already holds the file; a replace must write over it instead of reporting it there."""
    p = {"copies": [{"game": "a", "name": "Boku Doraemon (Japan) [T-Ca by cpc v1.0]", "replace": True,
                     "source": {"node": "lab", "path": "Boku Doraemon (Japan) [T-Ca by cpc v1.0].bin"}},
                    {"game": "b", "name": "Ecco (Europe)", "source": {"node": "lab", "path": "Ecco (Europe).bin"}}],
         "skipped": []}
    put = []
    card = {"mount": lambda: None, "exists": lambda n: True,        # everything is already there
            "put": lambda src, name: put.append(name), "finish": lambda: []}
    got = send.STRATEGIES["sd"](p, {"target": "gdemu", "card": card, "locate": lambda s: "/roms/" + s["path"],
                                    "system": "dreamcast"})
    assert put == ["Boku Doraemon (Japan) [T-Ca by cpc v1.0].bin"], put
    assert got["count"] == 1 and [s["game"] for s in p["skipped"]] == ["Ecco (Europe)"]
    assert any("replacing" in l for l in got["lines"]), got["lines"]


def test_send_plan_skips_what_the_target_has_and_prefers_lab_sources():
    root = tempfile.mkdtemp()
    doc = store.empty("ps2")
    store.merge(doc, "batocera", [{"path": "Okami (Europe) (En,Fr,De).chd", "header": None},
                                  {"path": "Futurama (USA).iso", "header": None},
                                  {"path": "Kunoichi (Japan).iso", "header": None}], NOW)
    store.merge(doc, "lab", [{"path": "Okami (Europe) (En,Fr,De).7z", "header": None},
                             {"path": "Kunoichi (Japan) [T-En v1.0].7z", "header": None}], NOW)
    store.merge(doc, "ps2", [{"path": "Futurama (USA).iso", "header": None}], NOW)
    os.makedirs(os.path.join(root, "ps2")); store.save(root, doc)

    p = send.plan(root, "ps2", "ps2", ["lab", "batocera"], all_missing=True)
    got = sorted((c["name"], c["source"]["node"]) for c in p["copies"])
    assert got == [("Kunoichi (Japan)", "batocera"), ("Kunoichi (Japan) [T-En v1.0]", "lab"),
                   ("Okami (Europe)", "lab")], got
    assert [s["game"] for s in p["skipped"]] == ["Futurama"]
    picked = send.plan(root, "ps2", "ps2", ["lab", "batocera"], files=[{"node": "batocera", "path": "Okami (Europe) (En,Fr,De).chd"}])
    assert [(c["source"]["node"], c["name"]) for c in picked["copies"]] == [("batocera", "Okami (Europe)")]
    assert send.strategy_for({"PS2_HDD_BYTES": "1"}) == "hdd" and send.strategy_for({}) is None


def test_send_plan_keeps_each_disc_of_a_multi_disc_game_as_its_own_copy():
    root = tempfile.mkdtemp()
    doc = store.empty("saturn")
    discs = ["Policenauts (Japan) (Disc %d) [T-En]/Policenauts (Japan) (Disc %d) [T-En].cue" % (n, n) for n in (1, 2, 3)]
    store.merge(doc, "lab", [{"path": p, "header": None} for p in discs], NOW)
    store.merge(doc, "saturn", [{"path": "SAROO/Policenauts (Disc 1) [T-En]/Policenauts (Disc 1) [T-En].cue", "header": None}], NOW)
    os.makedirs(os.path.join(root, "saturn")); store.save(root, doc)
    p = send.plan(root, "saturn", "saturn", ["lab"], all_missing=True)
    assert sorted(c["name"] for c in p["copies"]) == ["Policenauts (Japan) (Disc 2) [T-En]", "Policenauts (Japan) (Disc 3) [T-En]"], p
    assert names.canonical_name("Policenauts", {"regions": ["Japan"], "tags": ["Disk 2"], "variants": []}) == "Policenauts (Japan) (Disc 2)"


def test_sd_strategy_copies_single_file_roms_and_skips_what_the_card_has():
    p = {"copies": [{"game": "a", "name": "Sonic (USA)", "source": {"node": "lab", "path": "Sonic (USA).zip", "inner": "Sonic (USA).md"}},
                    {"game": "b", "name": "Ecco (Europe)", "source": {"node": "batocera", "path": "Ecco (Europe).md"}},
                    {"game": "c", "name": "Snatcher (USA)", "source": {"node": "lab", "path": "Snatcher (USA).cue"}}],
         "skipped": []}
    put, events = [], []
    card = {"mount": lambda: events.append("mount"), "exists": lambda n: n == "Ecco (Europe).md",
            "put": lambda src, name: put.append((src, name)), "finish": lambda: events.append("finish") or ["rescanned"]}
    ctx = {"target": "megadrive", "card": card, "locate": lambda s: "/roms/" + s["path"], "unpack": True, "system": "megadrive",
           "rom_ext": lambda s: os.path.splitext(s.get("inner") or s["path"])[1]}
    got = send.STRATEGIES["sd"](p, ctx)
    assert put == [("/roms/Sonic (USA).zip", "Sonic (USA).md")], put
    assert got["status"] == "done" and got["count"] == 1 and events == ["mount", "finish"] and "rescanned" in got["lines"]
    assert sorted(s["game"] for s in p["skipped"]) == ["Ecco (Europe)", "Snatcher (USA)"]
    assert send.strategy_for({"SD_LABEL": "EDMD"}) is None and send.strategy_for({"SD_LABEL": "EDMD", "SD_ROMS_DIR": "Mega Drive"}) == "sd"
    nothing = send.STRATEGIES["sd"]({"copies": [], "skipped": []}, ctx)
    assert nothing["status"] == "done" and nothing["count"] == 0 and events == ["mount", "finish"]      # no mount for nothing


def test_send_copies_a_gdi_or_cue_disc_as_its_folder():
    gdi = '3\n1 0 4 2352 track01.bin 0\n2 600 0 2352 track02.raw 0\n3 45000 4 2352 "track 03.bin" 0\n'
    assert send.disc_tracks(gdi, ".gdi") == ["track01.bin", "track02.raw", "track 03.bin"]
    assert send.disc_tracks('FILE "A (Track 1).bin" BINARY\n  TRACK 01 MODE1/2352\nFILE "A (Track 2).bin" BINARY\n', ".cue") == ["A (Track 1).bin", "A (Track 2).bin"]
    p = {"copies": [{"game": "a", "name": "Tokyo Bus Guide (Japan) [Vanilla Build]",
                     "source": {"node": "lab", "path": "Tokyo Bus Guide (Japan) [Vanilla Build]/Tokyo Bus Guide (Japan) [Vanilla Build].gdi"}},
                    {"game": "b", "name": "Shenmue (Japan)", "source": {"node": "lab", "path": "Shenmue (Japan)/Shenmue (Japan).gdi"}},
                    {"game": "c", "name": "Game (USA)", "source": {"node": "lab", "path": "Game (USA).m3u"}}],
         "skipped": []}
    put = []
    card = {"mount": lambda: None, "exists": lambda n: n == "Shenmue (Japan)",
            "put": lambda src, name: put.append((src, name)), "finish": lambda: ["rescanned"]}
    def members(src, ext):
        d = src.rsplit("/", 1)[0]
        return [(src, src.rsplit("/", 1)[1], True)] + [(d + "/" + t, t, False) for t in ["track01.bin", "track02.raw", "track03.bin"]]
    ctx = {"target": "batocera", "card": card, "locate": lambda s: "/roms/" + s["path"], "system": "dreamcast",
           "rom_ext": lambda s: os.path.splitext(s["path"])[1], "members": members}
    got = send.STRATEGIES["batocera"](p, ctx)
    folder = "Tokyo Bus Guide (Japan) [Vanilla Build]"
    assert [n for _, n in put] == [folder + "/" + folder + ".gdi", folder + "/track01.bin", folder + "/track02.raw", folder + "/track03.bin"], put
    assert got["count"] == 1
    assert sorted((s["game"], s["why"]) for s in p["skipped"]) == [("Game (USA)", ".m3u disc images can't be sent yet"),
                                                                   ("Shenmue (Japan)", "already there as Shenmue (Japan)/")]


def test_tools_are_not_missing_covers():
    root = tempfile.mkdtemp()
    doc = store.empty("gamecube")
    store.merge(doc, "batocera", [{"path": "GCTestSuite.iso", "header": None}, {"path": "Ikaruga (Japan).iso", "header": None}], NOW)
    os.makedirs(os.path.join(root, "gamecube")); store.save(root, doc)
    with open(os.path.join(root, "kinds.json"), "w") as f:
        json.dump({"gamecube": {"gctestsuite": "tool"}}, f)
    assert [g["title"] for g in service.missing_covers(root)["games"]] == ["Ikaruga"]


def test_search_finds_games_across_systems_by_folded_title():
    root = tempfile.mkdtemp()
    for s, path in (("megadrive", "Sonic the Hedgehog (USA, Europe).md"), ("gamegear", "Sonic Chaos (Europe).gg"), ("snes", "Pokémon Stadium.sfc")):
        doc = store.empty(s)
        store.merge(doc, "batocera", [{"path": path, "header": None}], NOW)
        os.makedirs(os.path.join(root, s)); store.save(root, doc)
    got = sorted((g["system"], g["title"]) for g in service.search(root, "sonic")["games"])
    assert got == [("gamegear", "Sonic Chaos"), ("megadrive", "Sonic the Hedgehog")], got
    assert [g["title"] for g in service.search(root, "pokemon")["games"]] == ["Pokémon Stadium"]
    assert service.search(root, "  ")["games"] == []


def test_systems_carry_favourite_and_owned_console():
    root = tempfile.mkdtemp()
    for s in ("saturn", "mame"):
        doc = store.empty(s)
        store.merge(doc, "batocera", [{"path": "x.zip", "header": None}], NOW)
        os.makedirs(os.path.join(root, s)); store.save(root, doc)
    store.save_favourites(root, {"games": {}, "imported": {}})
    with open(os.path.join(root, "hardware.json"), "w") as f:
        json.dump({"consoles": {"saturn": {"status": "", "notes": ""}}}, f)
    service.set_system_favourite(root, "mame", True)
    got = {s["system"]: (s["favourite"], s["owned"]) for s in service.systems(root)}
    assert got == {"saturn": (False, True), "mame": (True, False)}
    service.set_system_favourite(root, "mame", False)
    assert store.load_favourites(root)["systems"] == []


def test_cover_falls_back_to_another_systems_art():
    root = tempfile.mkdtemp()
    game = {"key": "virtua-tennis", "title": "Virtua Tennis", "files": [], "physical": [{"title": "Virtua Tennis"}]}
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    class R:
        def __init__(self, data): self.data = data
        def read(self): return self.data
        def __enter__(self): return self
        def __exit__(self, *a): return False
    def opener(req, timeout=None):
        url = req.full_url
        if "git/trees" in url:
            names_ = ["Virtua Tennis (Europe)"] if "Dreamcast" in url else ["Other Game (Japan)"]
            return R(json.dumps({"tree": [{"path": "Named_Boxarts/%s.png" % n} for n in names_]}).encode())
        if "Dreamcast" in url and "Virtua%20Tennis" in url:
            return R(png)
        from urllib.error import HTTPError
        raise HTTPError(url, 404, "nf", None, None)
    path = covers.fetch(root, "naomi", game, ["Sega_-_Naomi", "Sega_-_Dreamcast"], opener)
    assert path and path.endswith("naomi/covers/virtua-tennis.png")
    assert sorted(os.listdir(os.path.join(root, "naomi", "covers"))) == ["_index-Sega_-_Dreamcast.json", "_index.json", "virtua-tennis.png"]
    # nothing anywhere -> one clean miss
    assert covers.fetch(root, "naomi", dict(game, key="nope", title="Nope", physical=[]), ["Sega_-_Naomi", "Sega_-_Dreamcast"], opener) is None
    assert covers.cached(root, "naomi", "nope") == "miss"


def test_delete_on_a_card_strips_the_label_and_takes_the_disc_folder():
    """A Saturn copy is stored as "SAROO/<game>/<game>.cue" while the write base already points
    inside the card. Keeping the label aimed rm -rf at a path that is not there, which exits 0:
    the delete claimed success, the file stayed on the card, the next scan brought it back."""
    game = "SAROO/Akumajou Dracula X - Gekka no Yasoukyoku (Japan) (2M)"
    peers = [{"path": game + "/Akumajou Dracula X - Gekka no Yasoukyoku (Japan) (2M).cue", "card": "SAROO"},
             {"path": "SAROO/Panzer Dragoon (USA) (5S)/Panzer Dragoon (USA) (5S).cue", "card": "SAROO"}]
    # the disc is a folder of tracks: remove the folder, not just the descriptor
    assert send.card_target(peers[0]["path"], "SAROO", peers) == \
        "Akumajou Dracula X - Gekka no Yasoukyoku (Japan) (2M)"
    # a file sitting loose at the card's root keeps its own name
    assert send.card_target("SAROO/kof95.bin", "SAROO", peers) == "kof95.bin"


def test_delete_keeps_a_folder_another_copy_still_lives_in():
    """Two games in one folder (a card that groups them): only the file goes, never the folder."""
    peers = [{"path": "EDSMS/ROM A-Z/Alex Kidd.sms", "card": "EDSMS"},
             {"path": "EDSMS/ROM A-Z/Wonder Boy.sms", "card": "EDSMS"}]
    assert send.card_target(peers[0]["path"], "EDSMS", peers) == "ROM A-Z/Alex Kidd.sms"


def test_delete_ignores_copies_on_the_other_card():
    """SD_LABEL=SAROO,SAROO2: a namesake folder on the second card must not save the first's."""
    peers = [{"path": "SAROO/Bug! (USA)/Bug! (USA).cue", "card": "SAROO"},
             {"path": "SAROO2/Bug! (USA)/Bug! (USA).cue", "card": "SAROO2"}]
    assert send.card_target(peers[0]["path"], "SAROO", peers) == "Bug! (USA)"


def test_delete_on_a_node_without_cards_leaves_the_path_alone():
    """Batocera has no label in front: the path is already relative to its ROM folder."""
    peers = [{"path": "Sonic the Hedgehog (Europe).md", "card": ""}]
    assert send.card_target(peers[0]["path"], "", peers) == "Sonic the Hedgehog (Europe).md"
    # a disc takes its OWN folder, never the system folder around it
    assert send.card_target("psx/Tomb Raider (Europe)/disc.cue", "", peers) == "psx/Tomb Raider (Europe)"


def test_delete_of_a_rom_in_a_kind_folder_takes_only_the_file():
    """Deleting the one tool in Mega Drive/Tools removed Tools/ itself: a single-file ROM is
    never a folder, even when it is the only copy in there."""
    peers = [{"path": "EDMD/Tools/Justifier Test (Japan, USA, Europe).bin", "card": "EDMD"},
             {"path": "EDMD/0-D/Columns (World).md", "card": "EDMD"}]
    assert send.card_target(peers[0]["path"], "EDMD", peers) == "Tools/Justifier Test (Japan, USA, Europe).bin"
    # a disc deep in a range folder: its own folder only, not the range
    peers = [{"path": "SAROO/A-C/Bug! (USA)/Bug! (USA).cue", "card": "SAROO"}]
    assert send.card_target(peers[0]["path"], "SAROO", peers) == "A-C/Bug! (USA)"



def test_card_letter_ranges_put_a_game_in_its_folder():
    """677 ROMs in one folder is past what the EverDrive-MD OS indexes (~200): the browser
    garbles and sorts at random. Games go in letter-range folders instead."""
    ranges = ["0-D", "E-H", "I-L", "M-P", "Q-T", "U-Z"]
    assert send.pick_range("Sonic The Hedgehog (Japan, USA, Europe)", ranges) == "Q-T"
    assert send.pick_range("Aladdin (Europe)", ranges) == "0-D"
    assert send.pick_range("688 Attack Sub (USA, Europe)", ranges) == "0-D"   # digits ride the first
    assert send.pick_range("Zero Tolerance (USA, Europe)", ranges) == "U-Z"
    assert send.pick_range("Mega Bomberman (Japan, USA, Europe)", ranges) == "M-P"
    assert send.pick_range("anything", []) == ""                                # no ranges: flat, as before


def test_a_mod_is_named_after_the_mod_inside_its_game_folder():
    """On the card our slugs sorted away from everyone else's Title Case names. Inside
    Mods/<game>/ the game is already said, so the name carries only the mod."""
    s1 = {"title": "Sonic The Hedgehog", "name": "Sonic The Hedgehog (Japan, USA, Europe)"}
    # a flat Mods/ folder: the game leads, so every mod of a game sits together, and the
    # mod's own name is written exactly as the file says it (no re-wording)
    assert send.variant_file_name(dict(s1, variant={"name": "Infinite Jump", "author": "cpc", "version": "1.0"})) \
        == "Sonic The Hedgehog [Infinite Jump by cpc v1.0]"
    assert send.variant_file_name(dict(s1, variant={"name": "Chao Walker"})) == "Sonic The Hedgehog [Chao Walker]"
    # a hack distributed under a bare name repeats its game: only a WHOLE-title prefix comes off
    assert send.variant_file_name({"title": "Streets of Rage 2",
                                   "variant": {"name": "Streets of Rage 2 - Looney Tunes Edition"}}) \
        == "Streets of Rage 2 [Looney Tunes Edition]"
    # ... and never word by word: "Super Mario 46" is not "46" under Super Mario 64
    assert send.variant_file_name({"title": "Super Mario 64", "variant": {"name": "Super Mario 46"}}) \
        == "Super Mario 64 [Super Mario 46]"
    # someone else's casing and wording are theirs to keep
    assert send.variant_file_name({"title": "Shining Force II",
                                   "variant": {"name": "Shining Force II - War of the Gods"}}) \
        == "Shining Force II [War of the Gods]"
    assert send.variant_file_name({"title": "Michael Jackson's Moonwalker",
                                   "variant": {"name": "Michael-Jackson-Moonwalker-Thriller-Hack"}}) \
        == "Michael Jackson's Moonwalker [Michael-Jackson-Moonwalker-Thriller-Hack]"
    # in a per-game folder the game is already said
    assert send.variant_file_name(dict(s1, variant={"name": "Chao Walker"}), True) == "[Chao Walker]"
    assert send.variant_file_name(dict(s1, variant={"name": "Chao Walker"})) == "Sonic The Hedgehog [Chao Walker]"
    assert send.variant_file_name(dict(s1, variant={})) is None          # not a mod: keep the game name


def test_a_mods_card_name_reads_back_as_that_mod():
    """The brackets are not decoration: a sync reads the copy back through names.parse, and
    "Sonic The Hedgehog - Chao Walker.bin" would come back as a GAME of that name."""
    n = send.variant_file_name({"title": "Sonic The Hedgehog",
                                "variant": {"name": "Infinite Jump", "author": "CPC", "version": "1.0"}})
    back = names.parse(n + ".bin")
    assert back["title"] == "Sonic The Hedgehog"
    assert [(v["kind"], v["name"], v["version"], v.get("author")) for v in back["variants"]] \
        == [("mod", "Infinite Jump", "1.0", "CPC")]


def test_a_moved_copy_is_the_same_copy_not_a_deletion():
    """Reorganising a card moves every file. Without this, one sync leaves a deleted ghost
    beside each game's new record -- 675 of them on the Mega Drive card."""
    doc = store.empty("megadrive")
    flat = [{"path": "EDMD/Mega Drive/Sonic The Hedgehog (Japan, USA, Europe).md", "header": None,
             "card": "EDMD"},
            {"path": "EDMD/Mega Drive/Sonic The Hedgehog (Japan, USA, Europe) [Chao Walker].md",
             "header": None, "card": "EDMD"}]
    store.merge(doc, "megadrive", flat, NOW)
    nested = [{"path": "EDMD/Mega Drive/Q-T/Sonic The Hedgehog (Japan, USA, Europe).md", "header": None,
               "card": "EDMD"},
              {"path": "EDMD/Mega Drive/Mods/Sonic The Hedgehog [Chao Walker].md", "header": None,
               "card": "EDMD"}]
    counts, _w, _r = store.merge(doc, "megadrive", nested, NOW)
    files = [f for g in doc["games"].values() for f in g["files"]]
    assert counts["moved"] == 2, counts
    assert counts["deleted"] == 0, counts
    assert not [f for f in files if f["status"] == "deleted"], [f["path"] for f in files]
    assert sorted(f["path"] for f in files) == sorted(i["path"] for i in nested)


def test_our_own_build_keeps_its_name_from_the_lab_to_the_card():
    """homebrew names a build "<game> [<mod> by cpc v<version>]"; the card copy must read the
    same, because "by cpc" is what tells the next send this copy is ours and a rebuild
    REPLACES it. Dropping the author made every rebuild skip as "already there"."""
    lab = "Sonic The Hedgehog [Infinite Jump by cpc v1.0].bin"
    p = names.parse(lab)
    card = send.variant_file_name({"title": p["title"], "variant": p["variants"][0]}) + ".bin"
    assert card == lab, card
    assert send._ours({"variants": names.parse(card)["variants"]}) is True


def test_kind_sub_fills_the_game_and_range_tokens():
    """SD_SEND_DIRS carries the layout: mod:Mega Drive/Mods/<game>, megadrive:Mega Drive/<range>."""
    c = {"title": "Sonic & Knuckles", "name": "Sonic & Knuckles (Japan, USA, Europe)"}
    assert send.kind_sub("Mods/<game>", c) == "Mods/Sonic & Knuckles"
    assert send.kind_sub("<range>", c, ["0-D", "E-H", "I-L", "M-P", "Q-T", "U-Z"]) == "Q-T"
    assert send.kind_sub("Tools", c) == "Tools"                          # no token: unchanged
    # a path character in a title can never become a folder of its own
    assert send.kind_sub("Mods/<game>", {"title": "Ecco: Tides/Time"}) == "Mods/Ecco- Tides-Time"


def test_send_writes_a_mod_into_its_game_folder_under_its_own_name():
    put = []
    card = {"mount": lambda: None, "exists": lambda n: False,
            "put": lambda src, name: put.append(name), "finish": lambda: []}
    p = {"copies": [{"game": "sonic-the-hedgehog", "name": "Sonic The Hedgehog (Japan, USA, Europe)",
                     "kind": "mod", "title": "Sonic The Hedgehog",
                     "variant": {"name": "Infinite Jump", "author": "cpc", "version": "1.0"},
                     "source": {"node": "lab", "path": "Sonic The Hedgehog [Infinite Jump by cpc v1.0].bin"}},
                    {"game": "aladdin", "name": "Aladdin (Europe)", "kind": "game",
                     "title": "Aladdin", "source": {"node": "lab", "path": "Aladdin (Europe).md"}}],
         "skipped": []}
    send._files(p, {"target": "megadrive", "system": "megadrive", "card": card,
                    "locate": lambda src: "/lab/" + src["path"], "emit": None, "unpack": True,
                    "rom_ext": lambda src: "." + src["path"].rsplit(".", 1)[-1],
                    "ranges": ["0-D", "E-H", "I-L", "M-P", "Q-T", "U-Z"],
                    "kind_dirs": {"mod": "Mods", "game": "<range>"}})
    assert put == ["Mods/Sonic The Hedgehog [Infinite Jump by cpc v1.0].bin", "0-D/Aladdin (Europe).md"], put



def test_nintendo_drive_gets_one_folder_per_gamecube_game_and_skips_what_it_cannot_read():
    put = []
    card = {"mount": lambda: None, "exists": lambda n: False,
            "put": lambda src, name: put.append(name), "finish": lambda: []}
    def copy(name, path, kind="game"):
        return {"game": name, "name": name, "kind": kind, "title": name, "source": {"node": "batocera", "path": path}}
    rvz = []
    card["put_rvz"] = lambda src, name: rvz.append(name)
    p = {"copies": [copy("Donkey Konga 3", "a.iso"), copy("Shadow the Hedgehog", "b.ciso"),
                    copy("Luigi", "c.rvz"), copy("Mario", "d.gcm"), copy("Zelda", "e.7z")], "skipped": []}
    send._files(p, {"target": "wii", "system": "gamecube", "card": card, "layout": "nintendo",
                    "locate": lambda src: "/x/" + src["path"], "emit": None, "unpack": True,
                    "rom_ext": lambda src: "." + src["path"].rsplit(".", 1)[-1], "kind_dirs": {}})
    assert put == ["Donkey Konga 3/game.iso", "Shadow the Hedgehog/game.cso", "Mario/game.iso"], put
    assert rvz == ["Luigi/game.iso"], rvz            # an .rvz is converted on the way to the same layout
    assert [s["game"] for s in p["skipped"]] == ["Zelda"], p["skipped"]
    # Wii: an ISO is written as wbfs/<Title> [ID6]/<ID6>.wbfs, the ID read from the disc header
    put[:] = []
    wbfs = []
    card["put_wbfs"] = lambda src, name, rvz, replace: wbfs.append(name)
    w = {"copies": [copy("Super Mario Galaxy", "e.iso"), copy("Not A Disc", "f.iso"), copy("Packed", "g.rvz"),
                    copy("Odd", "h.wad")], "skipped": []}
    ids = {"/x/e.iso": b"RMGP01", "/x/f.iso": b"\x00\x00\x00\x00\x00\x00"}
    send._files(w, {"target": "wii", "system": "wii", "card": card, "layout": "nintendo",
                    "locate": lambda src: "/x/" + src["path"], "emit": None, "unpack": True,
                    "read_src": lambda src, off, n: ids.get(src, b""),
                    "rom_ext": lambda src: "." + src["path"].rsplit(".", 1)[-1], "kind_dirs": {}})
    # an .rvz only has its ID once converted, so its name carries the token for the strategy to fill in
    assert wbfs == ["Super Mario Galaxy [RMGP01]/RMGP01.wbfs", "Packed [@ID@]/@ID@.wbfs"] and put == [], (wbfs, put)
    assert sorted(s["game"] for s in w["skipped"]) == ["Not A Disc", "Odd"], w["skipped"]


def test_a_default_header_serial_identifies_nothing():
    """SGDK leaves "SAMPLE PROGRAM" / "GM 00000000-00" in a header nobody filled in, so every
    build that keeps the default claims the same ID. Four homebrew games here carry it, and our
    own Justifier Test tool was filed as a variant of the first of them."""
    doc = store.empty("megadrive")
    store.merge(doc, "lab", [
        {"path": "Cosmic Spacehead (Europe).md", "header": {"id": "GM 00000000-00", "title": "SAMPLE PROGRAM", "regions": []}},
        {"path": "Justifier Test.bin", "header": {"id": "GM 00000000-00", "title": "SAMPLE PROGRAM", "regions": []}},
        {"path": "Tanzer (World).md", "header": {"id": "GM 00000000-00", "title": "SAMPLE PROGRAM", "regions": []}},
    ], NOW)
    assert sorted(doc["games"]) == ["cosmic-spacehead", "justifier-test", "tanzer"], sorted(doc["games"])
    assert not [i for g in doc["games"].values() for f in g["files"] for i in (f["id"] or "")]
    # a real serial still groups a hack with its base game
    doc = store.empty("megadrive")
    store.merge(doc, "lab", [
        {"path": "Sonic The Hedgehog (USA, Europe).md", "header": {"id": "GM 00001009-00", "title": "SONIC", "regions": []}},
        {"path": "Crazy Sonic.zip", "header": {"id": "GM 00001009-00", "title": "SONIC", "regions": []}},
    ], NOW)
    assert sorted(doc["games"]) == ["sonic-the-hedgehog"], sorted(doc["games"])


def _ipbin(serial=b"IND-470594", periph=b"E000F10", area=b"JUE     ", device=b"0000 CD-ROM1/1  "):
    ip = bytearray(b" " * 0x100)
    ip[0:16] = b"SEGA SEGAKATANA "
    ip[0x20:0x30] = device
    ip[0x30:0x38] = area
    ip[0x38:0x38 + len(periph)] = periph
    ip[0x40:0x40 + len(serial)] = serial
    ip[0x4A:0x50] = b"V1.000"
    ip[0x50:0x58] = b"20260928"
    ip[0x80:0x80 + 9] = b"MARIO  46"
    return bytes(ip)


def test_gdemu_ipbin_fields_follow_card_manager():
    """vga = 6th peripherals char, product = serial without dashes up to a space, disc 1/1."""
    f = send.ipbin_fields(_ipbin())
    assert (f["vga"], f["product"], f["serial"], f["disc"], f["region"]) == ("1", "IND470594", "IND-470594", "1/1", "JUE"), f
    f = send.ipbin_fields(_ipbin(serial=b"T23001D 50", periph=b"E000F00", device=b"0000 GD-ROM2/3  "))
    assert (f["vga"], f["product"], f["disc"]) == ("0", "T23001D", "2/3"), f


def test_gdemu_ipbin_fields_never_carry_a_nul():
    """A NUL in a field (DreamShell pads its serial with one) ended OPENMENU.INI for openMenu: the
    entries after it were not in the menu."""
    f = send.ipbin_fields(_ipbin(serial=b"DS-404REL\x00"))
    assert (f["serial"], f["product"]) == ("DS-404REL", "DS404REL"), f
    assert "\x00" not in send.openmenu_ini({10: f})


def test_gdemu_repair_clears_half_written_slots_and_closes_the_gaps():
    """A send that died after its tracks leaves a slot with no disc.*; the next send went one
    higher. Repair deletes it and renumbers the rest down, 01 (openMenu) staying put."""
    files = ["01/disc.gdi", "01/track05.iso", "02/disc.gdi", "03/disc.cdi", "04/disc.gdi",
             "05/disc.gdi", "05/._disc.gdi", "06/track01.bin", "06/track03.bin",
             "07/disc.gdi", "07/track03.bin", "GDEMU.ini"]
    assert send.gdemu_repair_plan(files) == {"clear": [6], "moves": [(7, 6)]}
    # a macOS ._ shadow file is not a descriptor
    assert send.gdemu_repair_plan(["01/disc.gdi", "02/._disc.gdi", "03/disc.cdi"]) == \
        {"clear": [2], "moves": [(3, 2)]}
    # an existing gap closes too, and a healthy card needs nothing
    assert send.gdemu_repair_plan(["01/disc.gdi", "03/disc.gdi", "05/disc.cdi"]) == \
        {"clear": [], "moves": [(3, 2), (5, 3)]}
    assert send.gdemu_repair_plan(["01/disc.gdi", "02/disc.gdi"]) == {"clear": [], "moves": []}


def test_gdemu_same_copy_is_told_by_its_name_never_by_its_serial():
    """A mod carries the original's product number, so the serial cannot tell copies apart: the text name does, or Pluto's
    reading of it (base game, mod name, author), so a new version of a mod replaces the old one."""
    same = send.gdemu_same_copy
    assert same("Crazy Taxi (Europe) [Decomp by cpc]", "crazy taxi (europe) [decomp by cpc]")
    assert same("Crazy Taxi (Europe) [Walking Tour by cpc v2]", "Crazy Taxi (Europe) [Walking Tour by cpc v1]")
    assert not same("Crazy Taxi (Europe) [Decomp by cpc]", "Crazy Taxi (Europe) [Walking Tour by cpc]")
    assert not same("Crazy Taxi (Europe) [Decomp by cpc]", "Crazy Taxi (Europe)")              # the original is another copy
    assert not same("Crazy Taxi (Europe)", "Crazy Taxi (USA)")                                 # originals: exact text only
    assert not same("Virtua Tennis (USA)", "")


def test_gdemu_replace_leaves_alone_only_the_tracks_that_hash_the_same_whole():
    """A track on the card with the new file's size and whole-file md5 is not sent again; a different
    one, one of another size, one the card cannot hash, a source off this machine, or a card with no
    md5 word is written whole like any other. Nothing is ever patched in place."""
    import hashlib
    with tempfile.TemporaryDirectory() as tmp:
        def make(name, data):
            p = os.path.join(tmp, name)
            with open(p, "wb") as f:
                f.write(data)
            return p
        same, changed, longer = make("a.bin", b"same" * 100), make("b.bin", b"new!" * 100), make("c.bin", b"long" * 100)
        on_card = {"02/track01.bin": b"same" * 100, "02/track02.bin": b"old!" * 100, "02/track03.bin": b"lon" * 100}
        asked = []

        def md5(name, size):
            asked.append(name)
            data = on_card[name]
            return hashlib.md5(data).hexdigest() if len(data) == size else None
        card = {"md5": md5}
        wanted = [(same, "02/track01.bin"), (changed, "02/track02.bin"), (longer, "02/track03.bin"),
                  ("lab:/roms/d.bin", "02/track04.bin"), (same, "02/track05.bin")]
        have = {"02/track01.bin", "02/track02.bin", "02/track03.bin", "02/track04.bin"}   # 05 is not on the card
        said = []
        assert send._gdemu_unchanged(card, have, wanted, said.append) == {"02/track01.bin"}
        assert asked == ["02/track01.bin", "02/track02.bin", "02/track03.bin"]     # no read of what cannot match
        assert len(said) == 1 and "track01.bin" in said[0]
        assert send._gdemu_unchanged({}, have, wanted, said.append) == set()      # a card that cannot hash sends everything


def test_gdemu_repair_drops_the_slots_it_is_given_and_closes_the_gaps():
    """A delete (or a send that replaced a copy) drops whole slots; the rest move down, 01 never goes."""
    files = ["01/disc.gdi", "02/disc.gdi", "03/disc.gdi", "04/disc.gdi", "05/disc.gdi"]
    assert send.gdemu_repair_plan(files, drop=[3]) == {"clear": [3], "moves": [(4, 3), (5, 4)]}
    assert send.gdemu_repair_plan(files, drop=[3, 4]) == {"clear": [3, 4], "moves": [(5, 3)]}
    assert send.gdemu_repair_plan(files, drop=[1]) == {"clear": [], "moves": []}


def test_gdemu_openmenu_ini_round_trips_card_managers_layout():
    text = ("[OPENMENU]\nnum_items=2\n\n[ITEMS]\n"
            "01.name=openMenu\n01.disc=1/1\n01.vga=1\n01.region=JUE\n01.version=V0.1.0\n01.date=20210609\n01.product=NEODC_1\n\n"
            "02.name=Cannon Spike\n02.disc=1/1\n02.vga=1\n02.region=U\n02.version=V1.001\n02.date=20000710\n02.product=T1215N\n\n")
    assert send.openmenu_ini(send.parse_openmenu_ini(text)) == text


def _menu_card(files):
    """A GDEMU card holding only slot 01, in memory: its track03.bin is a small ISO9660 image at
    LBA 45000 (the PVD at +16, the root directory at +20, then each of `files` (name, bytes) in
    order, a sector apart from the next). -> the card's words the list writer uses, and its files."""
    hd, sect = 45000, lambda n: (n + 2047) // 2048
    recs, lba, body = [], hd + 21, b""
    for name, data in files:
        ident = (name + ";1").encode("ascii")
        rec = bytearray(33 + len(ident) + (33 + len(ident)) % 2)
        rec[0] = len(rec)
        rec[2:6], rec[6:10] = lba.to_bytes(4, "little"), lba.to_bytes(4, "big")
        rec[10:14], rec[14:18] = len(data).to_bytes(4, "little"), len(data).to_bytes(4, "big")
        rec[32] = len(ident)
        rec[33:33 + len(ident)] = ident
        recs.append(bytes(rec))
        body += data + bytes(-len(data) % 2048)
        lba += sect(len(data))
    root = b"".join(recs)
    pvd = bytearray(2048)
    pvd[1:6] = b"CD001"
    pvd[156 + 2:156 + 6] = (hd + 20).to_bytes(4, "little")
    pvd[156 + 10:156 + 14] = len(root).to_bytes(4, "little")
    track = bytearray(bytes(16 * 2048) + bytes(pvd) + bytes(3 * 2048) + root + bytes(2048 - len(root)) + body)
    disk = {"01/disc.gdi": bytearray(b"3\n1 0 4 2352 track01.bin 0\n2 756 0 2352 track02.raw 0\n3 45000 4 2048 track03.bin 0\n"),
            "01/track03.bin": track}

    def patch(name, offset, data):
        f = disk[name]
        if offset + len(data) > len(f):
            f.extend(bytes(offset + len(data) - len(f)))
        f[offset:offset + len(data)] = data
    card = {"read": lambda name, offset, length: bytes(disk[name][offset:offset + length]), "patch": patch}
    return card, disk


def _menu_loc(card, disk):
    return send.menu_ini_location(disk["01/disc.gdi"].decode("ascii"), lambda f, o, n: card["read"]("01/" + f, o, n))


def _menu_list(card, disk):
    """The list openMenu would read: OPENMENU.INI by its directory record, as the disc says now."""
    loc = _menu_loc(card, disk)
    return card["read"]("01/" + loc["file"], loc["offset"], loc["length"])


def test_gdemu_menu_list_that_fits_is_written_in_place():
    card, disk = _menu_card([("OPENMENU.INI", b"old list\n"), ("1ST_READ.BIN", b"B" * 5000)])
    loc = _menu_loc(card, disk)
    assert (loc["room"], loc["last"]) == (2048, False), loc
    size = len(disk["01/track03.bin"])
    send.write_openmenu_ini(card, loc, b"n" * 2048)                      # exactly its room
    assert _menu_list(card, disk) == b"n" * 2048
    assert _menu_loc(card, disk)["offset"] == loc["offset"] and len(disk["01/track03.bin"]) == size
    send.write_openmenu_ini(card, _menu_loc(card, disk), b"short\n")     # shorter: the old bytes are zeroed
    assert _menu_list(card, disk) == b"short\n"
    assert card["read"]("01/track03.bin", loc["offset"] + 6, 2042) == bytes(2042)


def test_gdemu_menu_list_that_outgrew_its_room_moves_past_the_last_file():
    """16 games made a 2131-byte list and the menu disc had one 2048-byte sector for it: the send used
    to stop and point at GDMENUCardManager. The list moves to the first sector after every file,
    the file after it is not touched, and the directory record follows."""
    boot = bytes(range(256)) * 20
    card, disk = _menu_card([("OPENMENU.INI", b"old list\n"), ("1ST_READ.BIN", boot)])
    loc = _menu_loc(card, disk)
    ini = b"x" * 2131
    send.write_openmenu_ini(card, loc, ini)
    now = _menu_loc(card, disk)
    assert _menu_list(card, disk) == ini
    assert now["offset"] == loc["end"][1] and now["length"] == 2131 and now["last"], now
    assert len(disk["01/track03.bin"]) == now["offset"] + 4096           # whole sectors
    rec = card["read"]("01/track03.bin", now["record"][1], 18)
    assert rec[2:6] == loc["end"][2].to_bytes(4, "little") and rec[6:10] == loc["end"][2].to_bytes(4, "big")
    assert rec[10:14] == (2131).to_bytes(4, "little") and rec[14:18] == (2131).to_bytes(4, "big")
    assert card["read"]("01/track03.bin", 22 * 2048, len(boot)) == boot   # 1ST_READ.BIN as it was


def test_gdemu_menu_list_that_is_the_last_file_grows_where_it_is():
    """Once moved, the list is the last file: the next send that needs more room makes it longer in
    place instead of leaving another copy behind it."""
    card, disk = _menu_card([("1ST_READ.BIN", b"B" * 5000), ("OPENMENU.INI", b"old list\n")])
    loc = _menu_loc(card, disk)
    assert loc["last"] and loc["room"] == 2048, loc
    ini = b"y" * 6000
    send.write_openmenu_ini(card, loc, ini)
    now = _menu_loc(card, disk)
    assert _menu_list(card, disk) == ini and now["offset"] == loc["offset"] and now["room"] == 6144, now
    assert card["read"]("01/track03.bin", 21 * 2048, 5000) == b"B" * 5000


def test_gdemu_menu_list_that_reads_back_wrong_is_an_error():
    card, disk = _menu_card([("OPENMENU.INI", b"old list\n"), ("1ST_READ.BIN", b"B" * 100)])
    loc = _menu_loc(card, disk)
    card["patch"] = lambda name, offset, data: None                      # a card that takes the write and keeps nothing
    try:
        send.write_openmenu_ini(card, loc, b"z" * 3000)
    except send.NotAvailable as exc:
        assert "did not read back" in str(exc)
    else:
        raise AssertionError("a list that did not reach the card must fail the send")


def test_gdemu_gdi_renames_tracks_and_drops_quotes():
    gdi = '3\r\n1 0 4 2352 "My Game (Track 1).bin" 0\r\n2 600 0 2352 "My Game (Track 2).raw" 0\r\n3 45000 4 2352 "My Game (Track 3).bin" 0\r\n'
    text, rename = send.gdemu_gdi(gdi, send.disc_tracks(gdi, ".gdi"))
    assert text.splitlines() == ["3", "1 0 4 2352 track01.bin 0", "2 600 0 2352 track02.raw 0", "3 45000 4 2352 track03.bin 0"], text
    assert rename["My Game (Track 3).bin"] == "track03.bin"
    assert send.gdi_ipbin_track(gdi) == ("My Game (Track 3).bin", 2352)


def test_a_verified_dump_flag_is_not_a_mod():
    """[!] is the GoodTools/TOSEC "verified good dump" flag, not a change to the game: Sonic
    Adventure's only copy used to show as a mod named "!". Any other bracket still is one."""
    p = names.parse("Sonic Adventure v1.003 (1999)(Sega)(PAL)(M5)[!].zip")
    assert p["variants"] == [], p["variants"]
    assert p["title"].startswith("Sonic Adventure"), p["title"]
    # next to a real mod, only the real mod counts
    p = names.parse("Sonic The Hedgehog (USA, Europe) [!] [Chao Walker].bin")
    assert [v["name"] for v in p["variants"]] == ["Chao Walker"], p["variants"]
    # the other GoodTools flags are not touched here
    assert [v["name"] for v in names.parse("Game (USA) [b1].bin")["variants"]] == ["b1"]
if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print("%d tests passed" % len(tests))


