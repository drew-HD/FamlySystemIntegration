"""registry-send: send the registry's Famly child ids and HubSpot deal ids to the KPI dashboard server. See send.py."""

import argparse
import sys
from collections import Counter

NAME = "registry-send"
HELP = ("Nightly: send every registry child's Famly id, nursery and HubSpot deal ids (no names or other details) to "
        "the KPI dashboard server. Counts only, unless --confirm with REGISTRY_SEND_MODE=live")


def add_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--confirm", action="store_true", help="Send it (needs REGISTRY_SEND_MODE=live)")


def handle(args: argparse.Namespace):
    from core.logging_setup import configure_logging
    from integrations import slack

    from . import send

    if args.confirm and not send.live():
        print("REGISTRY_SEND_MODE is not live; nothing sent", file=sys.stderr)
        raise SystemExit(1)
    configure_logging()
    try:
        payload = send.build()
        tries = send.send(payload) if args.confirm else 0
    except Exception as exc:  # noqa: BLE001 - its code or type only
        code = exc.code if isinstance(exc, send.SendRefused) else type(exc).__name__
        if args.confirm:
            slack.post_notice(f"⚠️ The children registry was not sent to the dashboard ({code}). The dashboard keeps "
                              "its last list; it is sent again tomorrow night. Ask an admin if this repeats.")
        print(f"registry-send: nothing sent ({code})", file=sys.stderr)
        raise SystemExit(1) from None
    deals = Counter(d["kind"] for c in payload["children"] for d in c["deals"])
    return {"mode": "sent" if args.confirm else "list", "children": payload["count"], "deals": dict(deals),
            "withoutDeal": sum(not c["deals"] for c in payload["children"]),
            "refreshedAt": payload["refreshedAt"], "tries": tries}
