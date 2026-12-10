import dataclasses
import os
from pathlib import Path
import tomllib
from urllib.parse import urlparse

from . import registry

CODE_ROOT = Path(__file__).resolve().parent.parent
ROOT = Path(os.environ.get("OWEN_CONFIG_DIR", CODE_ROOT if CODE_ROOT.is_dir() else Path.home() / ".config/owen")).expanduser().resolve()


def resolve(name=None, config=None):
    path = Path(config or ROOT / "profiles.toml").resolve()
    data = tomllib.loads(path.read_text())
    name = name or data.get("default")
    if name not in data.get("profiles", {}):
        raise ValueError(f"Unknown profile: {name}")
    p = dict(data["profiles"][name])
    if not isinstance(p.get("model"), str) or not p["model"].strip():
        raise ValueError("Profile needs a model identifier")
    if "manage_server" in p and not isinstance(p["manage_server"], bool):
        raise ValueError("manage_server must be boolean")
    if p.get("harness") not in ("opencode", "qwen", "aider", "command"):
        raise ValueError("Profile must select a supported harness")
    if p["harness"] == "command" and not config:
        raise ValueError("Command harness is available only in explicitly supplied profiles")
    if p.get("external_url"):
        url = p["external_url"].rstrip("/")
        host = urlparse(url).hostname
        if urlparse(url).scheme not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("External inference must use a loopback address")
        model = {"name": p["model"], "backend": "external", "model": p["model"],
                 "ctx": p.get("context", 65536), "args": [], "env": []}
        p["manage_server"] = False
    else:
        catalog = Path(data.get("catalog", "models.toml"))
        if not catalog.is_absolute():
            catalog = path.parent / catalog
        m = registry.get(registry.load(str(catalog)), p["model"])
        model = dataclasses.asdict(m)
        if m.host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("Local runtime must bind to loopback")
        host = f"[{m.host}]" if ":" in m.host else m.host
        url = f"http://{host}:{m.port}/v1"
    if type(model["ctx"]) is not int or model["ctx"] <= 0:
        raise ValueError("Context must be a positive integer")
    for key, default, low, high in (("timeout_s", 1200, 1, 14400),
                                   ("startup_timeout_s", 180, 1, 1800),
                                   ("exploration_timeout_s", 480, 0, 14400),
                                   ("stop_grace_s", 300, 0, 1800),
                                   ("check_timeout_s", 300, 1, 3600),
                                   ("max_attempts", 1, 1, 2),
                                   ("max_concurrent_tasks", 1, 1, 64),
                                   ("max_output_tokens", 131072, 1, 262144),
                                   ("max_log_bytes", 20000000, 1024, 100000000)):
        value = p.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"Invalid profile field: {key}")
        p[key] = value
    p.update(name=name, model_spec=model, base_url=url, config_path=str(path))
    p.setdefault("manage_server", True)
    return p


def state_root():
    default = ROOT / "state" if CODE_ROOT.is_dir() else Path.home() / ".local/state/owen"
    return Path(os.environ.get("OWEN_STATE_DIR", default)).expanduser().resolve()


def production_config():
    return ROOT / "profiles.toml"


def project_path(repo):
    import hashlib
    root = Path(os.environ.get("OWEN_PROJECTS_DIR", ROOT / "projects")).expanduser().resolve()
    key = hashlib.sha256(str(Path(repo).expanduser().resolve()).encode()).hexdigest()
    return root / (key + ".json")
