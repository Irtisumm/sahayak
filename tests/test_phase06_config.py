"""Deployment configuration contract tests."""

from pathlib import Path

from core.config import Settings


def test_environment_example_exactly_mirrors_settings() -> None:
    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    example_keys = {
        line.split("=", 1)[0].strip()
        for line in example.splitlines()
        if line and not line.startswith("#") and "=" in line
    }
    settings_keys = {name.upper() for name in Settings.model_fields}

    assert example_keys == settings_keys
