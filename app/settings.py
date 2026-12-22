"""Runtime settings: values saved from the Settings page override the env-based defaults in config.

Overrides live in the KeyValue table (key "settings", JSON) and are applied onto the `config`
module, which every component reads at call time. Clearing a field falls back to the env value.
Secrets are never sent back to the browser; the page only learns whether one is set.
"""
import json

import yaml

from . import config

_KV_KEY = "settings"

# name -> (group, label, kind, help). kind: text | secret | bool | choice | yaml | targets
FIELDS: dict[str, tuple[str, str, str, str]] = {
    "LLM_BASE_URL": ("ai", "API base URL", "text", "OpenAI-compatible endpoint, e.g. copilot-api."),
    "LLM_API_KEY": ("ai", "API key", "secret", ""),
    "LLM_MODEL": ("ai", "Model", "text", "Used for title extraction and list names."),
    "WHISPER_ASR_URL": ("ai", "Whisper ASR URL", "text", "Speech-to-text for videos."),
    "RADARR_URL": ("radarr", "URL", "text", "API address Collecta talks to."),
    "RADARR_WEB_URL": ("radarr", "Web URL", "text", "Used for links on posters."),
    "RADARR_API_KEY": ("radarr", "API key", "secret", ""),
    "RADARR_QUALITY_PROFILE": ("radarr", "Quality profile", "text", "Name, as shown in Radarr."),
    "RADARR_ROOT_FOLDER": ("radarr", "Root folder", "text", ""),
    "TMDB_API_KEY": ("tmdb", "API key (v3)", "secret", "Also used for matching titles."),
    "KOMETA_LIBRARY": ("kometa", "Plex library", "text", "Library section in Kometa's config.yml."),
    "KOMETA_CONTAINER": ("kometa", "Kometa container", "text", "Docker container to trigger runs in."),
    "DEFAULT_KOMETA_ORDER": ("kometa", "Default collection order", "choice", "For new lists."),
    "KOMETA_SYNC_MODE": ("kometa", "Sync mode", "choice", "sync removes titles no longer in the list."),
    "KOMETA_VISIBLE_HOME": ("kometa", "Show on Plex Home", "bool", ""),
    "KOMETA_VISIBLE_SHARED": ("kometa", "Show on shared users' Home", "bool", ""),
    "KOMETA_VISIBLE_LIBRARY": ("kometa", "Show in library Recommended", "bool", ""),
    "KOMETA_EXTRA_YAML": ("kometa", "Extra collection YAML", "yaml",
                          "Added to every collection, e.g. template: {name: pin} or sort_title."),
    "PUBLISH_ALL_TARGETS": ("publish", "Publish all runs", "targets", ""),
}

CHOICES = {
    "DEFAULT_KOMETA_ORDER": {k: v for k, v in config.KOMETA_ORDER_OPTIONS.items() if k != "custom"},
    "KOMETA_SYNC_MODE": {"sync": "sync", "append": "append"},
}
TARGETS = ("tmdb", "radarr", "kometa")
# Keys the collection template must not override: they come from the list itself.
RESERVED_YAML_KEYS = {"tmdb_list", "tmdb_movie", "collection_order", "sync_mode",
                      "visible_home", "visible_shared", "visible_library"}

# Env/built-in values captured before any override is applied.
DEFAULTS = {name: getattr(config, name) for name in FIELDS}


def _load_raw(session) -> dict:
    from .models import kv_get

    try:
        data = json.loads(kv_get(session, _KV_KEY, "") or "{}")
    except json.JSONDecodeError:
        data = {}
    return {k: v for k, v in data.items() if k in FIELDS}


def apply(session) -> None:
    """Set config.X for every field: saved override, else the env default."""
    saved = _load_raw(session)
    for name in FIELDS:
        value = saved.get(name, DEFAULTS[name])
        if name in ("RADARR_URL", "RADARR_WEB_URL", "WHISPER_ASR_URL", "LLM_BASE_URL") and isinstance(value, str):
            value = value.rstrip("/")
        setattr(config, name, value)


def public(session) -> dict:
    """Field metadata + current values for the Settings page (secrets masked)."""
    saved = _load_raw(session)
    out = []
    for name, (group, label, kind, help_) in FIELDS.items():
        value = getattr(config, name)
        item = {"name": name, "group": group, "label": label, "kind": kind, "help": help_,
                "overridden": name in saved}
        if kind == "secret":
            item["is_set"] = bool(value)
            item["value"] = ""
            item["hint"] = ("…" + value[-4:]) if value and len(value) > 8 else ("set" if value else "")
        else:
            item["value"] = value
            item["default"] = DEFAULTS[name]
        if name in CHOICES:
            item["choices"] = CHOICES[name]
        out.append(item)
    return {"fields": out, "kometa_config_dir": config.KOMETA_CONFIG_DIR}


def _coerce(name: str, value):
    kind = FIELDS[name][2]
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{FIELDS[name][1]}: expected true/false.")
        return value
    if kind == "targets":
        if not isinstance(value, list) or any(t not in TARGETS for t in value):
            raise ValueError("Publish all: unknown target.")
        return [t for t in TARGETS if t in value]
    if not isinstance(value, str):
        raise ValueError(f"{FIELDS[name][1]}: expected text.")
    value = value.strip()
    if kind == "choice" and value not in CHOICES[name]:
        raise ValueError(f"{FIELDS[name][1]}: unsupported value.")
    if kind == "yaml":
        parse_extra_yaml(value)
    if kind == "text" and name.endswith("_URL") and value and not value.startswith(("http://", "https://")):
        raise ValueError(f"{FIELDS[name][1]}: must start with http:// or https://.")
    if kind in ("text", "secret") and not value and name != "RADARR_WEB_URL":
        raise ValueError(f"{FIELDS[name][1]} can't be empty — use Reset to go back to the default.")
    return value


def parse_extra_yaml(text: str) -> dict:
    if not (text or "").strip():
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"Extra collection YAML is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Extra collection YAML must be a mapping (key: value lines).")
    clash = sorted(RESERVED_YAML_KEYS & set(map(str, data)))
    if clash:
        raise ValueError(f"Extra collection YAML can't set {', '.join(clash)} (set elsewhere).")
    return data


def save(session, values: dict, reset: list | None = None) -> None:
    """values: {name: new value}; secrets with "" are left unchanged. reset: names to drop."""
    from .models import kv_set

    saved = _load_raw(session)
    for name, value in (values or {}).items():
        if name not in FIELDS:
            raise ValueError(f"Unknown setting {name}.")
        if FIELDS[name][2] == "secret" and value == "":
            continue
        coerced = _coerce(name, value)
        if coerced == DEFAULTS[name]:
            saved.pop(name, None)
        else:
            saved[name] = coerced
    for name in reset or []:
        saved.pop(name, None)
    kv_set(session, _KV_KEY, json.dumps(saved))
    session.flush()
    apply(session)
