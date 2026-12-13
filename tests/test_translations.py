import json
import re
from pathlib import Path

# Home Assistant hassfest: [a-z0-9-_]+, not starting/ending with - or _,
# and no empty segments (so not `curve_-30`).
_TRANSLATION_KEY = re.compile(r"^[a-z0-9]+(?:[_-][a-z0-9]+)*$")


TRANSLATIONS_DIR = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "qvantum"
    / "translations"
)


def _key_paths(node: object, prefix: str = "") -> set[str]:
    """Return the dotted path of every key, including intermediate dicts."""
    paths: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            paths.add(path)
            paths.update(_key_paths(value, path))
    return paths


def test_every_curve_term_switch_is_labelled_and_explained():
    """A switch with no helper text is a switch nobody can act on.

    The options dialog builds its curve-term switches from the `CONF_CURVE_*`
    constants; the label lives in `options.step.init.data` and the sentence
    under it in `data_description`. #587 added `curve_room_integral_term` with a
    label and no description, and the locale-parity test below cannot see that —
    it compares each locale against English, so a key missing from *all* of them
    is consistent.

    The constants are the source of truth, so a new switch fails here until both
    strings exist.
    """
    from custom_components.qvantum import const

    base = json.loads((TRANSLATIONS_DIR / "en.json").read_text(encoding="utf-8"))
    step = base["options"]["step"]["init"]
    switches = sorted(
        value for name, value in vars(const).items() if name.startswith("CONF_CURVE_")
    )

    assert switches, "the CONF_CURVE_* constants disappeared"
    for switch in switches:
        assert switch in step["data"], f"{switch} has no label"
        assert switch in step["data_description"], f"{switch} has no description"


def test_translation_key_structure_matches_english():
    """Every locale must expose the same key structure as English.

    Home Assistant falls back to English for missing keys, so drift is easy
    to miss until a user sees an untranslated entity. Comparing the full set
    of key paths catches added, removed, and renamed keys for every locale.
    """
    base = json.loads((TRANSLATIONS_DIR / "en.json").read_text(encoding="utf-8"))
    expected = _key_paths(base)
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        if path.name == "en.json":
            continue
        actual = _key_paths(json.loads(path.read_text(encoding="utf-8")))
        assert not (missing := sorted(expected - actual)), (
            f"{path.name}: missing keys {missing}"
        )
        assert not (extra := sorted(actual - expected)), (
            f"{path.name}: unexpected keys {extra}"
        )


def test_danish_and_czech_translations_are_available():
    expected_strings = {
        "da": {
            "config_title": "Qvantum varmepumpe",
            "powertotal": "Samlet effekt",
            "smart_dhw_control_status": "Smart DHW-styringsstatus",
            "hp_status_name": "Varmepumpestatus",
            "hp_status_defrosting": "Afrimning",
        },
        "cs": {
            "config_title": "Qvantum tepelné čerpadlo",
            "powertotal": "Celkový výkon",
            "smart_dhw_control_status": "Stav řízení Smart DHW",
            "hp_status_name": "Stav tepelného čerpadla",
            "hp_status_defrosting": "Odmrazování",
        },
        "fi": {
            "config_title": "Qvantum lämpöpumppu",
            "powertotal": "Kokonaisteho",
            "smart_dhw_control_status": "Älykkään käyttöveden ohjaustila",
            "hp_status_name": "Lämpöpumpun tila",
            "hp_status_defrosting": "Sulatus",
        },
    }

    for locale, expected in expected_strings.items():
        path = TRANSLATIONS_DIR / f"{locale}.json"
        assert path.exists(), f"Missing translation file for {locale}"

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["config"]["title"] == expected["config_title"]
        assert data["entity"]["sensor"]["powertotal"]["name"] == expected["powertotal"]
        assert (
            data["entity"]["sensor"]["smart_dhw_control_status"]["name"]
            == expected["smart_dhw_control_status"]
        )
        assert data["entity"]["sensor"]["hp_status"]["name"] == expected["hp_status_name"]
        assert data["entity"]["sensor"]["hp_status"]["state"]["1"] == expected["hp_status_defrosting"]
        assert "cloud" in data["config"]["step"]["user"]["menu_options"]
        assert "modbus" in data["config"]["step"]["user"]["menu_options"]


def test_runtime_sensor_translations_exist_in_all_locales():
    """Input registers 88-90 have a sensor name in every locale."""
    keys = (
        "compressor_run_time",
        "compressor_starts",
        "ventilation_fan_run_time",
    )
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        sensors = data["entity"]["sensor"]
        for key in keys:
            assert sensors[key]["name"], f"{path.name} missing {key}"


def test_filter_calendar_translation_exists_in_all_locales():
    """The Modbus-only filter calendar has a name in every locale."""
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        name = data["entity"]["calendar"]["ventilation_filter_due"]["name"]
        assert name, f"{path.name} missing filter calendar name"


def test_alarm_translations_exist_in_all_locales():
    """Modbus alarm entities have names and device-automation strings."""
    sensor_keys = (
        "active_alarms",
        "alarm_1_code",
        "alarm_2_code",
        "alarm_3_code",
        "alarm_4_code",
        "alarm_5_code",
    )
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        sensors = data["entity"]["sensor"]
        for key in sensor_keys:
            assert sensors[key]["name"], f"{path.name} missing {key}"
        assert data["entity"]["binary_sensor"]["alarm_active"]["name"], path.name
        assert data["device_automation"]["trigger_type"]["alarm_active"], path.name
        assert data["device_automation"]["condition_type"]["is_alarm_active"], path.name


def test_dhw_device_automation_translations_exist_in_all_locales():
    """DHW device triggers and conditions have strings in every locale."""
    trigger_keys = ("dhw_shower_started", "dhw_tank_low", "extra_dhw_finished")
    condition_keys = (
        "is_dhw_shower_active",
        "is_dhw_tank_low",
        "is_extra_dhw_active",
    )
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        triggers = data["device_automation"]["trigger_type"]
        conditions = data["device_automation"]["condition_type"]
        for key in trigger_keys:
            assert triggers[key], f"{path.name} missing {key}"
        for key in condition_keys:
            assert conditions[key], f"{path.name} missing {key}"


def _entity_translation_keys(node: object, path: str = "entity") -> list[str]:
    """Yield translation-key path segments under entity.<domain>."""
    keys: list[str] = []
    if not isinstance(node, dict):
        return keys
    for key, value in node.items():
        child = f"{path}.{key}"
        if path.count(".") >= 1:
            keys.append(key)
        keys.extend(_entity_translation_keys(value, child))
    return keys


def test_entity_translation_keys_match_hassfest():
    """Entity translation keys must be valid hassfest identifiers."""
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for key in _entity_translation_keys(data.get("entity", {})):
            assert _TRANSLATION_KEY.match(key), (
                f"{path.name}: invalid translation key {key!r}"
            )


def test_heating_curve_translations_exist_in_all_locales():
    """Heating curve select/number names exist in every locale."""
    keys_number = (
        "temp_compensation_curve",
        "curve_minus_30",
        "curve_minus_20",
        "curve_minus_10",
        "curve_0",
        "curve_10",
        "curve_20",
        "curve_30",
    )
    # Holding 23 is the Auto curve number (datasheet: Temperature
    # compensation curve heating). User-defined points keep a short
    # "Heating curve N: temp" label in Qvantum app order (+30 … -30).
    compensation_names = {
        "en": "Temperature compensation curve",
        "sv": "Temperaturkompensationskurva",
        "de": "Temperaturkompensationskurve",
        "da": "Temperaturkompensationskurve",
        "fi": "Lämpötilakompensaatiokäyrä",
        "fr": "Courbe de compensation de température",
        "es": "Curva de compensación de temperatura",
        "nl": "Temperatuurcompensatiecurve",
        "pl": "Krzywa kompensacji temperatury",
        "cs": "Teplotní kompenzační křivka",
        "hu": "Hőmérséklet-kompenzációs görbe",
    }
    point_bases = {
        "en": "Heating curve",
        "sv": "Värmekurva",
        "de": "Heizkurve",
        "da": "Varmekurve",
        "fi": "Lämmityskäyrä",
        "fr": "Courbe de chauffage",
        "es": "Curva de calefacción",
        "nl": "Stooklijn",
        "pl": "Krzywa grzewcza",
        "cs": "Topná křivka",
        "hu": "Fűtési görbe",
    }
    curve_point_suffixes = {
        "curve_30": " 1: 30°C",
        "curve_20": " 2: 20°C",
        "curve_10": " 3: 10°C",
        "curve_0": " 4: 0°C",
        "curve_minus_10": " 5: -10°C",
        "curve_minus_20": " 6: -20°C",
        "curve_minus_30": " 7: -30°C",
    }
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        locale = path.stem
        select = data["entity"]["select"]["curve_type_heating"]
        assert select["name"], f"{path.name} missing curve_type_heating"
        assert select["state"]["0"], f"{path.name} missing Auto"
        assert select["state"]["1"], f"{path.name} missing User defined"
        numbers = data["entity"]["number"]
        for key in keys_number:
            assert numbers[key]["name"], f"{path.name} missing {key}"
        assert numbers["temp_compensation_curve"]["name"] == compensation_names[locale], (
            f"{path.name} holding 23 name"
        )
        base = point_bases[locale]
        for key, suffix in curve_point_suffixes.items():
            assert numbers[key]["name"] == f"{base}{suffix}", (
                f"{path.name} {key} should be {base}{suffix!r}"
            )


def test_released_translations_mean_permitted():
    """Released flags mean the function is permitted, not that it is running."""
    en = json.loads((TRANSLATIONS_DIR / "en.json").read_text(encoding="utf-8"))
    sv = json.loads((TRANSLATIONS_DIR / "sv.json").read_text(encoding="utf-8"))
    de = json.loads((TRANSLATIONS_DIR / "de.json").read_text(encoding="utf-8"))

    assert en["entity"]["binary_sensor"]["heatingreleased"]["name"] == "Heating permitted"
    assert en["entity"]["sensor"]["heatingreleased"]["name"] == "Heating permitted"
    assert sv["entity"]["binary_sensor"]["heatingreleased"]["name"] == "Värme tillåten"
    assert de["entity"]["binary_sensor"]["heatingreleased"]["name"] == "Heizung freigegeben"
    assert en["entity"]["binary_sensor"]["wifi_connected"]["name"] == "Wi-Fi connected"
    assert en["entity"]["binary_sensor"]["cloud_connected"]["name"] == "Cloud connected"


def test_config_flow_strings_are_localized():
    """Non-English locales must keep localized config abort/error/title strings."""
    en = json.loads((TRANSLATIONS_DIR / "en.json").read_text(encoding="utf-8"))
    en_abort = en["config"]["abort"]["already_configured"]
    en_error = en["config"]["error"]["cannot_connect"]
    en_user_title = en["config"]["step"]["user"]["title"]

    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        if path.name == "en.json":
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["config"]["abort"]["already_configured"] != en_abort, path.name
        assert data["config"]["error"]["cannot_connect"] != en_error, path.name
        assert data["config"]["step"]["user"]["title"] != en_user_title, path.name
        assert data["config"]["step"]["user"]["menu_options"]["cloud"]
        assert data["config"]["step"]["user"]["menu_options"]["modbus"]


def test_reconfigure_and_reauth_have_data_descriptions():
    """H19: reconfigure/reauth/options steps describe their fields too."""
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        step = data["config"]["step"]
        assert step["reconfigure_modbus"]["data_description"]["modbus_write"], path.name
        assert step["reauth_confirm"]["data_description"]["username"], path.name
        assert step["reauth_confirm"]["data_description"]["password"], path.name
        assert data["options"]["step"]["init"]["data_description"]["scan_interval"], (
            path.name
        )


def test_adaptive_curve_entity_names_share_one_prefix_per_locale():
    """Every curve entity must be named after the same feature.

    A single sensor named "Anpassad värmekurva" while its siblings say "Adaptiv
    värmekurva" reads like a different integration's entity in the UI. The prefix
    is locale-specific prose, so it cannot be checked structurally — compare the
    text before the separator instead, in every locale.
    """
    separator = re.compile(r"\s*:\s*")
    failures: list[str] = []
    for path in sorted(TRANSLATIONS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        prefixes: dict[str, set[str]] = {}
        # Every platform: the family spans sensors, the control switch and, in
        # some locales, select/number entities. A guard that only reads
        # entity.sensor cannot see the switch drift away from the rest.
        for platform, entries in data.get("entity", {}).items():
            if not isinstance(entries, dict):
                continue
            for key, value in entries.items():
                if not key.startswith("adaptive_curve_"):
                    continue
                # The seven point sensors carry an index in their prefix
                # ("… curve 1"), so only the feature-level ones are comparable.
                if re.search(r"adaptive_curve_(minus_)?\d+", key):
                    continue
                name = value.get("name") if isinstance(value, dict) else None
                if not isinstance(name, str):
                    continue
                prefix = separator.split(name, maxsplit=1)[0]
                prefixes.setdefault(prefix, set()).add(f"{platform}.{key}")
        if len(prefixes) > 1:
            failures.append(f"{path.name}: {dict(prefixes)}")
    assert not failures, "inconsistent adaptive-curve prefixes: " + "; ".join(failures)


#: Week words per locale, matched anywhere in the string: Polish and Dutch
#: inflect them inside a compound ("Cotygodniowe", "wekelijkse"), which a
#: leading word boundary would miss. The dict is also the shipped-locale list,
#: so a new translation has to declare its words instead of silently skipping
#: the guard.
_WEEK_WORDS = {
    "cs": r"týden|týdn",
    "da": r"ugent",
    "de": r"woche|wöchent",
    "en": r"week",
    "es": r"semana",
    "fi": r"\bviiko",
    "fr": r"hebdo",
    # Hungarian "heti"/"hetente" (weekly) needs the boundary: Finnish "heti"
    # means *immediately*, so the stem is only read in hu.json.
    "hu": r"\bheti|\bhetente",
    "nl": r"wekelij|week",
    "pl": r"tygodni|tydzie",
    "sv": r"vecko|vecka",
}


def test_the_telemetry_cadence_is_not_stated_as_weekly():
    """The upload interval is five days; a locale that says weekly lies.

    #637 moved `UPLOAD_INTERVAL` to five days and updated only English, so ten
    locales promised a weekly upload. Key parity cannot see this (the keys are
    identical) and the cadence is prose, so this is the cheap text guard: it
    does not prove a locale is right, only that the known regression is not
    back. Scoped to the telemetry strings so an unrelated "week" stays legal.
    """
    paths = (
        ("options", "step", "init", "data_description", "telemetry"),
        ("services", "telemetry_upload", "description"),
        ("issues", "telemetry_consent", "fix_flow", "step", "init", "description"),
        ("issues", "telemetry_consent", "fix_flow", "step", "grant", "description"),
    )
    locale_files = sorted(TRANSLATIONS_DIR.glob("*.json"))
    assert {path.stem for path in locale_files} == set(_WEEK_WORDS), (
        "a locale was added or removed: declare its week words in _WEEK_WORDS"
    )
    for path in locale_files:
        pattern = re.compile(_WEEK_WORDS[path.stem], re.IGNORECASE)
        data = json.loads(path.read_text(encoding="utf-8"))
        for keys in paths:
            node: object = data
            for key in keys:
                node = node.get(key) if isinstance(node, dict) else None
            if not isinstance(node, str):
                continue
            assert not pattern.search(node), (
                f"{path.name} {'.'.join(keys)} still promises a weekly "
                f"upload: {node!r}"
            )
