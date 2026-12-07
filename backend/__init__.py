"""Load site configuration before starting the web or worker process."""

from pathlib import Path

from dotenv import load_dotenv


load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False, encoding="utf-8-sig")

__version__ = "0.1.0"
