import json
from pathlib import Path


def fixture_rules():
    return json.loads(Path(__file__).with_name("rules_fixture.json").read_text())
