"""Build an offline bridge candidate from an explicitly supplied copy."""
import argparse
import ast
from pathlib import Path


def patch_bridge(source):
    edits = [
        ("import household_commands\n",
         "import household_commands\nimport butler_route\n"),
        ("def main():\n",
         """def handle_butler_status(client, msg_id, include_details=False):
    # One response to the original private message; do not use a fallback chat.
    text = butler_route.read_status(include_details=include_details)
    send_reply(client, msg_id, "", text[:3500])


def main():
"""),
        ("            if household_commands.matches(command):\n",
         """            butler_decision = butler_route.classify(
                text, msg.chat_type, sender_open_id, ALLOWED_OPEN_ID
            )
            if butler_decision != "pass":
                if butler_decision in ("reply", "detail") and msg_id:
                    household_workers.submit(handle_butler_status, client, msg_id, butler_decision == "detail")
                return
            if household_commands.matches(command):
"""),
    ]
    for before, after in edits:
        if source.count(before) != 1:
            raise ValueError("bridge version differs; no candidate written")
        source = source.replace(before, after, 1)
    ast.parse(source)
    return source


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("bridge_copy", type=Path)
    cli.add_argument("candidate", type=Path)
    args = cli.parse_args()
    candidate = patch_bridge(args.bridge_copy.read_text(encoding="utf-8"))
    with args.candidate.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(candidate)


if __name__ == "__main__":
    main()
