"""docs/settings.md lists every setting the server accepts, so the reference cannot fall behind the code."""
from pathlib import Path

from routers.schemas import SettingsRequest

DOC = Path(__file__).resolve().parents[2] / "docs" / "settings.md"


def test_every_setting_is_documented():
    text = DOC.read_text(encoding="utf-8")
    missing = sorted(name for name in SettingsRequest.model_fields if f"`{name}`" not in text)
    assert missing == [], f"add these settings to docs/settings.md: {missing}"
