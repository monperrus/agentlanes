"""Two components: `agentlanes`, the library that lists agents and reaches them over their
lanes, and `ccrtui`, the TUI on top of it. The library knows nothing of the TUI."""

from __future__ import annotations

import ast
import subprocess
import sys
from graphlib import TopologicalSorter
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SHIMS = {"_accounts", "_restart"}  # old names of library modules, for scripts that use them


def imports(path: Path) -> set[str]:
    """Absolute dotted names *path* imports, those inside functions included."""
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = ".".join(x for x in (path.parent.name if node.level else "", node.module) if x)
            out |= {base} | {f"{base}.{a.name}" for a in node.names}
    return out


def test_the_library_imports_neither_the_tui_nor_a_ui_toolkit() -> None:
    files = list((ROOT / "agentlanes").glob("*.py"))
    assert files
    for f in files:
        assert not {i.split(".")[0] for i in imports(f)} & {"ccrtui", "textual", "rich"}, f.name


def test_the_library_loads_without_the_tui_and_its_toolkit() -> None:
    code = ("import sys\nfor m in ('ccrtui', 'textual', 'rich'): sys.modules[m] = None\n"
            "import agentlanes\nassert all(hasattr(agentlanes, n) for n in agentlanes.__all__)")
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def test_the_tui_uses_only_what_the_library_exports() -> None:
    for f in (ROOT / "ccrtui").glob("*.py"):
        if f.stem not in SHIMS:
            assert not [i for i in imports(f) if i.startswith(("agentlanes._", "ccremote._"))], f.name


def test_only_connect_names_a_lane() -> None:
    """`Agents` and the TUI treat every lane alike: a new one is added in `_connect`."""
    lanes = {"ClaudeLane", "PaneLane", "FileLane", "CodexLane", "AgentknitLane",
             "AcpLane"}
    for f in (ROOT / "agentlanes" / "_agents.py", *(ROOT / "ccrtui").glob("*.py")):
        names = {n.id for n in ast.walk(ast.parse(f.read_text())) if isinstance(n, ast.Name)}
        assert not (names | {i.rpartition(".")[2] for i in imports(f)}) & lanes, f.name


@pytest.mark.parametrize("package", ["agentlanes", "ccrtui"])
def test_no_cycle_among_the_modules_of_a_package(package: str) -> None:
    files = {f"{package}.{f.stem}": f for f in (ROOT / package).glob("*.py")}
    assert files
    TopologicalSorter({m: imports(f) & files.keys() - {m} for m, f in files.items()}).prepare()


def test_the_old_names_of_library_modules_still_work() -> None:
    from agentlanes import _accounts, _restart
    from ccrtui import _accounts as old_accounts
    from ccrtui import _restart as old_restart
    assert old_restart.Fleet is _restart.Fleet
    for name in ("RemoteCredentials", "label_of", "scan"):
        assert getattr(old_accounts, name) is getattr(_accounts, name)
