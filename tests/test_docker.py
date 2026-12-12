"""Static checks for the Docker build context.

Guards against the regression where ``alembic upgrade head`` fails inside the
Docker image ("No 'script_location' key found in configuration") because the
Dockerfile did not COPY ``alembic.ini``, ``migrations/``, or ``prompts/``.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_dockerfile_copies_alembic_runtime_files() -> None:
    dockerfile = _read("Dockerfile")

    assert "COPY alembic.ini ./" in dockerfile
    assert "COPY migrations ./migrations" in dockerfile
    assert "COPY prompts ./prompts" in dockerfile


def test_dockerignore_exists_and_keeps_runtime_files() -> None:
    dockerignore_path = ROOT / ".dockerignore"
    assert dockerignore_path.exists(), ".dockerignore is missing"

    dockerignore = dockerignore_path.read_text(encoding="utf-8")

    for token in ("alembic.ini", "migrations", "prompts"):
        assert token not in dockerignore, f".dockerignore must not exclude {token!r}"
