# Adapted from Polymarket-5min-Crypto-Bot tests/conftest.py (copied 2026-12-02)
"""Shared fixtures. No test touches the network or the real credentials file."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config.yaml"


@pytest.fixture
def cfg():
    from view.config import load_config

    return load_config(REPO_CONFIG)


@pytest.fixture
def raw() -> dict:
    """A fresh, mutable copy of the repo's config.yaml (for validation tests)."""
    return copy.deepcopy(yaml.safe_load(REPO_CONFIG.read_text(encoding="utf-8")))
