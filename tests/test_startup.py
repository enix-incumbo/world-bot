"""The bot must load every cog and register its commands without connecting to Discord."""
import subprocess
import sys

import pytest

import core.config
import core.paths


@pytest.fixture
def isolated_modules():
    """load_extension re-executes the cogs: restore the originals so other tests are unaffected."""
    saved = {name: mod for name, mod in sys.modules.items() if name == "main" or name.startswith("cogs")}
    yield
    for name in [n for n in sys.modules if n == "main" or n.startswith("cogs")]:
        del sys.modules[name]
    sys.modules.update(saved)


async def test_all_cogs_load_and_register_commands(isolated_modules):
    from main import WorldBot

    bot = WorldBot()
    try:
        await bot._async_setup_hook()
        await bot.setup_hook()
        assert len(bot.extensions) == 16
        names = {c.name for c in bot.tree.get_commands()}
        expected = {"initialize", "profile", "slay", "bolt", "heal", "taunt", "assault", "explore", "expedition", "party", "quest", "craft"}
        assert expected <= names
    finally:
        await bot.close()


def test_project_does_not_depend_on_the_working_directory(tmp_path):
    code = f"import sys; sys.path.insert(0, {core.paths.BASE_DIR!r}); from core import config, paths; print(len(config.load_json(paths.ITEMS_FILE)))"
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) == len(core.config.load_json(core.paths.ITEMS_FILE)) > 0


def test_missing_and_corrupt_catalogs_are_logged(tmp_path, caplog):
    corrupt = tmp_path / "broken.json"
    corrupt.write_text("{", encoding="utf-8")
    assert core.config.load_json(str(corrupt)) == {}
    assert core.config.load_json(str(tmp_path / "missing.json")) == {}
    assert "corrupt" in caplog.text and "not found" in caplog.text
