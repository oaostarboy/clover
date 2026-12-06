"""``clover phone`` subcommand parser: pair the Clover iPhone app with a headless computer."""

from __future__ import annotations

from typing import Callable


def build_phone_parser(subparsers, *, cmd_phone: Callable) -> None:
    """Attach the ``phone`` subcommand to ``subparsers``."""
    phone_parser = subparsers.add_parser(
        "phone",
        help="Pair the Clover iPhone app with this computer (Raspberry Pi, server)",
        description="Install the Clover host as a user service on a computer without the desktop app, "
        "then print a link to tap on your iPhone. Desktop users don't need this.",
    )
    phone_sub = phone_parser.add_subparsers(dest="phone_action")
    setup_p = phone_sub.add_parser("setup", help="Install or update the Clover host and print a pairing link")
    setup_p.add_argument("--uninstall", action="store_true", help="Stop and remove the Clover host service")
    setup_p.add_argument("--port", type=int, default=19222, help="Port the host listens on (default 19222)")
    pair_p = phone_sub.add_parser("pair", help="Print a fresh pairing link (the host must be running)")
    pair_p.add_argument("--port", type=int, default=19222, help="Port the host listens on (default 19222)")
    phone_parser.set_defaults(func=cmd_phone)
