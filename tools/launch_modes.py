#!/usr/bin/env python3
"""Modded launch modes for OpenSmash Launcher:
  - no-hdr:      enabled non-HDR mods only (HDR and its stage plugins stay off)
  - hdr-offline: HDR + all enabled mods (with HDR conflict backups applied)
  - hdr-online:  HDR + user-selected online mods/plugins (saved in config/hdr_online_selection.json;
                 HDR conflict files are restored for any overriding mod left unticked)

All modes leave mods/mods.json untouched so the Mods tab keeps the user's full mod list.
"""
import filecmp
import hashlib
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import arc_workspace
import csk
import hdr
import hdr_queue
import mods
import skyline
import std_plugins

HDR_MODS = ("hdr", "hdr-assets", "hdr-stages", "hdr-motion")
CORE_HDR_PLUGINS = {
    "libarcropolis.nro",
    "libnro_hook.nro",
    "libsmashline_plugin.nro",
    "libstage_alts.nro",
    "libstage_config.nro",
}
CORE_HDR_MODULES = ("arcropolis", "nro_hook", "smashline", "stage_alts", "stage_config")
HDR_STAGE_MODULES = {"stage_alts", "stage_config"}

PLUGIN_INFO = {
    "libone_slot_eff.nro": ("one_slot_eff", "per-costume effects for one-slot skins (visual)", False),
    "libparam_config.nro": ("param_config", "fighter param edits used by moveset mods (GAMEPLAY)", True),
    "libthe_csk_collection.nro": ("the_csk_collection", "CSS/music/stage-list support for added slots and custom stages", False),
}
GAMEPLAY_TAGS = ("PLUGIN", "ANIM", "PARAM", "STAGE", "ADDED-SLOTS")
SUTE = "[SUTE] Smash Ultimate Tracklist Expansion"


def selection_path(root):
    return os.path.join(root, "config", "hdr_online_selection.json")


def profile_path(root):
    return os.path.join(root, "build", "launch_mod_profile.txt")


def load_selection(root):
    try:
        with open(selection_path(root), encoding="utf-8") as f:
            data = json.load(f)
        return {
            "mods": set(data.get("mods", [])),
            "plugins": set(data.get("plugins", [])),
            "client_cosmetics": bool(data.get("client_cosmetics", True)),
        }
    except (OSError, ValueError):
        return {"mods": set(), "plugins": set(), "client_cosmetics": True}


def save_selection(root, chosen_mods, chosen_plugins, visible_mods=None, visible_plugins=None, client_cosmetics=None):
    preset = load_selection(root)
    chosen_mods = set(chosen_mods)
    chosen_plugins = set(chosen_plugins)
    if visible_mods is not None:
        kept_mods = (preset["mods"] - set(visible_mods)) | chosen_mods
    else:
        kept_mods = chosen_mods
    if visible_plugins is not None:
        kept_plugins = (preset["plugins"] - set(visible_plugins)) | chosen_plugins
    else:
        kept_plugins = chosen_plugins
    cc = preset["client_cosmetics"] if client_cosmetics is None else bool(client_cosmetics)
    path = selection_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    payload = {
        "mods": sorted(kept_mods),
        "plugins": sorted(kept_plugins),
        "client_cosmetics": cc,
    }
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)
    return payload


def load_last_profile(root):
    try:
        v = open(profile_path(root), encoding="utf-8").read().strip()
        if v in ("no-hdr", "hdr-offline", "hdr-online"):
            return v
    except OSError:
        pass
    return "hdr-offline"


def save_last_profile(root, mode):
    path = profile_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(mode + "\n")


def _load_manifest(root):
    path = os.path.join(root, "hdr_conflict_backup", "manifest.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def hdr_owners(root):
    m = _load_manifest(root)
    if not m:
        return set()
    return {owner for _root, _rel, owner in m.get("hdr_moves", [])}


def mod_tags(mod_dir, owners):
    """Same file-name heuristic as online_switch.py: guess what a mod touches."""
    tags = set()
    if os.path.exists(os.path.join(mod_dir, "plugin.nro")):
        tags.add("PLUGIN")
    has_db_json = os.path.isfile(os.path.join(mod_dir, "database.json"))
    db_dir = os.path.join(mod_dir, "database")
    if os.path.isdir(db_dir) and any(f.lower().endswith(".json") for f in os.listdir(db_dir)):
        has_db_json = True
    for dp, _dn, fn in os.walk(mod_dir):
        rel = os.path.relpath(dp, mod_dir).replace(os.sep, "/").lower()
        parts = rel.split("/")
        for n in fn:
            nl = n.lower()
            if parts[0] == "fighter" and len(parts) > 1:
                if parts[1] == "common":
                    if "param" in parts and not nl.startswith("effect"):
                        tags.add("PARAM")
                    continue
                if len(parts) > 2 and parts[2] == "param":
                    tags.add("PARAM")
                elif len(parts) > 2 and parts[2] == "motion":
                    tags.add("ANIM")
                if nl.endswith(".nusktb"):
                    tags.add("SKEL")
                m = re.search(r"(?:^|/)c(\d\d)(?:/|$)", rel)
                if m and int(m.group(1)) >= 8:
                    tags.add("ADDED-SLOTS")
            elif parts[0] == "stage" and (
                nl.endswith((".lvd", ".prc", ".prcxml", ".stdat", ".stdatx", ".stprm", ".stprmx", ".nusktb"))
                or "param" in parts
            ):
                tags.add("STAGE")
            elif parts[0] == "effect" and re.match(r"ef_\w+_c\d\d\.eff$", nl):
                tags.add("1SLOT-FX")
    if os.path.basename(mod_dir) in owners:
        tags.add("REPLACES-HDR")
    if os.path.isdir(os.path.join(mod_dir, "flags")) or has_db_json:
        tags.add("NEEDS-CSK")
    order = ["PLUGIN", "ANIM", "PARAM", "STAGE", "ADDED-SLOTS", "SKEL", "1SLOT-FX", "NEEDS-CSK", "REPLACES-HDR"]
    out = [t for t in order if t in tags]
    if not any(t in GAMEPLAY_TAGS or t == "SKEL" for t in out):
        out.insert(0, "visual/audio")
    return out


def optional_plugins(root):
    pdir = std_plugins.folder(root)
    if not os.path.isdir(pdir):
        return []
    out = []
    for fn in sorted(os.listdir(pdir)):
        if not fn.lower().endswith(".nro") or fn in CORE_HDR_PLUGINS:
            continue
        out.append(fn)
    return out


def plugin_module_name(root, filename):
    if filename in PLUGIN_INFO:
        return PLUGIN_INFO[filename][0]
    p = skyline.Paths(root)
    rec = skyline.load_record(p)
    for r in rec.values():
        if os.path.basename(r.get("file", "")) == filename and r.get("module"):
            return r["module"]
    stem = os.path.splitext(filename)[0]
    return stem[3:] if stem.startswith("lib") else stem


def is_client_cosmetic_tags(tags):
    """True when a mod only touches visual/audio assets without modifying HDR's own folders."""
    return "visual/audio" in tags and "REPLACES-HDR" not in tags


def list_online_options(tree):
    root = tree.root
    state = tree.load()
    preset = load_selection(root)
    owners = hdr_owners(root)
    entries = []

    for pfn in optional_plugins(root):
        mod_name, desc, risky = PLUGIN_INFO.get(
            pfn, (plugin_module_name(root, pfn), "optional Skyline plugin", True)
        )
        entries.append({
            "kind": "plugins",
            "name": pfn,
            "module": mod_name,
            "desc": desc,
            "tags": ["GAMEPLAY"] if risky else ["visual/audio"],
            "risky": risky,
            "client_cosmetic": not risky,
            "selected": pfn in preset["plugins"],
            "enabled": True,
        })

    non_hdr_mods = sorted(
        n for n in state["order"]
        if n not in HDR_MODS and not n.startswith(".") and os.path.isdir(os.path.join(tree.mods, n))
    )
    for name in non_hdr_mods:
        tags = mod_tags(os.path.join(tree.mods, name), owners)
        risky = any(t in GAMEPLAY_TAGS or t == "SKEL" for t in tags)
        entries.append({
            "kind": "mods",
            "name": name,
            "desc": " ".join(tags),
            "tags": tags,
            "risky": risky,
            "client_cosmetic": is_client_cosmetic_tags(tags),
            "selected": name in preset["mods"],
            "enabled": bool(state["mods"].get(name, {}).get("enabled")),
        })

    return {
        "hdr_installed": bool(hdr.installed(tree)),
        "hdr_version": hdr.installed(tree) or "",
        "last_profile": load_last_profile(root),
        "client_cosmetics": preset["client_cosmetics"],
        "entries": entries,
    }


def _move(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)


def _write_cfg(path, cfg):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(cfg, indent=4) + "\n")
    os.replace(tmp, path)


def sync_hdr_conflicts(root, active_mods, hdr_on, log=print):
    """Apply or restore HDR conflict backups based on which mods are active for this launch."""
    bak_dir = os.path.join(root, "hdr_conflict_backup")
    manifest = _load_manifest(root)
    if not manifest:
        return
    mods_dir = os.path.join(root, "mods")
    hdr_bak = os.path.join(bak_dir, "hdr_files")
    sute_bak = os.path.join(bak_dir, "sute_original")
    merged_src = os.path.join(bak_dir, "sute_merged")
    mod_bak = os.path.join(bak_dir, "mod_files")
    patch_state = os.path.join(bak_dir, "config_patch_state.json")

    moved = returned = 0
    if hdr_on:
        for hroot, rel, owner in manifest.get("hdr_moves", []):
            src = os.path.join(mods_dir, hroot, rel)
            dst = os.path.join(hdr_bak, hroot, rel)
            if owner in active_mods:
                if os.path.exists(src):
                    if os.path.exists(dst) and not filecmp.cmp(src, dst, shallow=False):
                        log(f"HDR conflict backup: keeping newer copy of {hroot}/{rel}")
                    _move(src, dst)
                    moved += 1
            elif os.path.exists(dst) and not os.path.exists(src):
                _move(dst, src)
                returned += 1

    # SUTE databases: use HDR+SUTE merged copies when HDR+SUTE are both active;
    # restore original non-HDR SUTE databases when SUTE runs without HDR.
    sute_dir = os.path.join(mods_dir, SUTE)
    if os.path.isdir(sute_dir) and SUTE in active_mods:
        for rel in manifest.get("sute_merged", []):
            tgt = os.path.join(sute_dir, rel)
            orig = os.path.join(sute_bak, rel)
            mrg = os.path.join(merged_src, rel)
            if hdr_on:
                if os.path.exists(tgt) and not os.path.exists(orig):
                    os.makedirs(os.path.dirname(orig), exist_ok=True)
                    shutil.copy2(tgt, orig)
                if os.path.exists(mrg):
                    os.makedirs(os.path.dirname(tgt), exist_ok=True)
                    shutil.copy2(mrg, tgt)
            else:
                if os.path.exists(orig):
                    os.makedirs(os.path.dirname(tgt), exist_ok=True)
                    shutil.copy2(orig, tgt)
        for rel in manifest.get("sute_dropped", []):
            tgt = os.path.join(sute_dir, rel)
            orig = os.path.join(sute_bak, rel)
            if hdr_on:
                if os.path.exists(tgt):
                    if not os.path.exists(orig):
                        _move(tgt, orig)
                    else:
                        os.remove(tgt)
                    moved += 1
            else:
                if os.path.exists(orig) and not os.path.exists(tgt):
                    os.makedirs(os.path.dirname(tgt), exist_ok=True)
                    shutil.copy2(orig, tgt)
                    returned += 1

    # Mod files dropped when HDR is active (e.g. animations HDR reworked).
    for mod, rel in manifest.get("mod_drops", []):
        src = os.path.join(mods_dir, mod, rel)
        bak = os.path.join(mod_bak, mod, rel)
        if hdr_on:
            if os.path.exists(src):
                _move(src, bak)
                moved += 1
        else:
            if os.path.exists(bak) and os.path.isdir(os.path.join(mods_dir, mod)):
                _move(bak, src)
                returned += 1

    # HDR config.json share-to-added patches.
    try:
        with open(patch_state, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    by_file = {}
    for cp in manifest.get("config_patches", []):
        by_file.setdefault(cp["root"], []).append(cp)
    removed = readded = 0
    for hroot, patches in by_file.items():
        path = os.path.join(mods_dir, hroot, "config.json")
        if not os.path.exists(path):
            continue
        with open(path, "rb") as f:
            raw = f.read()
        cfg = json.loads(raw)
        st = state.get(hroot, {})
        ours = {tuple(x) for x in st.get("removed", [])} if st.get("md5") == hashlib.md5(raw).hexdigest() else set()
        sta = cfg.setdefault("share-to-added", {})
        changed = False
        for cp in patches:
            key = (cp["source"], cp["target"])
            lst = sta.get(cp["source"])
            if lst is None:
                ours.discard(key)
                continue
            if cp["target"] in lst:
                ours.discard(key)
            want_removed = hdr_on and (cp["owner"] in active_mods)
            if want_removed and cp["target"] in lst:
                lst.remove(cp["target"])
                ours.add(key)
                removed += 1
                changed = True
            elif not want_removed and cp["target"] not in lst and key in ours:
                lst.insert(min(cp["index"], len(lst)), cp["target"])
                ours.discard(key)
                readded += 1
                changed = True
        if changed:
            _write_cfg(path, cfg)
            with open(path, "rb") as f:
                raw = f.read()
        state[hroot] = {"md5": hashlib.md5(raw).hexdigest(), "removed": sorted(list(k) for k in ours)}
    tmp = patch_state + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, patch_state)
    log(f"HDR conflicts synced (hdr={'on' if hdr_on else 'off'}): moved {moved}, restored {returned}; config patches -{removed}/+{readded}")


def _characters_mod_for(tree, active_mods, log):
    folder = os.path.join(tree.mods, mods.CHARACTERS)
    entries = csk.load(tree.root, enabled_mods=set(active_mods))
    shutil.rmtree(folder, ignore_errors=True)
    hidden_path = os.path.join(tree.root, "dump", "skyline", "hidden.txt")
    hidden = []
    if not entries:
        os.makedirs(os.path.dirname(hidden_path), exist_ok=True)
        open(hidden_path, "w").close()
        return
    entries = csk.limit_new(entries, log)
    image = mods.RomfsImage(tree.vanilla_cfg)
    try:
        arc_at = next(o for p, o, s in mods.romfs_entries(image) if p == "data.arc")
        table = mods.Table(mods.Arc(lambda off, n: image.read(arc_at + off, n)))
        for target in csk.targets(entries):
            found = table.file_targets(target)
            if not found:
                continue
            base = table.original(*found[0])
            for name in active_mods:
                for r in mods.find_roots(os.path.join(tree.mods, name)) or [os.path.join(tree.mods, name)]:
                    own = os.path.join(r, *target.split("/"))
                    if os.path.isfile(own):
                        with open(own, "rb") as f:
                            base = f.read()
                        hidden.append(os.path.relpath(own, tree.mods).replace(os.sep, "/"))
            data, notes = csk.apply(base, entries, "ui_layout_db" if target == csk.LAYOUT_DB else "ui_chara_db")
            out = os.path.join(folder, *target.split("/"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "wb") as f:
                f.write(data)
            for note in notes:
                log(f"Skyline plugins: {note}")
    finally:
        mods.close_image(image)
    os.makedirs(os.path.dirname(hidden_path), exist_ok=True)
    with open(hidden_path, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(h + "\n" for h in hidden)


def _reset_arcropolis_workspaces(tree_root, log):
    """Ensure ARCropolis uses Default workspace and auto-enables every folder listed in mods.txt."""
    for d in arc_workspace.config_dirs(tree_root):
        try:
            arc_workspace._write(d, "workspace", arc_workspace.DEFAULT)
            arc_workspace._write_json(d, "presets", [])
            arc_workspace._write_json(d, "mod_cache", [])
        except OSError as e:
            log(f"ARCropolis workspace reset skipped for {d}: {e}")


def _write_mods_txt(tree, active_mods):
    p = skyline.Paths(tree.root)
    os.makedirs(p.skyline, exist_ok=True)
    written = []
    for n in active_mods:
        folder = os.path.join(tree.mods, n)
        if not os.path.isdir(folder):
            continue
        roots = []
        for dp, dirs, _f in os.walk(folder):
            if any(d.lower() in mods.ROOTS for d in dirs):
                roots.append(dp)
            dirs[:] = [d for d in dirs if d.lower() not in mods.ROOTS]
        for r in roots or [folder]:
            rel = os.path.relpath(r, tree.mods).replace(os.sep, "/")
            if rel not in written:
                written.append(rel)
    if os.path.isdir(os.path.join(tree.mods, mods.CHARACTERS)):
        written.append(mods.CHARACTERS)
    with open(os.path.join(p.skyline, "mods.txt"), "w", encoding="utf-8", newline="\n") as f:
        for rel in written:
            f.write(rel + "\n")
    return written


def _write_plugins_txt(tree, mode, kept_plugins, log):
    p = skyline.Paths(tree.root)
    try:
        with open(os.path.join(p.skyline, "plugins_all.txt"), encoding="utf-8") as f:
            rows = [ln.rstrip("\n").split("\t") + [""] for ln in f if ln.strip()]
    except OSError:
        skyline.sync(tree.root, log)
        with open(os.path.join(p.skyline, "plugins_all.txt"), encoding="utf-8") as f:
            rows = [ln.rstrip("\n").split("\t") + [""] for ln in f if ln.strip()]

    all_names = [r[0] for r in rows]
    if mode == "no-hdr":
        names = [n for n in all_names if n not in HDR_STAGE_MODULES]
    elif mode == "hdr-offline":
        names = list(all_names)
    elif mode == "hdr-online":
        allowed = set(CORE_HDR_MODULES)
        for pfn in kept_plugins:
            allowed.add(plugin_module_name(tree.root, pfn))
        names = [n for n in all_names if n in allowed]
    else:
        raise mods.Error(f"unknown launch mode: {mode}")

    with open(p.list, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(f"{n}\n" for n in names)
    log(f"Launch mode {mode}: plugins = {', '.join(names)}")
    return names


def prepare_launch(tree, mode, log=print):
    if mode not in ("no-hdr", "hdr-offline", "hdr-online"):
        raise mods.Error(f"unknown launch mode: {mode}")
    os.makedirs(tree.mods, exist_ok=True)
    mods.vanilla_cfg(tree)
    try:
        os.remove(os.path.join(tree.work, "apply_pending"))
    except FileNotFoundError:
        pass
    state = tree.load()
    hdr_folders = [m for m in HDR_MODS if os.path.isdir(os.path.join(tree.mods, m))]
    enabled_non_hdr = [
        n for n in state["order"]
        if n not in HDR_MODS and not n.startswith(".") and state["mods"].get(n, {}).get("enabled")
    ]

    kept_plugins = set()
    client_cosmetics = False
    if mode == "no-hdr":
        hdr_on = False
        active_mods = enabled_non_hdr
        reported_mods = list(active_mods)
    elif mode == "hdr-offline":
        hdr_on = True
        active_mods = hdr_folders + enabled_non_hdr
        reported_mods = list(active_mods)
    else:  # hdr-online
        hdr_on = True
        sel = load_selection(tree.root)
        kept_mods = sel["mods"]
        kept_plugins = sel["plugins"]
        client_cosmetics = bool(sel.get("client_cosmetics", True))
        online_non_hdr = [
            n for n in state["order"]
            if n not in HDR_MODS and not n.startswith(".") and n in kept_mods
            and os.path.isdir(os.path.join(tree.mods, n))
        ]
        active_mods = hdr_folders + online_non_hdr
        if client_cosmetics:
            owners = hdr_owners(tree.root)
            reported_mods = list(hdr_folders) + [
                n for n in online_non_hdr
                if not is_client_cosmetic_tags(mod_tags(os.path.join(tree.mods, n), owners))
            ]
        else:
            reported_mods = list(active_mods)

    # 1. Sync HDR conflict backups, SUTE/config patches, and HDR Quickplay queue (hdr1 NA / hdr2 EU / hdr3 SA).
    sync_hdr_conflicts(tree.root, set(active_mods), hdr_on, log)
    if hdr_on:
        hdr.quickplay(tree, log)
        if hdr.quickplay_wanted(tree):
            hdr_queue.enter(tree.root, log)
        else:
            hdr_queue.leave(tree.root, log)
        hdr_queue.protocol_enter(tree.root, log)
    else:
        hdr_queue.leave(tree.root, log)
        hdr_queue.protocol_leave(tree.root, log)

    # 2. Prepare ARCropolis metadata for ONLY active_mods (without touching mods/mods.json).
    mods.prcxml_redirects(tree, active_mods, log)
    _characters_mod_for(tree, active_mods, log)
    mods.hide_shadowed_sources(tree, active_mods, log)
    mods.missing_shares(tree, active_mods, log)
    shutil.rmtree(os.path.join(tree.mods, mods.HDR_SHARES), ignore_errors=True)
    mods.select_screen_arcropolis(tree, active_mods, log)

    # 3. Write mods.txt, plugins.txt, reset ARCropolis workspace/cache, restore vanilla romfs.cfg, write applied.json.
    written = _write_mods_txt(tree, active_mods)
    _reset_arcropolis_workspaces(tree.root, log)
    plugins = _write_plugins_txt(tree, mode, kept_plugins, log)
    shutil.copyfile(tree.vanilla_cfg, tree.cfg)
    os.makedirs(tree.work, exist_ok=True)
    with open(os.path.join(tree.work, "applied.json"), "w", encoding="utf-8") as f:
        json.dump({"mods": reported_mods, "files": 0, "skipped": {}, "arcropolis": True}, f)

    save_last_profile(tree.root, mode)
    hidden_n = len(active_mods) - len(reported_mods)
    extra_note = f", {hidden_n} client-side cosmetic(s) hidden from online check" if hidden_n else ""
    log(f"Prepared {mode}: {len(active_mods)} mod(s) ({len(written)} data root(s)), {len(plugins)} plugin(s){extra_note}")
    return {"mode": mode, "mods": len(active_mods), "reported_mods": len(reported_mods), "client_cosmetics": client_cosmetics, "plugins": plugins}
