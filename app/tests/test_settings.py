"""settings.toml and the setup wizard (humanboard/config.py, tools/wizard.py)."""
import pytest
from humanboard import config as config_mod


# ---- settings.toml -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("link,expected", [
    ("https://lichess.org/broadcast/example-open--open-a/AbCd1234", {"broadcast_id": "AbCd1234"}),
    ("lichess.org/broadcast/example-open--open-a/AbCd1234/", {"broadcast_id": "AbCd1234"}),
    ("https://lichess.org/broadcast/example-open--open-a/round-3/RnDm5678", {"round_id": "RnDm5678"}),
    ("https://lichess.org/broadcast/example-open--open-a/round-3/RnDm5678/GaMe0001#12", {"round_id": "RnDm5678"}),
    ("AbCd1234", {"broadcast_id": "AbCd1234"}),
])
def test_broadcast_links(link, expected):
    assert config_mod.parse_link(link) == expected


def test_bad_link_explains_what_to_paste():
    with pytest.raises(config_mod.SettingsError, match="copy the address"):
        config_mod.parse_link("https://lichess.org/study/xyz")


SETTINGS = """
[tournament]
name = "Example Open"
colour = "#123456"
group_label = "Open"
[broadcasts]
A = "https://lichess.org/broadcast/x/AbCd1234 boards 1-10"
B = "https://lichess.org/broadcast/x/AbCd1234 boards 11-20"
C = "EfGh5678"
[players]
unrated_rating = 1500
time_control = "60+30"
[website]
language = "hr"
domain = "https://live.example.org/"
embedded_in = "https://example.org, https://www.example.org"
[ai_coach]
enabled = "on"
daily_limit_usd = 10
"""


def test_settings_map_onto_the_internal_configuration():
    import tomllib
    cfg = config_mod._merge(config_mod.DEFAULTS, config_mod.from_settings(tomllib.loads(SETTINGS)))
    assert cfg["broadcasts"] == [{"broadcast_id": "AbCd1234", "groups": {"A": [1, 10], "B": [11, 20]}},
                                 {"broadcast_id": "EfGh5678", "group": "C"}]
    assert cfg["event"]["title"] == "Example Open" and cfg["event"]["group_label"] == "Open {group}"
    assert cfg["event"]["accent"] == "#123456" and cfg["event"]["language"] == "hr"
    assert cfg["rating"]["unrated"] == 1500 and cfg["time_control"] == {"base": 3600, "increment": 30}
    assert cfg["server"]["domain"] == "live.example.org" and cfg["server"]["trust_proxy"] is True
    assert cfg["server"]["embedded_in"] == ["https://example.org", "https://www.example.org"]
    assert cfg["ai_coach"]["enabled"] is True and cfg["ai_coach"]["daily_cap_usd"] == 10


@pytest.mark.parametrize("text,message", [
    ('[tournament]\ntitel = "X"', 'Unknown setting "titel"'),
    ('[tournamnet]\ntitle = "X"', "Unknown section"),
    ('[advanced.stockfish]\nnodes = 1', "Unknown section"),
    ('[tournament]\ncolour = "red"', "hex colour"),
    ('[broadcasts]\nA = "AbCd1234"\nB = "AbCd1234"', "boards of each group"),
    ('[players]\ntime_control = "1h"', 'should look like'),
    ('[ai_coach]\nenabled = "maybe"', '"on" or "off"'),
])
def test_settings_problems_are_explained(text, message):
    import tomllib
    with pytest.raises(config_mod.SettingsError, match=message):
        config_mod.from_settings(tomllib.loads(text))


def test_settings_file_errors(tmp_path):
    with pytest.raises(config_mod.SettingsError, match="setup wizard"):
        config_mod.load(str(tmp_path / "settings.toml"))
    bad = tmp_path / "settings.toml"
    bad.write_text('[tournament]\ntitle = "unclosed\n', encoding="utf-8")
    with pytest.raises(config_mod.SettingsError, match="quotes"):
        config_mod.load(str(bad))
    bad.write_text('[website]\nlanguage = "de"\n[broadcasts]\nA = "AbCd1234"\n', encoding="utf-8")
    with pytest.raises(config_mod.SettingsError, match='"auto" or one of'):
        config_mod.load(str(bad))


def wizard():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("wizard", Path(__file__).resolve().parent.parent / "tools" / "wizard.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    return w


def test_wizard_writes_settings_the_program_accepts():
    import tomllib
    w = wizard()
    cfg = config_mod.from_settings(tomllib.loads(w.render(w.EXAMPLE)))
    assert cfg["broadcasts"][0] == {"broadcast_id": "AbCd1234", "group": "A"}


def test_wizard_writes_demo_settings():
    import tomllib
    w = wizard()
    v = dict(w.EXAMPLE, **w.DEMO, demo=True)
    cfg = config_mod.from_settings(tomllib.loads(w.render(v)))
    assert cfg["demo"] == {"enabled": True, "games": "demo/nzc2026.pgn"} and "broadcasts" not in cfg
