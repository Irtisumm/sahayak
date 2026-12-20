"""Bengali font assets and docx/pptx structural checks (2026-12-20)."""

from __future__ import annotations

import importlib.util
import sys
import zipfile
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
FONTS = ROOT / "deploy" / "phase05-acceptance" / "fonts"
DOCKERFILE = ROOT / "deploy" / "phase05-acceptance" / "Dockerfile.browser"


def test_bengali_fonts_are_vendored_with_license() -> None:
    regular = FONTS / "NotoSansBengali-Regular.ttf"
    bold = FONTS / "NotoSansBengali-Bold.ttf"
    assert regular.is_file() and bold.is_file()
    for path in (regular, bold, FONTS / "NotoSansBengali-VF.ttf"):
        data = path.read_bytes()
        assert data[:4] == b"\x00\x01\x00\x00", f"{path.name} is not a TrueType font"
        assert 50_000 < len(data) < 1_500_000
    license_text = (FONTS / "OFL.txt").read_text(encoding="utf-8")
    assert "SIL Open Font License, Version 1.1" in license_text
    assert "Noto Project Authors" in license_text


def test_dockerfile_installs_fonts_and_asserts_them() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY fonts/ /usr/local/share/fonts/sahayak-bengali/" in text
    assert "fc-cache -f" in text
    assert "fc-list | grep -qi bengali" in text
    assert "fontconfig" in text


def _load_runner() -> ModuleType:
    path = ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py"
    spec = importlib.util.spec_from_file_location("acceptance_runner_docx_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


def _make_docx(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("_rels/.rels", "<Relationships/>")
        zf.writestr("word/document.xml", "<w:document xmlns:w='w'><w:body/></w:document>")


def _make_pptx(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("_rels/.rels", "<Relationships/>")
        zf.writestr("ppt/presentation.xml", "<p:presentation xmlns:p='p'/>")
        zf.writestr("ppt/slides/slide1.xml", "<p:sld/>")


def test_docx_structure_checks(tmp_path: Path) -> None:
    good = tmp_path / "report.docx"
    _make_docx(good)
    assert runner._ooxml_document_parts(good, required=("word/document.xml",), kind="word") == []
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"not a zip")
    assert runner._ooxml_document_parts(bad, required=("word/document.xml",), kind="word")


def test_pptx_structure_checks(tmp_path: Path) -> None:
    good = tmp_path / "deck.pptx"
    _make_pptx(good)
    assert (
        runner._ooxml_document_parts(
            good,
            required=("ppt/presentation.xml", "ppt/slides/slide1.xml"),
            kind="presentation",
        )
        == []
    )
    missing = tmp_path / "missing.pptx"
    with zipfile.ZipFile(missing, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
    issues = runner._ooxml_document_parts(
        missing,
        required=("ppt/presentation.xml", "ppt/slides/slide1.xml"),
        kind="presentation",
    )
    assert any("missing ppt/presentation.xml" in issue for issue in issues)
