"""Where the project files are."""
import os

# Database & JSON data file paths
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def project_path(*parts: str) -> str:
    """Return an absolute path inside the project folder, regardless of the current working directory."""
    return os.path.join(BASE_DIR, *parts)


# WORLD_BOT_DB lets tests and staging runs use a separate database file
DB_FILE = os.getenv("WORLD_BOT_DB") or project_path("database.db")
CONFIG_FILE = project_path("config.json")
PLAYTEST_CONFIG_FILE = project_path("config.playtest.json")
LEVELS_FILE = project_path("data", "levels.json")
QUESTS_FILE = project_path("data", "quests.json")
EVENTS_FILE = project_path("data", "events.json")
ITEMS_FILE = project_path("data", "items.json")
GATHERING_FILE = project_path("data", "gathering.json")
SEARCH_FILE = project_path("data", "search_pool.json")
BUILDINGS_FILE = project_path("data", "buildings.json")
CRAFTING_FILE = project_path("data", "crafting.json")
NPCS_FILE = project_path("data", "npcs.json")
ENEMIES_FILE = project_path("data", "enemies.json")
RARITIES_FILE = project_path("data", "rarities.json")
CLASSES_FILE = project_path("data", "classes.json")
BOSSES_FILE = project_path("data", "bosses.json")
DUNGEONS_FILE = project_path("data", "dungeons.json")
EXPEDITIONS_FILE = project_path("data", "expeditions.json")
PETS_FILE = project_path("data", "pets.json")
PET_SKILLS_FILE = project_path("data", "pet_skills.json")
PET_STAGES_FILE = project_path("data", "pet_stages.json")
ASSAULTS_FILE = project_path("data", "assaults.json")

# Static UI & visual asset directories (never suffix with _FILE: test_catalogs checks *_FILE against JSON catalogs)
ASSETS_DIR = project_path("assets")
FONTS_DIR = project_path("assets", "fonts")
UI_FRAMES_DIR = project_path("assets", "ui", "frames")
PET_ASSETS_DIR = project_path("assets", "pets")
NPC_ASSETS_DIR = project_path("assets", "npcs")
