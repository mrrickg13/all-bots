from __future__ import annotations

import os
from pathlib import Path

import yaml

from .factors import REGISTRY

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WEIGHTS = ROOT / "weights" / "swing.yaml"
DEFAULT_DB = ROOT / "data" / "swingrank.db"


def weights_path() -> Path:
    return Path(os.environ.get("SWINGRANK_WEIGHTS", DEFAULT_WEIGHTS))


def db_path() -> Path:
    return Path(os.environ.get("SWINGRANK_DB", DEFAULT_DB))


class ConfigError(ValueError):
    pass


def load_profile(path: str | Path | None = None) -> dict:
    path = Path(path) if path else weights_path()
    if not path.exists() and (ROOT / "weights" / f"{path.name}.yaml").exists():
        path = ROOT / "weights" / f"{path.name}.yaml"         # --weights canslim
    with open(path) as f:
        cfg = yaml.safe_load(f) or {}
    validate(cfg)
    return cfg


def validate(cfg: dict) -> None:
    pillars = cfg.get("pillars") or {}
    factors = cfg.get("factors") or {}
    if not pillars:
        raise ConfigError("weights file has no 'pillars'")
    for p, w in pillars.items():
        if not isinstance(w, (int, float)) or w < 0:
            raise ConfigError(f"pillar '{p}' weight must be a number >= 0")
        if p not in factors:
            raise ConfigError(f"pillar '{p}' has a weight but no factors listed")
    for p, fs in factors.items():
        if p not in pillars:
            raise ConfigError(f"factors listed under '{p}', but '{p}' is not in pillars")
        for f, w in (fs or {}).items():
            if f not in REGISTRY:
                raise ConfigError(f"unknown factor '{f}' under '{p}'. Known: {', '.join(sorted(REGISTRY))}")
            if not isinstance(w, (int, float)) or w < 0:
                raise ConfigError(f"factor '{f}' weight must be a number >= 0")
    for f in cfg.get("flip") or []:
        if f not in REGISTRY:
            raise ConfigError(f"unknown factor '{f}' in flip")
    leaders = cfg.get("congress_leaders") or []
    if not isinstance(leaders, list) or not all(isinstance(n, str) for n in leaders):
        raise ConfigError("congress_leaders must be a list of names")
    if cfg.get("normalize", "sector_percentile") not in ("sector_percentile", "universe_percentile"):
        raise ConfigError("normalize must be sector_percentile or universe_percentile")
