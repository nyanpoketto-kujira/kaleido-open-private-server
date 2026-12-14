#!/usr/bin/env python3
"""ofdecode — decode captured OverField game packets to structured JSONL.

Adapted from the *idea* of OpenField's ``cmd/ofdecode`` (TCP reassembly
-> unframe -> Snappy decompress -> protobuf deserialize -> JSONL), but
built for this repo's wire format and its own generated protobuf module:

Wire format (same as OpenField's, verified against
``network/game_session.py`` + ``tools/parse_game_packets.py``)::

    u16 BE head_len | PacketHead protobuf (head_len bytes) | body
    PacketHead: packet_id, msg_id, flag, body_len, total_pack_count, seq_id
    flag == 1  ->  body is Snappy-compressed (cramjam raw format)

Message names come from ``network/msg_id.py`` and bodies decode through
``proto/net_pb2.py`` (run with the repo venv python, which has protobuf;
Snappy comes from ``cramjam``, the same library the server uses).

Inputs (exactly one of):

* ``--stream FILE`` — raw TCP payload bytes, one packet after another.
* ``--hex FILE`` — hex text (whitespace ignored); one line per segment is
  fine, e.g. ``tshark -r x.pcapng -Y "tcp.stream eq N" -T fields -e data.data``.
  NOTE: lines are concatenated in order, so filter tshark to a single
  ``tcp.stream`` first — interleaved streams will corrupt the framing.
* ``--pcap FILE`` — classic ``.pcap`` (not pcapng) with Ethernet / raw-IP
  linktypes, IPv4 + TCP only. Minimal stdlib parser: segments are grouped
  per flow, sorted by sequence number, overlaps trimmed, then decoded.
  For ``.pcapng`` save as ``.pcap`` in Wireshark first, or use tshark
  ``-F pcap``. IPv6 flows are skipped with a warning.

Other modes:

* ``--list-opcodes`` — print ``msg_id -> name -> handler`` from the
  ``ofextract`` map and exit (no capture needed).
* ``--redact`` — mask token/password/secret/fg_info fields, as in
  OpenField's ``-redact`` (safe to share captures).

Usage:

    # venv python is required (protobuf + cramjam):
    /home/nyanpo/of-ps/venv/bin/python tools/ofdecode.py --pcap cap.pcap --port 11033
    /home/nyanpo/of-ps/venv/bin/python tools/ofdecode.py --stream payload.bin --out out.jsonl
    /home/nyanpo/of-ps/venv/bin/python tools/ofdecode.py --list-opcodes

LIMITATIONS (honest, not silent):

* No PC client is available, so there is no descriptor set to decode
  messages the repo does not know: a msg-id with no name in msg_id.py,
  or no message class in net_pb2.py, is emitted with ``raw_hex`` and an
  ``error`` field instead of a decoded body.
* Fragmented application messages (``total_pack_count > 1``) are not
  reassembled: the record is emitted with an ``error`` note.
* ``--pcap`` does not do full TCP state tracking (no retransmission
  disambiguation beyond overlap trimming, no out-of-order window); for
  messy captures prefer tshark extraction into ``--hex``.
"""

import argparse
import json
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from proto import net_pb2  # noqa: E402
from google.protobuf import json_format  # noqa: E402

REDACT_KEYS = ("token", "password", "secret", "fg_info")

try:
    from cramjam import snappy as _cramjam_snappy
except ImportError:  # pragma: no cover - venv always has cramjam
    _cramjam_snappy = None


def decompress_snappy(data):
    """Return decompressed bytes, or raise RuntimeError with the reason."""
    if _cramjam_snappy is not None:
        try:
            return bytes(_cramjam_snappy.decompress_raw(data))
        except Exception as exc:
            raise RuntimeError(f"cramjam snappy failed: {exc}") from exc
    try:
        import snappy as _py_snappy
    except ImportError as exc:
        raise RuntimeError(
            "snappy body but neither cramjam nor python-snappy is installed"
        ) from exc
    return _py_snappy.uncompress(data)


def redact(obj):
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            lowered = str(key).lower()
            if any(token in lowered for token in REDACT_KEYS):
                out[key] = "[REDACTED]"
            else:
                out[key] = redact(value)
        return out
    if isinstance(obj, list):
        return [redact(item) for item in obj]
    return obj


def load_id_to_name():
    """msg_id -> name, via ofextract (AST; never imports server code)."""
    import ofextract

    result = ofextract.build_map(REPO)
    names = {m["msg_id"]: m["name"] for m in result["messages"]}
    handlers = {m["msg_id"]: m["handler"] for m in result["messages"]}
    return names, handlers


def decode_packet(buf, pos, names, direction, stream, timestamp, index):
    """Decode one packet at pos. Returns (record, next_pos) or (None, pos)."""
    if pos + 2 > len(buf):
        return None, pos
    (head_len,) = struct.unpack_from(">H", buf, pos)
    if head_len == 0 or head_len > 4096 or pos + 2 + head_len > len(buf):
        return None, pos
    head = net_pb2.PacketHead()
    try:
        head.ParseFromString(bytes(buf[pos + 2:pos + 2 + head_len]))
    except Exception as exc:
        return None, pos
    body_start = pos + 2 + head_len
    body_end = body_start + head.body_len
    if body_end > len(buf):
        return None, pos
    name = names.get(head.msg_id, f"Unknown_{head.msg_id}")
    record = {
        "index": index,
        "timestamp": timestamp,
        "direction": direction,
        "stream": stream,
        "msg_id": head.msg_id,
        "msg_name": name,
        "seq_id": head.seq_id,
        "packet_id": head.packet_id,
        "flag": head.flag,
        "body_len": head.body_len,
    }
    if head.total_pack_count > 1:
        record["error"] = (
            f"fragmented application message "
            f"(total_pack_count={head.total_pack_count}); not reassembled"
        )
        record["raw_hex"] = bytes(buf[body_start:body_end]).hex()
        return record, body_end
    body = bytes(buf[body_start:body_end])
    if head.flag == 1:
        try:
            body = decompress_snappy(body)
        except RuntimeError as exc:
            record["error"] = str(exc)
            record["raw_hex"] = body.hex()
            return record, body_end
    msg_cls = getattr(net_pb2, name, None)
    if msg_cls is None:
        record["error"] = f"no message class {name} in net_pb2"
        record["raw_hex"] = body.hex()
        return record, body_end
    try:
        msg = msg_cls()
        msg.ParseFromString(body)
        record["body"] = json_format.MessageToDict(msg, preserving_proto_field_name=True)
    except Exception as exc:
        record["error"] = f"protobuf decode failed: {exc}"
        record["raw_hex"] = body[:128].hex()
    return record, body_end


def decode_stream(buf, names, direction, stream, base_ts=None):
    """Decode a whole reassembled byte stream into records."""
    records = []
    pos = 0
    index = 0
    while pos + 2 <= len(buf):
        record, next_pos = decode_packet(
            buf, pos, names, direction, stream, base_ts, index
        )
        if record is None:
            if pos + 2 <= len(buf):
                records.append(
                    {
                        "index": index,
                        "timestamp": base_ts,
                        "direction": direction,
                        "stream": stream,
                        "error": f"framing lost at offset {pos} "
                                 f"({len(buf) - pos} trailing bytes)",
                    }
                )
            break
        records.append(record)
        index += 1
        pos = next_pos
    return records


# ---------------------------------------------------------------- pcap ---

def parse_pcap(path):
    """Minimal classic-pcap reader.

    Returns (flows, warnings) where flows maps a 4-tuple to a list of
    (seq, timestamp_iso, payload). Only Ethernet (1), raw IP (101) and
    BSD loopback (0) linktypes; IPv4 + TCP only.
    """
    raw = path.read_bytes()
    if len(raw) < 24:
        raise ValueError("pcap file too short")
    magic = raw[:4]
    if magic == b"\xd4\xc3\xb2\xa1":
        endian = "<"
    elif magic == b"\xa1\xb2\xc3\xd4":
        endian = ">"
    else:
        raise ValueError(
            "not a classic .pcap file (magic mismatch) — pcapng is not "
            "supported; save as .pcap in Wireshark or use tshark -F pcap"
        )
    _ver_major, _ver_minor, _tz, _sig, _snaplen, linktype = struct.unpack_from(
        endian + "HHIIII", raw, 4
    )
    if linktype not in (0, 1, 101, 113):
        raise ValueError(f"unsupported pcap linktype {linktype} (need 0/1/101/113)")
    flows = {}
    warnings = []
    pos = 24
    while pos + 16 <= len(raw):
        ts_sec, ts_usec, cap_len, _wire_len = struct.unpack_from(
            endian + "IIII", raw, pos
        )
        pos += 16
        packet = raw[pos:pos + cap_len]
        pos += cap_len
        if len(packet) < 14 and linktype in (1, 113):
            continue
        if linktype == 1:
            eth_type = struct.unpack_from(">H", packet, 12)[0]
            ip = packet[14:]
            if eth_type == 0x8100:  # VLAN tag: one more 4-byte header
                ip = packet[18:]
        elif linktype == 113:
            ip = packet[16:]
        elif linktype == 101:
            ip = packet
        else:  # BSD loopback: 4-byte address-family header
            ip = packet[4:]
        if len(ip) < 20 or (ip[0] >> 4) != 4:
            if len(ip) >= 40 and (ip[0] >> 4) == 6:
                warnings.append("IPv6 packet skipped (IPv4 only)")
            continue
        ihl = (ip[0] & 0x0F) * 4
        proto = ip[9]
        if proto != 6:  # TCP only
            continue
        src = ".".join(str(b) for b in ip[12:16])
        dst = ".".join(str(b) for b in ip[16:20])
        tcp = ip[ihl:]
        if len(tcp) < 20:
            continue
        src_port, dst_port, seq = struct.unpack_from(">HHI", tcp, 0)
        data_off = (tcp[12] >> 4) * 4
        payload = tcp[data_off:]
        if not payload:
            continue
        ts = datetime.fromtimestamp(
            ts_sec + ts_usec / 1_000_000, tz=timezone.utc
        ).isoformat()
        key = (src, src_port, dst, dst_port)
        flows.setdefault(key, []).append((seq, ts, payload))
    return flows, sorted(set(warnings))


def reassemble(segments):
    """Sort by seq, trim overlaps/retransmissions, concatenate."""
    segments = sorted(segments, key=lambda item: item[0])
    out = bytearray()
    next_seq = None
    first_ts = segments[0][1] if segments else None
    for seq, _ts, payload in segments:
        if next_seq is None:
            out += payload
            next_seq = seq + len(payload)
            continue
        if seq + len(payload) <= next_seq:
            continue  # pure retransmission
        if seq < next_seq:
            payload = payload[next_seq - seq:]
            seq = next_seq
        if seq != next_seq:
            # Gap: bytes are missing; keep decoding what follows anyway
            # (framing will report where it gets lost).
            out += payload
            next_seq = seq + len(payload)
        else:
            out += payload
            next_seq += len(payload)
    return bytes(out), first_ts


# ------------------------------------------------------------------ main ---

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--stream", type=Path, help="raw TCP payload bytes file")
    group.add_argument("--hex", type=Path, help="hex text file (tshark -e data.data)")
    group.add_argument("--pcap", type=Path, help="classic .pcap capture file")
    group.add_argument("--list-opcodes", action="store_true",
                       help="print msg_id -> name -> handler and exit")
    parser.add_argument("--port", type=int, default=11033,
                        help="game TCP port (default 11033; of-ps game port)")
    parser.add_argument("--host", default="",
                        help="only flows involving this server IP (pcap mode)")
    parser.add_argument("--direction", default="unknown",
                        help="direction label for --stream/--hex (default: unknown)")
    parser.add_argument("--out", type=Path, default=None,
                        help="write JSONL here (default: stdout)")
    parser.add_argument("--redact", action="store_true",
                        help="mask token/password/secret fields in bodies")
    args = parser.parse_args(argv)

    names, handlers = load_id_to_name()

    if args.list_opcodes:
        print(f"Loaded {len(names)} opcodes from network/msg_id.py")
        for msg_id in sorted(names):
            handler = handlers.get(msg_id)
            handler_txt = (
                f"{handler['file']}::{handler['class']}" if handler else "-"
            )
            print(f"{msg_id:5d}  {names[msg_id]:48s}  {handler_txt}")
        return 0

    records = []
    if args.stream:
        buf = args.stream.read_bytes()
        records = decode_stream(buf, names, args.direction, str(args.stream))
    elif args.hex:
        text = args.hex.read_text(encoding="utf-8", errors="ignore")
        compact = "".join(text.split())
        try:
            buf = bytes.fromhex(compact)
        except ValueError as exc:
            parser.error(f"invalid hex in {args.hex}: {exc}")
        records = decode_stream(buf, names, args.direction, str(args.hex))
    elif args.pcap:
        flows, warnings = parse_pcap(args.pcap)
        for warning in warnings:
            print(f"warn: {warning}", file=sys.stderr)
        for (src, src_port, dst, dst_port), segments in sorted(flows.items()):
            if args.port and src_port != args.port and dst_port != args.port:
                continue
            if args.host and src != args.host and dst != args.host:
                continue
            direction = "S->C" if src_port == args.port else "C->S"
            label = f"{src}:{src_port}->{dst}:{dst_port}"
            buf, first_ts = reassemble(segments)
            records.extend(
                decode_stream(buf, names, direction, label, base_ts=first_ts)
            )
        records.sort(key=lambda r: (r.get("timestamp") or "", r["index"]))

    if args.redact:
        for record in records:
            if "body" in record:
                record["body"] = redact(record["body"])

    lines = [
        json.dumps(record, ensure_ascii=False) for record in records
    ]
    if args.out:
        args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"wrote {len(records)} records to {args.out}")
    else:
        print("\n".join(lines))
    failed = sum(1 for r in records if "error" in r)
    if failed:
        print(f"{failed}/{len(records)} records have decode errors "
              f"(see their error/raw_hex fields)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        # e.g. `--list-opcodes | head`: the reader closed early; not an error.
        try:
            sys.stdout.close()
        except BrokenPipeError:
            pass
        sys.exit(0)
