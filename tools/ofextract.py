#!/usr/bin/env python3
"""ofextract — extract a msg-id -> handler map + table inventory from this repo.

Adapted from the *idea* of OpenField's ``cmd/ofextract`` (extract protocol
descriptors + static tables from the client into one container), but built
for what this repo actually has, without any client:

* OpenField needs a PC client (GameAssembly.dll + global-metadata.dat +
  YooAsset bundles) to extract descriptors and tables. We do NOT have a
  PC client — only the Android base APK, whose layout (libil2cpp.so,
  metadata inside assets) does not fit their extractor — so a descriptor
  extraction is out of scope here (see LIMITATIONS below).
* What we DO have in-repo is just as useful for day-to-day work: the
  hand-written ``proto/net.proto`` + generated ``proto/net_pb2.py`` (the
  protocol truth), ``network/msg_id.py`` (msg-id <-> name), and
  ``handlers/*.py`` (one ``@packet_handler(MsgId.X)`` class per request).
  This tool reads those three sources (AST only, no imports of server
  code) and emits one JSON map, plus an inventory of
  ``resources/data/*.json`` (the static tables the server actually loads).

Usage (run from the repo root, or pass --repo):

    python3 tools/ofextract.py [--repo /home/nyanpo/of-ps]
        [--out tools/msgmap.json] [--check]

``--check`` exits 2 when a Req message has no handler (CI gate).
The JSON map is the input ``tools/ofdecode.py --list-opcodes`` reuses.

Restricted files: ``handlers/PlayerMainData.py`` is NEVER read by this
tool (same restriction as the manual audit passes). Its msg-id (1005)
is reported as ``handler: null, restricted: true`` instead of
"unhandled".
"""

import argparse
import ast
import json
import re
import sys
from pathlib import Path

RESTRICTED_HANDLERS = {"PlayerMainData.py"}

MSG_RE = re.compile(r"^message\s+(\w+)\s*\{", re.MULTILINE)


def parse_msg_id(path):
    """Return {name: msg_id} from network/msg_id.py (AST, no import)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "MsgId":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                    target = stmt.targets[0]
                    value = stmt.value
                    if (
                        isinstance(target, ast.Name)
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, int)
                    ):
                        out[target.id] = value.value
    return out


def scan_handlers(handlers_dir):
    """Return {msg_name: {file, class}} from @packet_handler decorators.

    AST only: handler modules are never imported (importing them would
    pull in the server's DB/utils layers).
    """
    out = {}
    for path in sorted(handlers_dir.glob("*.py")):
        if path.name in RESTRICTED_HANDLERS:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            print(f"warn: cannot parse {path.name}: {exc}", file=sys.stderr)
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                func = dec.func
                if not (isinstance(func, ast.Name) and func.id == "packet_handler"):
                    continue
                if not dec.args or not isinstance(dec.args[0], ast.Attribute):
                    continue
                attr = dec.args[0]
                if isinstance(attr.value, ast.Name) and attr.value.id == "MsgId":
                    out[attr.attr] = {"file": path.name, "class": node.name}
    return out


def parse_proto_messages(proto_path):
    """Message names declared in proto/net.proto (regex, no protoc)."""
    return sorted(set(MSG_RE.findall(proto_path.read_text(encoding="utf-8"))))


def inventory_tables(data_dir):
    """One row per resources/data/*.json: top-level shape + entry count."""
    rows = []
    for path in sorted(data_dir.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, UnicodeDecodeError, OSError) as exc:
            rows.append({"file": path.name, "error": str(exc)})
            continue
        if isinstance(doc, dict):
            rows.append(
                {"file": path.name, "kind": "dict", "entries": len(doc),
                 "keys_sample": sorted(doc.keys())[:5]}
            )
        elif isinstance(doc, list):
            rows.append({"file": path.name, "kind": "list", "entries": len(doc)})
        else:
            rows.append({"file": path.name, "kind": type(doc).__name__, "entries": 1})
    return rows


def kind_of(name):
    if name.endswith("Req"):
        return "req"
    if name.endswith("Rsp"):
        return "rsp"
    if name.endswith("Notice"):
        return "notice"
    return "other"


def build_map(repo):
    msg_ids = parse_msg_id(repo / "network" / "msg_id.py")
    handlers = scan_handlers(repo / "handlers")
    proto_messages = parse_proto_messages(repo / "proto" / "net.proto")
    proto_set = set(proto_messages)

    id_to_name = {v: k for k, v in msg_ids.items()}
    messages = []
    for msg_id in sorted(id_to_name):
        name = id_to_name[msg_id]
        entry = {
            "msg_id": msg_id,
            "name": name,
            "kind": kind_of(name),
            "handler": handlers.get(name),
            "in_proto": name in proto_set,
        }
        if name == "PlayerMainDataReq":
            entry["restricted"] = True
        # Response is conventionally Req id + 1; flag it when the +1 name
        # does not exist so a renamed response is noticed.
        if entry["kind"] == "req":
            rsp_name = name[:-3] + "Rsp"
            entry["response"] = rsp_name if rsp_name in msg_ids else None
        messages.append(entry)

    unhandled_req = [
        m["name"]
        for m in messages
        if m["kind"] == "req" and m["handler"] is None and not m.get("restricted")
    ]
    tables = inventory_tables(repo / "resources" / "data")
    return {
        "repo": str(repo),
        "messages_total": len(messages),
        "handlers_total": len(handlers),
        "proto_messages_total": len(proto_messages),
        "messages": messages,
        "unhandled_req": unhandled_req,
        "restricted_skipped": sorted(RESTRICTED_HANDLERS),
        "tables": tables,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="of-ps repo root (default: parent of tools/)",
    )
    parser.add_argument(
        "--out", type=Path, default=None,
        help="write JSON map here (default: stdout)",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="exit 2 if any Req message has no handler",
    )
    args = parser.parse_args(argv)
    repo = args.repo
    for rel in ("network/msg_id.py", "proto/net.proto"):
        if not (repo / rel).is_file():
            parser.error(f"not an of-ps repo root (missing {rel}): {repo}")
    result = build_map(repo)
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
        print(f"wrote {args.out} ({result['messages_total']} messages, "
              f"{result['handlers_total']} handlers, "
              f"{len(result['tables'])} tables)")
    else:
        print(text)
    if result["unhandled_req"]:
        print(
            f"unhandled Req ({len(result['unhandled_req'])}): "
            + ", ".join(result["unhandled_req"]),
            file=sys.stderr,
        )
    if args.check and result["unhandled_req"]:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
