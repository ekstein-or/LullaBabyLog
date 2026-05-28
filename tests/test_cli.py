from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _run(args: list[str], cwd: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "agent.cli", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def test_cli_logs_a_feed_and_writes_obsidian(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parent.parent
    vault = tmp_path / "vault"
    (vault / "Baby Log").mkdir(parents=True)
    db = tmp_path / "baby.db"
    code, output = _run(
        [
            "--provider",
            "stub",
            "--fixed-now",
            "2026-05-28T14:00:00+03:00",
            "--db",
            str(db),
            "--vault",
            str(vault),
            "--user-id",
            "22222222",
            "--once",
            "fed him 130ml of formula",
        ],
        cwd=project_root,
    )
    assert code == 0, output
    # Telegram-style reply uses the lighter tone: "130 ml (formula) at ... 🍼"
    assert "130 ml" in output, output
    md = (vault / "Baby Log" / "2026-05-28.md").read_text(encoding="utf-8")
    # Obsidian mirror keeps its canonical shape: "Feed 130ml (formula)"
    assert "Feed 130ml" in md


def test_cli_chatter_is_silent(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parent.parent
    vault = tmp_path / "vault"
    (vault / "Baby Log").mkdir(parents=True)
    db = tmp_path / "baby.db"
    code, output = _run(
        [
            "--provider",
            "stub",
            "--fixed-now",
            "2026-05-28T14:00:00+03:00",
            "--db",
            str(db),
            "--vault",
            str(vault),
            "--user-id",
            "22222222",
            "--once",
            "he's such a cute baby",
        ],
        cwd=project_root,
    )
    assert code == 0, output
    assert "[silent]" in output, output
    assert not (vault / "Baby Log" / "2026-05-28.md").exists()
