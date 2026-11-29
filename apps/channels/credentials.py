"""Channel secrets come from environment variables on the server, never from the database.

A channel's credentials_ref names the group, for example "BRICKLINK". Its fields are then
read from CHANNEL_BRICKLINK_CONSUMER_KEY, CHANNEL_BRICKLINK_TOKEN_SECRET and so on.
"""

import os


class MissingCredentials(Exception):
    pass


def channel_secret(ref: str, field: str) -> str:
    name = f"CHANNEL_{ref}_{field}".upper()
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingCredentials(f"Environment variable {name} is not set")
    return value


def channel_secrets(ref: str, fields: list[str]) -> dict[str, str]:
    return {f: channel_secret(ref, f) for f in fields}
