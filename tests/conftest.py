"""Skip the Home Assistant tests when Home Assistant is not installed."""

import importlib.util

collect_ignore = (
    []
    if importlib.util.find_spec("pytest_homeassistant_custom_component")
    else ["ha"]
)
