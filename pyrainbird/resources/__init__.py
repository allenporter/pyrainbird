"""Resources related to rainbird devices."""

import pkgutil
from typing import Any

import yaml

from .openapi import get_openapi_yaml, load_openapi_spec

COMMAND = "command"
TYPE = "type"
LENGTH = "length"
RESPONSE = "response"
POSITION = "position"
DECODER = "decoder"
# Fields in the command template that should not be encoded
RESERVED_FIELDS = [COMMAND, TYPE, LENGTH, RESPONSE, DECODER]

SIP_COMMANDS = yaml.load(
    pkgutil.get_data(__name__, "sipcommands.yaml") or b"", Loader=yaml.FullLoader
)
MODEL_INFO = yaml.load(
    pkgutil.get_data(__name__, "models.yaml") or b"", Loader=yaml.FullLoader
)

RAINBIRD_MODELS = {info["device_id"]: info for info in MODEL_INFO}


def build_id_map(commands: dict[str, Any]) -> dict[str, Any]:
    """Build an ID based map for the specified command struct.

    When several commands share an ID, such as the two schedule writes, the
    first one defined is kept.
    """
    id_map: dict[str, Any] = {}
    for key, content in commands.items():
        id_map.setdefault(content[COMMAND], {**content, TYPE: key})
    return id_map


CONTROLLER_COMMANDS = "ControllerCommands"
CONTROLLER_RESPONSES = "ControllerResponses"

RAINBIRD_COMMANDS = {
    **SIP_COMMANDS[CONTROLLER_COMMANDS],
    **SIP_COMMANDS[CONTROLLER_RESPONSES],
}
RAINBIRD_COMMANDS_BY_ID = {
    **build_id_map(SIP_COMMANDS[CONTROLLER_COMMANDS]),
    **build_id_map(SIP_COMMANDS[CONTROLLER_RESPONSES]),
}

__all__ = [
    "COMMAND",
    "CONTROLLER_COMMANDS",
    "CONTROLLER_RESPONSES",
    "DECODER",
    "LENGTH",
    "MODEL_INFO",
    "POSITION",
    "RAINBIRD_COMMANDS",
    "RAINBIRD_COMMANDS_BY_ID",
    "RAINBIRD_MODELS",
    "RESERVED_FIELDS",
    "RESPONSE",
    "SIP_COMMANDS",
    "TYPE",
    "build_id_map",
    "get_openapi_yaml",
    "load_openapi_spec",
]
