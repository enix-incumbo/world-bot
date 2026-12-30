"""Each layer may use only the ones below it: cogs -> services -> models -> core."""
import ast
from pathlib import Path

import pytest

import core.paths

ROOT = Path(core.paths.BASE_DIR)
LAYERS = ["core", "models", "services", "cogs"]


@pytest.mark.parametrize("layer", LAYERS)
def test_a_layer_never_imports_from_the_ones_above(layer):
    above = LAYERS[LAYERS.index(layer) + 1:]
    broken = []
    for path in (ROOT / layer).glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            modules = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names] if isinstance(node, ast.Import) else []
            broken += [f"{path.name}:{node.lineno} {m}" for m in modules if m.split(".")[0] in above]
    assert broken == []


def test_cogs_do_not_import_each_other():
    """What two cogs share belongs to services/."""
    assert [p.name for p in (ROOT / "cogs").glob("*.py") if "from cogs" in p.read_text(encoding="utf-8")] == []
