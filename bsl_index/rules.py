"""Loader for YAML/JSON declarative dispatch rules."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import yaml

from bsl_index.models import RulesConfig

DEFAULT_RULES_PATH = Path(__file__).resolve().parent / "default_rules.yaml"
REPO_RULES_PATH = Path(__file__).resolve().parent.parent / "rules.yaml"


def load_rules(rules_path: Optional[str | Path] = None) -> RulesConfig:
    """Load rules from an explicit YAML/JSON file, or fall back to bundled ERP/BSP defaults."""
    if rules_path is not None:
        path = Path(rules_path)
        if not path.is_file():
            raise FileNotFoundError(f"Rules file not found: {path}")
    elif DEFAULT_RULES_PATH.is_file():
        path = DEFAULT_RULES_PATH
    elif REPO_RULES_PATH.is_file():
        path = REPO_RULES_PATH
    else:
        return RulesConfig()

    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = yaml.safe_load(text) or {}

    return RulesConfig.model_validate(data)
