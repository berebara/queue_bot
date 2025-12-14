import os

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = list(map(int, os.getenv("ADMIN_IDS").split(",")))
DATABASE_PATH = os.getenv("DATABASE_PATH", "data/queues.db")
DEFAULT_REGISTRATION_HOURS = 8