"""A recomp's own settings, as its developer lists them in the easy
setup file (recomplauncher.json): read from and written to the game's
config files, so SelfSteam can show them the way RecompLauncher's game
page does.

The file describes:
  config   -- the game's config files: id, format (ini, toml, json),
              file (paths, the first whose "if" holds), and keys to
              write when the file is new (new), when missing (ensure)
              or every time (always).
  settings -- id, label, group, help, advanced, when, and either
              choices (each sets keys, or adds launch arguments when
              "in" is "args") or a slider (one key, min/max/step).
              The older form (type/key/options) is read too.

Keys are "section/name" (ini, toml) or a "/"-separated path (json).
Values are written as given: TOML and JSON values are literals already
("\"Windowed\"", "true", "1.5").

Settings that pass launch arguments are kept in SelfSteam's own record
beside the install (.selfsteam-settings.json), since they live in the
Steam shortcut, not in a file of the game's."""
import json
import os
import re

import recomps

ARGS = "args"
_RECORD = ".selfsteam-settings.json"


# -- the settings list -----------------------------------------------------

def configs(app):
    return {c.get("id") or "main": c for c in (app.get("launcher") or {}).get("config") or []}


def settings(app):
    """Every setting SelfSteam can show, normalized:
    {id, label, group, help, advanced, in, when, defaults,
     kind: "choice" | "slider", choices: [{label, set, args}],
     slider: {key, min, max, step}, args}"""
    cfgs = configs(app)
    first = next(iter(cfgs), None)
    out = []
    for raw in (app.get("launcher") or {}).get("settings") or []:
        if raw.get("bindings"):
            continue  # control remapping: Steam Input does that
        s = {
            "id": raw.get("id") or raw.get("label") or "",
            "label": raw.get("label") or raw.get("id") or "",
            "group": raw.get("group") or "Settings",
            "help": raw.get("help") or "",
            "advanced": bool(raw.get("advanced")),
            "in": raw.get("in") or raw.get("config") or first,
            "when": raw.get("when") or {},
            "defaults": {k: str(v) for k, v in (raw.get("defaults") or {}).items()},
            "args": raw.get("args") or [],
        }
        if raw.get("slider"):
            sl = raw["slider"]
            s["kind"] = "slider"
            s["slider"] = {"key": sl.get("key") or s["id"], "min": float(sl.get("min", 0)),
                           "max": float(sl.get("max", 100)), "step": float(sl.get("step", 1) or 1)}
        elif raw.get("choices"):
            s["kind"] = "choice"
            s["choices"] = [{"label": c.get("label") or "", "set": {k: str(v) for k, v in (c.get("set") or {}).items()},
                             "args": list(c.get("args") or [])} for c in raw["choices"]]
        elif raw.get("type") == "choice" and raw.get("key") and raw.get("options"):
            s["kind"] = "choice"
            s["choices"] = [{"label": o.get("label") or str(o.get("value")),
                             "set": {raw["key"]: str(o.get("value"))}, "args": []} for o in raw["options"]]
            if raw.get("default") is not None:
                s["defaults"] = {raw["key"]: str(raw["default"])}
        else:
            continue
        if s["in"] != ARGS and s["in"] not in cfgs:
            continue  # a file the setup file does not describe
        fix = _VALUE_FIXES.get((app.get("id"), s["id"]))
        if fix and s["kind"] == "choice":
            for c in s["choices"]:
                key = next(iter(fix))
                if key in c["set"] and c["label"] in fix[key]:
                    c["set"][key] = fix[key][c["label"]]
        out.append(s)
    return out


# Values the game itself reads differently from its setup file, found by
# starting the game with each one. SuperTreasure 0.1.0 numbers its
# languages its own way (its setup file has the Switch's codes, so
# "English (UK)" gave Latin American Spanish).
_VALUE_FIXES = {
    ("supertreasure", "game_language"): {"game_language": {
        "English (US)": "0", "Italiano": "1", "Deutsch": "2", "Français": "3", "Español": "4",
        "Nederlands": "5", "日本語": "6", "English (UK)": "7", "Français (Canada)": "8",
        "Español (Latinoamérica)": "9"}},
}


# -- config files ----------------------------------------------------------

def config_path(app, dest, config_id):
    cfg = configs(app).get(config_id)
    if not cfg:
        return None
    values = recomps._values(app, dest, {})
    entries = cfg.get("file") or []
    if isinstance(entries, (str, dict)):
        entries = [entries]
    fallback = None
    for entry in entries:
        if isinstance(entry, str):
            entry = {"path": entry}
        path = recomps._fill(entry.get("path") or "", values)
        if not path:
            continue
        cond = entry.get("if")
        if cond and os.path.exists(recomps._fill(cond, values)):
            return path
        if not cond and fallback is None:
            fallback = path
    return fallback


def _split(key):
    parts = key.split("/")
    return parts[:-1], parts[-1]


def _read_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()
    except OSError:
        return []


def _section_of(line):
    m = re.match(r"^\s*\[([^\]]*)\]\s*$", line)
    return m.group(1).strip() if m else None


def _kv(line, toml):
    if line.lstrip().startswith(("#", ";")):
        return None
    m = re.match(r"^\s*([^=]+?)\s*=\s*(.*?)\s*$", line)
    if not m:
        return None
    key = m.group(1).strip().strip('"')
    value = m.group(2)
    if toml:
        value = re.sub(r"\s+#.*$", "", value) if not value.startswith(('"', "'")) else value
    return key, value


def _read_flat(path, toml):
    """{"section/key": raw value} from an ini or toml file."""
    out, section = {}, ""
    for line in _read_lines(path):
        sec = _section_of(line)
        if sec is not None:
            section = sec
            continue
        kv = _kv(line, toml)
        if kv:
            out[f"{section}/{kv[0]}" if section else kv[0]] = kv[1]
    return out


def _write_flat(path, changes, toml):
    lines = _read_lines(path)
    pending = dict(changes)
    # The file's own way of writing a key: some games read "key=value"
    # only, and skip "key = value" lines (SuperTreasure does).
    assigns = [re.match(r"^\s*[^#;=\s][^=]*?(\s*=\s*)", ln) for ln in lines]
    styles = [m.group(1) for m in assigns if m]
    # A new file: "key=value", which every reader takes (TOML's own
    # spacing is what its readers expect, and they take both too).
    eq = max(set(styles), key=styles.count) if styles else (" = " if toml else "=")
    section = ""
    for i, line in enumerate(lines):
        sec = _section_of(line)
        if sec is not None:
            section = sec
            continue
        kv = _kv(line, toml)
        if not kv:
            continue
        full = f"{section}/{kv[0]}" if section else kv[0]
        if full in pending:
            indent = re.match(r"^\s*", line).group(0)
            lines[i] = f"{indent}{kv[0]}{eq}{pending.pop(full)}"
    # What is not there yet: under its section, made if missing.
    for full, value in pending.items():
        sections, name = _split(full)
        sec_name = "/".join(sections)
        if not sec_name:
            # Top-level keys go before the first section.
            at = next((i for i, ln in enumerate(lines) if _section_of(ln) is not None), len(lines))
            lines.insert(at, f"{name}{eq}{value}")
            continue
        start = next((i for i, ln in enumerate(lines) if _section_of(ln) == sec_name), None)
        if start is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines += [f"[{sec_name}]", f"{name}{eq}{value}"]
            continue
        end = next((i for i in range(start + 1, len(lines)) if _section_of(lines[i]) is not None), len(lines))
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        lines.insert(end, f"{name}{eq}{value}")
    _save(path, "\n".join(lines) + "\n")


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}

    def walk(node, prefix):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{prefix}/{k}" if prefix else str(k))
        else:
            out[prefix] = json.dumps(node, ensure_ascii=False)
    walk(data, "")
    return out


def _write_json(path, changes):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    for full, value in changes.items():
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = value
        node = data
        sections, name = _split(full)
        for part in sections:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[name] = parsed
    _save(path, json.dumps(data, indent=2) + "\n")


def _save(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".selfsteam-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def read_config(app, dest, config_id):
    cfg = configs(app).get(config_id) or {}
    path = config_path(app, dest, config_id)
    if not path or not os.path.isfile(path):
        return {}
    fmt = cfg.get("format")
    if fmt == "json":
        return _read_json(path)
    return _read_flat(path, toml=(fmt == "toml"))


_PER_PAD = {"controller_preset": r"pad_preset_\d+"}


def write_config(app, dest, config_id, changes):
    """Write keys into one config file, keeping the rest of it: a new
    file starts from the setup file's "new" keys, and its "ensure"
    keys are written when missing. ("always" keys are what RecompLauncher
    sets at each launch, like the game's path: left to the game.)"""
    cfg = configs(app).get(config_id) or {}
    path = config_path(app, dest, config_id)
    if not path:
        raise RuntimeError(f"No file for the game's {config_id} settings")
    current = read_config(app, dest, config_id)
    todo = {}
    if not os.path.isfile(path):
        todo.update({k: str(v) for k, v in (cfg.get("new") or {}).items()})
    for k, v in (cfg.get("ensure") or {}).items():
        if k not in current:
            todo[k] = str(v)
    todo.update(changes)
    # A game that has started once keeps some settings per controller
    # too, and those win over the global one (SuperTreasure's
    # pad_preset_<n> over controller_preset): changed together.
    for key, pattern in _PER_PAD.items():
        if key in changes:
            todo.update({k: changes[key] for k in current if re.fullmatch(pattern, k)})
    if cfg.get("format") == "json":
        _write_json(path, todo)
    else:
        _write_flat(path, todo, toml=(cfg.get("format") == "toml"))


# -- current values --------------------------------------------------------

def _norm(value):
    v = str(value).strip()
    if v[:1] in "[{":
        try:
            return json.dumps(json.loads(v), separators=(",", ":")).lower()
        except ValueError:
            pass
    v = v.strip('"').strip("'").lower()
    try:
        return repr(float(v))
    except ValueError:
        return {"yes": "true", "on": "true", "no": "false", "off": "false"}.get(v, v)


def _record_path(dest):
    return os.path.join(dest, _RECORD)


def read_record(dest):
    try:
        with open(_record_path(dest), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_record(dest, record):
    _save(_record_path(dest), json.dumps(record, indent=2) + "\n")


def current(app, dest):
    """{setting id: chosen index (choice) or value (slider)}, from the
    game's files, else SelfSteam's record (launch arguments), else the
    developer's defaults."""
    files = {cid: read_config(app, dest, cid) for cid in configs(app)}
    record = read_record(dest)
    out = {}
    for s in settings(app):
        if s["in"] == ARGS:
            saved = record.get(s["id"])
            if s["kind"] == "slider":
                out[s["id"]] = float(saved) if saved is not None else _slider_default(s)
            else:
                out[s["id"]] = saved if isinstance(saved, int) and 0 <= saved < len(s["choices"]) else 0
            continue
        values = files.get(s["in"]) or {}
        if s["kind"] == "slider":
            key = s["slider"]["key"]
            raw = values.get(key, s["defaults"].get(key))
            try:
                out[s["id"]] = float(str(raw).strip('"'))
            except (TypeError, ValueError):
                out[s["id"]] = _slider_default(s)
            continue
        merged = {**s["defaults"], **values}
        pick = None
        for i, c in enumerate(s["choices"]):
            if c["set"] and all(_norm(merged.get(k, "\0")) == _norm(v) for k, v in c["set"].items()):
                pick = i
                break
        out[s["id"]] = pick if pick is not None else 0
    return out


def default_value(s):
    """The developer's default: the choice matching its defaults (else
    the first), or the slider's default."""
    if s["kind"] == "slider":
        return _slider_default(s)
    for i, c in enumerate(s["choices"]):
        if c["set"] and all(_norm(s["defaults"].get(k, "\0")) == _norm(v) for k, v in c["set"].items()):
            return i
    return 0


def _slider_default(s):
    raw = s["defaults"].get(s["slider"]["key"])
    try:
        return float(str(raw).strip('"'))
    except (TypeError, ValueError):
        return s["slider"]["min"]


def key_values(app, chosen):
    """{key: value} that the chosen settings stand for, for "when"."""
    out = {}
    for s in settings(app):
        v = chosen.get(s["id"])
        if s["kind"] == "slider":
            out[s["slider"]["key"]] = str(v)
        elif v is not None and 0 <= v < len(s["choices"]):
            out.update(s["choices"][v]["set"])
    return out


def visible(s, values):
    return all(_norm(values.get(k, "\0")) == _norm(v) for k, v in s["when"].items())


def slider_text(value):
    return f"{value:g}"


# -- saving ----------------------------------------------------------------

def _arg_list(s, value):
    if s["kind"] == "slider":
        return [a.replace("{value}", slider_text(value)) for a in s["args"]]
    return list(s["choices"][value]["args"])


def apply(app, dest, setting_id, value):
    """Save one setting. Returns (old launch args, new launch args) when
    it is passed on the command line (the shortcut must change), else
    None (written to the game's file)."""
    s = next((x for x in settings(app) if x["id"] == setting_id), None)
    if not s:
        raise RuntimeError("Unknown setting")
    if s["kind"] == "slider":
        sl = s["slider"]
        value = min(max(float(value), sl["min"]), sl["max"])
    else:
        value = int(value)
        if not 0 <= value < len(s["choices"]):
            raise RuntimeError("Unknown choice")
    if s["in"] == ARGS:
        record = read_record(dest)
        before = current(app, dest)[s["id"]]
        old = _arg_list(s, before)
        record[s["id"]] = value
        write_record(dest, record)
        return old, _arg_list(s, value)
    if s["kind"] == "slider":
        write_config(app, dest, s["in"], {s["slider"]["key"]: slider_text(value)})
    else:
        write_config(app, dest, s["in"], s["choices"][value]["set"])
    return None


def launch_args(app, dest):
    """Every launch argument the chosen settings add, for a new shortcut."""
    chosen = current(app, dest)
    out = []
    for s in settings(app):
        if s["in"] == ARGS:
            out += _arg_list(s, chosen[s["id"]])
    return out
