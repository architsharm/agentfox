from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GITATTRIBUTES = REPO_ROOT / ".gitattributes"


def _attribute_rows() -> list[list[str]]:
    return [
        line.split()
        for line in GITATTRIBUTES.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def test_text_files_keep_lf_in_windows_checkouts() -> None:
    assert ["*", "text=auto", "eol=lf"] in _attribute_rows()


def test_binary_artifacts_are_not_renormalized() -> None:
    rows = {row[0]: row[1:] for row in _attribute_rows()}

    for pattern in ("*.whl", "*.png", "*.onnx"):
        assert "binary" in rows[pattern]
