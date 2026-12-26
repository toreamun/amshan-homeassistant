"""Tests for the texts of the forms, progress, errors and aborts."""

import json
import logging
from pathlib import Path
import re
from typing import Any

import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import MqttMockHAClient

from custom_components.amshan import config_flow
from custom_components.amshan.config_flow import input_errors
from custom_components.amshan.connecting import CONNECT_TIMEOUT, connection_name
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_MQTT_TOPICS,
    CONF_SERIAL_PORT,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
    ConnectionType,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, section
from homeassistant.helpers import translation
from homeassistant.setup import async_setup_component

from . import KAIFA_LONG, LANGUAGES, tcp_data, translations
from .flow import (
    MENU_OPTIONS,
    async_form,
    async_mqtt_flow,
    async_network_flow,
    serial_config,
)


def _error_texts(language: str) -> dict[str, str]:
    """Return the error texts of the config flow in the language."""
    texts: dict[str, str] = translations(language)["config"]["error"]
    return texts


@pytest.mark.parametrize("language", LANGUAGES)
def test_serial_errors_have_a_text_in_each_language(language: str) -> None:
    """Each language has the same errors, and names the group for the port."""
    texts = _error_texts(language)

    assert set(texts) == set(_error_texts("en"))
    assert all(texts.values())
    assert "dialout" in texts["serial_permission_denied"]


@pytest.mark.parametrize("language", LANGUAGES)
def test_each_menu_option_has_a_label_and_a_description(language: str) -> None:
    """Each choice of the menu has a label and a description in each language."""
    step = translations(language)["config"]["step"]["user"]

    assert list(step["menu_options"]) == MENU_OPTIONS
    assert all(step["menu_options"].values())
    assert list(step["menu_option_descriptions"]) == MENU_OPTIONS
    assert all(step["menu_option_descriptions"].values())


def test_every_error_of_the_config_flow_has_a_text() -> None:
    """Each error the config flow can show has a text."""
    texts = _error_texts("en")

    assert set(config_flow.FormError) <= set(texts)
    assert re.findall(r"\d+", texts["voluptuous_baudrate"]) == ["50", "4000000"]


@pytest.mark.parametrize(
    ("connection_type", "user_input", "field", "error"),
    [
        (
            ConnectionType.SERIAL,
            {CONF_SERIAL_PORT: None},
            CONF_SERIAL_PORT,
            "voluptuous_serial_port",
        ),
        (
            ConnectionType.SERIAL,
            {CONF_SERIAL_PORT: "/dev/ttyUSB0", "baudrate": 1},
            # The section, as the form shows no error of a field inside it
            "advanced",
            "voluptuous_baudrate",
        ),
        (
            ConnectionType.NETWORK,
            {CONF_TCP_HOST: "not a host", CONF_TCP_PORT: 3001},
            CONF_TCP_HOST,
            "voluptuous_host",
        ),
        (
            ConnectionType.NETWORK,
            {CONF_TCP_HOST: "192.0.2.10", CONF_TCP_PORT: 0},
            CONF_TCP_PORT,
            "voluptuous_port",
        ),
        (
            ConnectionType.MQTT,
            {CONF_MQTT_TOPICS: None},
            CONF_MQTT_TOPICS,
            "voluptuous_mqtt_topics",
        ),
    ],
    ids=["serial-port", "baudrate", "host", "tcp-port", "mqtt-topics"],
)
def test_every_field_error_of_the_schema_has_a_text(
    connection_type: ConnectionType, user_input: dict[str, Any], field: str, error: str
) -> None:
    """An invalid field of each connection type gets an error that has a text.

    The serial port and the TCP port have the same key, but not the same text.
    """
    assert input_errors(connection_type, user_input) == {field: error}
    assert error in _error_texts("en")


@pytest.mark.parametrize("language", LANGUAGES)
def test_parity_description_tells_what_is_tried(language: str) -> None:
    """Each parity is named, and P1 uses none."""
    parity = translations(language)["config"]["step"]["serial_connection"]["sections"][
        "advanced"
    ]["data_description"]["parity"]

    assert all(f"({option})" in parity for option in ("E", "N", "O"))
    assert "P1" in parity


@pytest.mark.parametrize("language", LANGUAGES)
def test_serial_form_has_texts_for_the_section_and_the_parity(language: str) -> None:
    """The section has a description, and each parity a name.

    The name and description of each field are checked for all forms together.
    """
    step = translations(language)["config"]["step"]["serial_connection"]

    assert step["sections"]["advanced"]["description"]
    parity = translations(language)["selector"]["parity"]["options"]
    assert sorted(parity) == ["auto", "e", "n", "o"]
    assert all(parity.values())


@pytest.mark.parametrize("language", LANGUAGES)
def test_each_parity_of_the_form_has_a_text(language: str) -> None:
    """The options of the parity in the form are the keys of their texts.

    The baud rate has none: its field shows the value, not the text, and its
    options are shown as they are.
    """
    section = config_flow.SERIAL_SCHEMA.schema[
        next(k for k in config_flow.SERIAL_SCHEMA.schema if k == "advanced")
    ]
    fields = {str(k): v for k, v in section.schema.schema.items()}

    texts = translations(language)["selector"]
    assert sorted(fields["parity"].config["options"]) == sorted(
        texts["parity"]["options"]
    )
    assert "translation_key" not in fields["baudrate"].config
    assert "baudrate" not in texts


@pytest.mark.parametrize("language", LANGUAGES)
def test_options_of_the_selectors_have_keys_that_hassfest_takes(language: str) -> None:
    """The key of an option is lower case, as hassfest checks.

    Hassfest refuses the translations otherwise: «Invalid translation key 'N',
    need to be [a-z0-9-_]+ and cannot start or end with a hyphen or underscore».
    """
    selectors = translations(language)["selector"]

    keys = [key for s in selectors.values() for key in s.get("options", {})]
    assert keys
    assert all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-_]*[a-z0-9])?", key) for key in keys)


async def _async_forms(hass: HomeAssistant) -> dict[tuple[str, str], probatio.Schema]:
    """Return the schema of each form of the config and options flows."""
    forms = {}
    for step in ("serial_connection", "network_connection", "hass_mqtt_connection"):
        result = await async_form(hass, step)
        assert result["step_id"] == step
        forms["config", step] = result["data_schema"]

    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    forms["options", result["step_id"]] = result["data_schema"]
    return forms


# Fields of the serial form whose value tells all there is, by step and section.
# The description of the section says what the defaults are chosen for.
FIELDS_WITHOUT_DESCRIPTION = {
    ("config", "serial_connection", "advanced"): {
        "bytesize",
        "stopbits",
        "xonxoff",
        "rtscts",
        "dsrdtr",
    },
}


@pytest.mark.usefixtures("mqtt_mock")
async def test_every_field_of_the_forms_has_a_name_and_a_description(
    hass: HomeAssistant,
) -> None:
    """Each field, also in a section, has a name and a description in each language.

    The fields are taken from the forms, so a new field without texts is found. The
    fields in FIELDS_WITHOUT_DESCRIPTION have a name and no description.
    """
    forms = await _async_forms(hass)

    missing = []
    for language in LANGUAGES:
        translated = translations(language)
        for (flow, step), schema in forms.items():
            texts = translated[flow]["step"][step]
            for key, value in schema.schema.items():
                if isinstance(value, section):
                    in_section = texts.get("sections", {}).get(str(key), {})
                    if not in_section.get("name"):
                        missing.append(f"{language} {flow} {step} {key}: name")
                    fields = [(in_section, str(k)) for k in value.schema.schema]
                    without = FIELDS_WITHOUT_DESCRIPTION.get((flow, step, str(key)))
                else:
                    fields = [(texts, str(key))]
                    without = None
                for where, field in fields:
                    if not where.get("data", {}).get(field):
                        missing.append(f"{language} {flow} {step} {field}: data")
                    descriptions = where.get("data_description", {})
                    if without and field in without:
                        if field in descriptions:
                            missing.append(
                                f"{language} {flow} {step} {field}: has a description"
                            )
                    elif not descriptions.get(field):
                        missing.append(
                            f"{language} {flow} {step} {field}: data_description"
                        )

    assert not missing


def test_each_phase_of_the_progress_has_a_text_with_its_placeholders() -> None:
    """Each language has a text for each phase, with the placeholders it is given."""
    phases = [
        config_flow.first_phase(
            ConnectionType.SERIAL, {CONF_SERIAL_PORT: "/dev/ttyUSB0"}
        ),
        config_flow.first_phase(ConnectionType.MQTT, {CONF_MQTT_TOPICS: "han/a"}),
        config_flow._wait_for_data("/dev/ttyUSB0"),  # noqa: SLF001
        config_flow._wait_for_meter_id("Kaifa"),  # noqa: SLF001
    ]

    wrong = []
    for language in LANGUAGES:
        texts = translations(language)["config"]["progress"]
        for phase in phases:
            text = texts.get(phase.action, "")
            if set(re.findall(r"{(\w+)}", text)) != set(phase.placeholders):
                wrong.append(f"{language} {phase.action}: {text!r}")

    assert not wrong


def test_reading_the_meter_has_a_title_in_each_language() -> None:
    """The progress step has a title of its own, not only the integration's name."""
    missing = [
        language
        for language in LANGUAGES
        if not translations(language)["config"]["step"]
        .get("read_meter", {})
        .get("title")
    ]

    assert not missing


def test_bit_fields_have_norwegian_names() -> None:
    """Data bits and stop bits have Norwegian plurals in Bokmål."""
    names = translations("nb")["config"]["step"]["serial_connection"]["sections"][
        "advanced"
    ]["data"]

    assert (names["bytesize"], names["stopbits"]) == ("Databiter", "Stoppbiter")


@pytest.mark.parametrize("language", LANGUAGES)
def test_serial_port_description_tells_of_esphome_and_the_urls(language: str) -> None:
    """The list also has ESPHome devices, and a port can be a device or a URL."""
    port = translations(language)["config"]["step"]["serial_connection"][
        "data_description"
    ]["port"]

    assert "ESPHome" in port
    assert "/dev/ttyUSB0" in port
    assert "socket://" in port
    assert "rfc2217://" in port


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        (
            "esphome://192.0.2.20:6053/?port_name=han&key=SECRET",
            "`esphome://192.0.2.20:6053/",
        ),
        ("rfc2217://user:SECRET@192.0.2.20:3001", "`rfc2217://"),
    ],
    ids=["key", "password"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_abort_for_the_same_meter_names_its_entry_and_connection(
    hass: HomeAssistant, port: str, shown: str
) -> None:
    """The abort tells where the meter is set up, without the secrets of the URL."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa MA304H3E (serial)",
        unique_id="kaifa-ma304h3e-7359992890941742",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: serial_config(port),
        },
    ).add_to_hass(hass)

    result = await async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    placeholders = result["description_placeholders"]
    assert placeholders["title"] == "Kaifa MA304H3E (serial)"
    assert placeholders["connection"].startswith(shown)
    assert placeholders["connection"].endswith("`")
    assert "SECRET" not in placeholders["connection"]


@pytest.mark.parametrize(
    ("topics", "shown"),
    [
        ("han/meter", "MQTT `han/meter`"),
        ("han/meter,han/other", "MQTT `han/meter`, `han/other`"),
    ],
    ids=["one", "two"],
)
@pytest.mark.usefixtures("skip_entry_setup")
async def test_abort_for_topics_in_use_names_the_topics(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    topics: str,
    shown: str,
) -> None:
    """The connection of an MQTT entry is its topics, said to be MQTT.

    MQTT is the same word in each language, so it can be in the placeholder.
    """
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa (mqtt)",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.MQTT.value,
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: topics},
        },
    ).add_to_hass(hass)

    result = await async_mqtt_flow(hass, topics.split(","))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    assert result["description_placeholders"] == {
        "title": "Kaifa (mqtt)",
        "connection": shown,
    }


ABORT_REASONS = (
    config_flow.AbortReason.ALREADY_CONFIGURED,
    config_flow.AbortReason.CONNECTION_IN_USE,
    config_flow.AbortReason.METER_NEEDS_OWN_CONNECTION,
)


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("reason", ABORT_REASONS)
def test_each_abort_has_a_text_with_the_entry_and_its_connection(
    language: str, reason: str
) -> None:
    """Each language has a text for each abort, with the title and connection.

    The connection comes in backticks, as the frontend shows the abort as markdown
    and a port or topic can have characters that markdown would use.
    """
    text = translations(language)["config"]["abort"][reason]

    assert set(re.findall(r"{(\w+)}", text)) == {"title", "connection"}
    assert "`" not in text


@pytest.mark.parametrize("language", LANGUAGES)
async def test_home_assistant_takes_the_texts(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, language: str
) -> None:
    """Home Assistant drops a text it cannot parse, and logs an error.

    It parses the texts as Python format strings, so they cannot have the select
    of the ICU message format that the frontend could have formatted.
    """
    await async_setup_component(hass, "homeassistant", {})

    texts = await translation.async_get_translations(hass, language, "config", [DOMAIN])

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    abort = f"component.{DOMAIN}.config.abort."
    assert {key for key in texts if key.startswith(abort)} == {
        abort + reason
        for reason in (
            *ABORT_REASONS,
            config_flow.AbortReason.WRONG_METER,
            config_flow.AbortReason.RESTART_NEEDED,
            config_flow.AbortReason.CANNOT_MIGRATE,
            config_flow.AbortReason.RECONFIGURED,
            config_flow.AbortReason.CONNECTION_UNCHANGED,
        )
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_long_texts_have_a_line_for_each_thing(language: str) -> None:
    """A text that tells what happened and then why has a line for each.

    The frontend shows progress and aborts as markdown with line breaks.
    """
    config = translations(language)["config"]

    assert "\n" in config["progress"]["wait_for_meter_id"]
    # The second line tells how long it waits
    assert "\n" in config["progress"]["wait_for_data"]
    assert "\n" in config["step"]["hass_mqtt_connection"]["description"]
    assert config["step"]["network_connection"]["description"].count("\n") >= 2
    for reason in ("connection_in_use", "meter_needs_own_connection"):
        assert "\n" in config["abort"][reason], reason


@pytest.mark.parametrize("language", LANGUAGES)
def test_error_texts_tell_what_to_do(language: str) -> None:
    """The errors of reading and connecting say what to check, not only what failed.

    The title of the MQTT step has no (s) or (r) for a plural.
    """
    errors = _error_texts(language)

    assert "HAN" in errors["timeout_read_messages"]
    assert "MQTT" in errors["timeout_read_messages"]
    assert f"{CONNECT_TIMEOUT:g}" in errors["timeout_connect"]
    # The name is checked by the schema: this error is a name that is not found
    assert "DNS" not in errors["host_check"]
    mqtt = translations(language)["config"]["step"]["hass_mqtt_connection"]
    assert "(" not in mqtt["title"]

    # JSON from a reader is skipped, so the reader must send the raw data
    assert "JSON" in mqtt["description"]
    assert "JSON" in errors["timeout_read_messages"]

    # Shown on the folded section, so it begins with the field
    advanced = translations(language)["config"]["step"]["serial_connection"]
    baudrate = advanced["sections"]["advanced"]["data"]["baudrate"]
    assert baudrate.lower() in errors["voluptuous_baudrate"].lower()
    assert not errors["voluptuous_baudrate"].startswith(("Må", "Must", "Måste"))

    # The URL type tells whether the settings are used, not what is at the end
    assert "socket://" in advanced["sections"]["advanced"]["description"]
    assert "tcp://" in advanced["sections"]["advanced"]["description"]

    # A serial proxy of ESPHome is chosen in the list, not typed as a URL
    assert "ESPHome" in errors["serial_unsupported_url"]

    # Whole numbers, said the same way as the baud rate
    assert "65535" in errors["voluptuous_port"]
    assert "(" not in errors["voluptuous_port"]
    assert "IP-address" not in errors["voluptuous_host"]
    assert "DNS" not in errors["voluptuous_host"]

    # A wildcard is a whole level of the topic, and # is the last: # and +/a are
    # valid, so a slash on each side is not the rule
    assert "#" in errors["invalid_subscribe_topic"]
    assert not errors["invalid_subscribe_topic"].endswith("/")

    # A port that is typed in is not chosen in the list again
    assert not errors["serial_exception_errno_2"].endswith(("lista", "list", "listan"))

    # The group is the usual way to the port, not the only one
    usually = {
        "nb": "vanligvis",
        "nn": "vanlegvis",
        "en": "usually",
        "sv": "vanligtvis",
        "da": "normalt",
    }
    assert usually[language] in errors["serial_permission_denied"]

    # The network choice is not taken for a serial port over the network
    menu = translations(language)["config"]["step"]["user"]["menu_options"]
    assert "TCP" in menu["network_connection"]


def test_nynorsk_uses_a_infinitive_and_vert() -> None:
    """Nynorsk uses a-infinitive and the passive with vert.

    No kople, vere, blir or bruker, and not the Bokmål word Tidsavbrudd. The
    titles are nouns, as the a-infinitive Kopla til would read as an order.
    """
    text = json.dumps(translations("nn"), ensure_ascii=False)

    assert not re.findall(r"\b(?:[Kk]ople|vere|blir|bruker|Tidsavbrudd)\b", text)
    steps = translations("nn")["config"]["step"].values()
    assert not [step["title"] for step in steps if step["title"].startswith("Kopla")]


def test_swedish_names_the_oss_chip_by_its_name() -> None:
    """OSS-brikken is a name, not a word to translate."""
    advanced = translations("sv")["config"]["step"]["serial_connection"]["sections"]
    baudrate = advanced["advanced"]["data_description"]["baudrate"]

    assert "OSS-brikken" in baudrate


def test_swedish_mqtt_title_is_swedish() -> None:
    """The Swedish verb is prenumerera, and topics are ämnen."""
    title = translations("sv")["config"]["step"]["hass_mqtt_connection"]["title"]

    assert title == "Prenumerera på MQTT-ämnen"


@pytest.mark.parametrize(
    ("readme", "language", "section"),
    [
        ("README.no.md", "nb", "URL-typen må passe"),
        ("README.md", "en", "The URL type must match"),
    ],
)
def test_readme_quotes_the_errors_as_the_setup_shows_them(
    readme: str, language: str, section: str
) -> None:
    """The README quotes the beginning of the errors of a wrong ser2net URL type."""
    text = (Path(__file__).parents[1] / readme).read_text(encoding="utf-8")
    errors = _error_texts(language)
    assert section in text
    quoted = re.findall(r'[«"]([^»"]+)[»"]', text.split(section)[1])

    assert errors["cannot_connect"].startswith(quoted[0])
    assert errors["timeout_read_messages"].startswith(quoted[1])


@pytest.mark.parametrize(
    ("readme", "language"), [("README.no.md", "nb"), ("README.md", "en")]
)
@pytest.mark.parametrize(
    "error", ["timeout_read_messages", "unreadable_data", "serial_exception_errno_2"]
)
def test_readme_troubleshooting_quotes_the_errors(
    readme: str, language: str, error: str
) -> None:
    """The troubleshooting starts each point with the error as the setup shows it."""
    text = (Path(__file__).parents[1] / readme).read_text(encoding="utf-8")
    first_sentence = _error_texts(language)[error].split(".")[0]
    heading = {"en": "## Troubleshooting", "nb": "## Feilsøking"}[language]
    assert heading in text
    section = text.split(heading)[1].split("\n## ")[0]

    assert f"- **«{first_sentence}»" in section or f'- **"{first_sentence}"' in section


@pytest.mark.parametrize(
    ("readme", "language"), [("README.no.md", "nb"), ("README.md", "en")]
)
def test_readme_names_the_options_as_the_form_shows_them(
    readme: str, language: str
) -> None:
    """The table of options uses the names of the fields."""
    text = (Path(__file__).parents[1] / readme).read_text(encoding="utf-8")
    fields = translations(language)["options"]["step"]["init"]["data"]

    for name in fields.values():
        assert f"| {name} |" in text, name


@pytest.mark.parametrize("readme", ["README.no.md", "README.md", "README.en.md"])
def test_readme_can_be_shown_in_the_marketplace(readme: str) -> None:
    """The Marketplace gives headings no ids, and hides an unclosed section to the end.

    Relative links go to the repository, so the files must be there.
    """
    root = Path(__file__).parents[1]
    text = (root / readme).read_text(encoding="utf-8")
    markers = re.findall(r"<!--\s*ha-marketplace:exclude-(start|end)\s*-->", text)
    links = re.findall(r"(?<!!)\[[^\]]*\]\(([^)#]+)[^)]*\)", text)

    assert markers == ["start", "end"] * (len(markers) // 2)
    assert "](#" not in text
    for link in links:
        if "://" not in link:
            assert (root / link).is_file(), link


@pytest.mark.parametrize("readme", ["README.no.md", "README.md"])
def test_readme_images_are_in_the_repository(readme: str) -> None:
    """Relative images come from the repository, on GitHub and in the Marketplace."""
    root = Path(__file__).parents[1]
    text = (root / readme).read_text(encoding="utf-8")
    found = re.findall(r'!\[[^\]]*\]\(([^)]+)\)|<img src="([^"]+)"', text)
    images = [
        image
        for image in (markdown or html for markdown, html in found)
        if "://" not in image
    ]

    assert images
    for image in images:
        assert (root / image).is_file(), image


@pytest.mark.parametrize(
    ("readme", "language"), [("README.no.md", "nb"), ("README.md", "en")]
)
def test_readme_names_the_menu_options_as_the_setup_shows_them(
    readme: str, language: str
) -> None:
    """The README tells which choices the menu has, with their names."""
    text = (Path(__file__).parents[1] / readme).read_text(encoding="utf-8")
    menu = translations(language)["config"]["step"]["user"]["menu_options"]

    for name in menu.values():
        assert f"«{name}»" in text or f'"{name}"' in text, name


def test_an_ipv6_host_is_shown_in_brackets() -> None:
    """The port can then be told apart from the address."""
    config = {CONF_TCP_HOST: "2001:db8::1", CONF_TCP_PORT: 3001}

    assert connection_name(config) == "[2001:db8::1]:3001"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_abort_shows_the_connection_of_the_type_of_the_entry(
    hass: HomeAssistant,
) -> None:
    """A field of another type left in a stored entry is not shown, nor read."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa",
        unique_id="kaifa-ma304h3e-7359992890941742",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.NETWORK.value,
            CONF_CONNECTION_CONFIG: {
                CONF_TCP_HOST: "192.0.2.10",
                CONF_TCP_PORT: 3001,
                CONF_MQTT_TOPICS: 5,
            },
        },
    ).add_to_hass(hass)

    result = await async_network_flow(hass, KAIFA_LONG)

    assert result["reason"] == "already_configured"
    assert result["description_placeholders"]["connection"] == "`192.0.2.10:3001`"


def test_a_connection_with_backticks_is_shown_as_code() -> None:
    """A backtick in a topic or port does not end the code of the markdown.

    The code is in as many backticks as one more than the longest run in it.
    """
    shown = config_flow._shown_connection(  # noqa: SLF001
        {CONF_MQTT_TOPICS: "han/a`b,han/``c"}
    )

    assert shown == "MQTT ``han/a`b``, ```han/``c```"


def test_a_title_is_shown_as_it_is_and_not_as_markdown() -> None:
    """A title such as Måler *vest* is not shown in italics."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Måler *vest* [a](b) <i>_x_ `y` \\ &amp;",
        unique_id="x",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: serial_config("/dev/ttyUSB0"),
        },
    )

    title = config_flow._entry_placeholders(entry)["title"]  # noqa: SLF001

    assert title == "Måler \\*vest\\* \\[a\\](b) \\<i\\>\\_x\\_ \\`y\\` \\\\ \\&amp;"
