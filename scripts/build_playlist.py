#!/usr/bin/env python3
"""Build a small, filtered M3U playlist using only Python's standard library."""

from __future__ import annotations

import argparse
import datetime as dt
import html
import ipaddress
import json
import re
import socket
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
USER_AGENT = "mytv-iptv-channel-list/1.0 (+https://github.com/)"
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_PROBE_BYTES = 4096
QUALITY_SUFFIX = re.compile(r"(?:\s*[\[(（【].*?[\])）】])+$")
QUALITY_WORDS = re.compile(r"(超高清|高清|标清|超清|1080p|720p|576p|480p|2160p|4k|uhd|fhd|hd|sd)$", re.I)
HTML_TAG = re.compile(r"<[^>]+>")
ATTR = re.compile(r'''([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s,]+))''')
RESOLUTION = re.compile(r"(?<!\d)(2160|1440|1080|720|576|540|480|360)\s*[pi]?\b", re.I)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def normalized_name(value: str) -> str:
    value = html.unescape(value).strip()
    value = QUALITY_SUFFIX.sub("", value)
    value = unicodedata.normalize("NFKC", value).casefold()
    value = value.replace("+", "plus")
    value = QUALITY_WORDS.sub("", value)
    return "".join(ch for ch in value if ch.isalnum())


def parse_attributes(text: str) -> dict[str, str]:
    result = {}
    for match in ATTR.finditer(text):
        result[match.group(1).lower()] = next(group for group in match.groups()[1:] if group is not None)
    return result


def parse_m3u(text: str) -> list[dict]:
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0].strip().upper().split(" ", 1)[0] != "#EXTM3U":
        raise ValueError("source_missing_extm3u_header")
    entries = []
    pending = None
    for raw in lines[1:]:
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF:"):
            if pending is not None:
                pending = None
            _, rest = line.split(":", 1)
            fields = rest.split(",", 1)
            attrs = parse_attributes(fields[0])
            display = html.unescape(fields[1].strip()) if len(fields) > 1 else ""
            pending = {
                "name": attrs.get("tvg-name") or display,
                "display": display,
                "logo": attrs.get("tvg-logo", "").strip(),
                "group": attrs.get("group-title", "").strip(),
                "id": attrs.get("tvg-id", "").strip(),
                "reported_ms": parse_reported_ms(attrs.get("response-time", "")),
            }
        elif line.startswith("#"):
            continue
        elif pending is not None:
            pending["url"] = line
            entries.append(pending)
            pending = None
    return entries


def parse_reported_ms(value: str) -> int | None:
    """Parse an upstream response-time hint; it is not measured by this runner."""
    match = re.search(r"\d+", value or "")
    return int(match.group()) if match else None


def resolution_hint(entry: dict) -> int | None:
    text = f'{entry.get("name", "")} {entry.get("display", "")} {entry.get("url", "")}'
    match = RESOLUTION.search(text)
    if match:
        return int(match.group(1))
    if re.search(r"(?:CCTV[- ]?)?8k|(?<!\w)uhd(?!\w)", text, re.I):
        return 4320 if "8k" in text.lower() else 2160
    if re.search(r"(?:CCTV[- ]?)?4k|(?<!\w)4k(?!\w)", text, re.I):
        return 2160
    if re.search(r"标清|\bsd\b", text, re.I):
        return 576
    if re.search(r"超高清|高清|\bhd\b", text, re.I):
        return 720
    return None


def fetch_text(url: str, timeout: int) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.apple.mpegurl,text/plain,*/*"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("source_too_large")
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("source_encoding_unknown")


def host_is_allowed(host: str, suffixes: list[str]) -> bool:
    host = (host or "").rstrip(".").lower()
    if not suffixes:
        return True
    return any(host == suffix.lower().lstrip(".") or host.endswith("." + suffix.lower().lstrip(".")) for suffix in suffixes)


def classify_host(host: str) -> str | None:
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
    if address.is_multicast:
        return "multicast"
    if not address.is_global:
        return "private_or_reserved"
    return None


def stream_host(parts: urllib.parse.SplitResult) -> tuple[str | None, bool]:
    """Return hostname and whether this is the common udp://@multicast form."""
    if parts.scheme.lower() in {"udp", "rtp"} and parts.netloc.startswith("@"):
        return parts.netloc[1:].split(":", 1)[0], True
    return parts.hostname, False


def resolve_host(host: str) -> str | None:
    """Return a rejection reason if DNS resolves to a non-public address."""
    literal = classify_host(host)
    if literal:
        return literal
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except (OSError, socket.gaierror):
        return "dns_failed"
    for value in addresses:
        reason = classify_host(value)
        if reason:
            return reason
    return None


def inspect_url(raw_url: str, channel: dict) -> tuple[str | None, str | None, bool]:
    """Return normalized URL, failure reason, and whether it is non-public/unprobeable."""
    raw_url = html.unescape(raw_url.strip())
    try:
        parts = urllib.parse.urlsplit(raw_url)
        port = parts.port
    except ValueError:
        return None, "invalid_url", False
    if parts.scheme.lower() not in {"http", "https", "udp", "rtp"}:
        return None, "unsupported_protocol", False
    host, multicast_marker = stream_host(parts)
    if not host or (not multicast_marker and (parts.username is not None or parts.password is not None)):
        return None, "url_credentials_or_host_missing", False
    if parts.query or parts.fragment:
        return None, "query_or_fragment_rejected", False
    if parts.scheme.lower() in {"http", "https"} and not parts.path.lower().endswith((".m3u8", ".m3u")):
        return None, "not_hls_playlist_url", False
    host_reason = classify_host(host)
    local_or_multicast = host_reason is not None
    if not local_or_multicast:
        host_reason = resolve_host(host)
        if host_reason and host_reason not in {"private_or_reserved", "multicast"}:
            return None, host_reason, False
        local_or_multicast = host_reason is not None
    allowed = channel.get("allowed_hosts", [])
    if not host_is_allowed(host, allowed):
        return None, "host_not_allowlisted", local_or_multicast
    netloc = host.lower()
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port:
        netloc += f":{port}"
    if multicast_marker:
        netloc = "@" + netloc
    return urllib.parse.urlunsplit((parts.scheme.lower(), netloc, parts.path, "", "")), None, local_or_multicast


def strip_safe_query_marker(raw_url: str, markers: list[str]) -> str:
    """Remove only explicitly configured bare markers, never key/value parameters."""
    try:
        parts = urllib.parse.urlsplit(raw_url)
    except ValueError:
        return raw_url
    if parts.query and parts.query in markers:
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))
    return raw_url


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: list[str]):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        if parts.scheme not in {"http", "https"} or not parts.hostname or not host_is_allowed(parts.hostname, self.allowed_hosts):
            raise urllib.error.URLError("redirect_host_rejected")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise urllib.error.URLError("redirect_credentials_or_query_rejected")
        reason = classify_host(parts.hostname) or resolve_host(parts.hostname)
        if reason:
            raise urllib.error.URLError("redirect_non_public_host_rejected")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def probe_hls(url: str, channel: dict, timeout: int) -> tuple[bool, str, str, int | None, int | None]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"}:
        return False, "unprobed_protocol", url, None, None
    if classify_host(parts.hostname or ""):
        return False, "unprobed_non_public", url, None, None
    allowed = channel.get("allowed_hosts", [])
    opener = urllib.request.build_opener(SafeRedirect(allowed))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": f"bytes=0-{MAX_PROBE_BYTES - 1}"})
    started = time.monotonic()
    try:
        with opener.open(request, timeout=timeout) as response:
            final_url = response.geturl()
            final_parts = urllib.parse.urlsplit(final_url)
            if not host_is_allowed(final_parts.hostname or "", allowed):
                return False, "redirect_host_not_allowlisted", url, None, None
            data = response.read(MAX_PROBE_BYTES)
            if b"#EXTM3U" not in data[:512].upper():
                return False, "not_hls_manifest", url, None, None
            elapsed_ms = round((time.monotonic() - started) * 1000)
            variants = [int(height) for width, height in re.findall(rb"RESOLUTION\s*=\s*(\d+)\s*[xX]\s*(\d+)", data, re.I)]
            return True, "reachable_hls", final_url, elapsed_ms, max(variants, default=None)
    except urllib.error.HTTPError as exc:
        return False, f"http_{exc.code}", url, None, None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False, "probe_failed", url, None, None


def inspect_logo(raw_url: str, channel: dict) -> str:
    raw_url = html.unescape(raw_url.strip())
    try:
        parts = urllib.parse.urlsplit(raw_url)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return ""
        if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
            return ""
        if not parts.path.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".svg")):
            return ""
        if not host_is_allowed(parts.hostname, channel.get("allowed_hosts", [])) or resolve_host(parts.hostname):
            return ""
        return raw_url
    except (ValueError, OSError):
        return ""


def match_channel(entry: dict, channels: list[dict], aliases: dict[str, dict]) -> dict | None:
    for key in (entry.get("name", ""), entry.get("display", "")):
        target = aliases.get(normalized_name(key))
        if target:
            return target
    return None


def make_extinf(channel: dict, logo: str) -> str:
    attrs = [f'tvg-id="{channel["id"]}"', f'tvg-name="{channel["name"]}"']
    if logo:
        attrs.append(f'tvg-logo="{logo}"')
    attrs.append(f'group-title="{channel["group"]}"')
    return f'#EXTINF:-1 {" ".join(attrs)},{channel["name"]}'


def validate_output(text: str, channels: list[dict], expected_min: int = 1) -> dict[str, int]:
    entries = parse_m3u(text)
    if not entries or len(entries) < expected_min:
        raise ValueError("output_empty_or_below_minimum")
    counts = Counter(entry.get("id", "") for entry in entries)
    allowed_ids = {channel["id"] for channel in channels}
    if not set(counts).issubset(allowed_ids):
        raise ValueError("output_contains_unconfigured_channel")
    if any(count > 3 for count in counts.values()):
        raise ValueError("output_exceeds_line_limit")
    for entry in entries:
        if not entry.get("url", "").startswith(("http://", "https://", "udp://", "rtp://")):
            raise ValueError("output_has_invalid_stream_url")
        if "?" in entry["url"] or "#" in entry["url"]:
            raise ValueError("output_contains_query_or_fragment")
    return dict(counts)


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as handle:
        handle.write(content)
        temp_name = handle.name
    Path(temp_name).replace(path)


def build(output: Path, status_path: Path) -> int:
    channel_config = read_json(ROOT / "config/channels.json")["channels"]
    source_config = read_json(ROOT / "config/sources.json")
    limit = min(3, max(1, int(source_config.get("max_lines_per_channel", 3))))
    timeout = int(source_config.get("request_timeout_seconds", 15))
    probe_timeout = int(source_config.get("probe_timeout_seconds", 6))
    max_probes = max(1, int(source_config.get("max_probes_per_channel", 12)))
    aliases = {}
    for channel in channel_config:
        for name in [channel["name"], *channel.get("aliases", [])]:
            aliases[normalized_name(name)] = channel

    failures = Counter()
    found = defaultdict(list)
    source_summaries = []
    sources = sorted((s for s in source_config["sources"] if s.get("enabled", True)), key=lambda s: int(s.get("priority", 100)))
    for source in sources:
        try:
            entries = parse_m3u(fetch_text(source["url"], timeout))
            source_summaries.append(f'{source["id"]}: fetched {len(entries)} entries')
        except (OSError, ValueError, urllib.error.URLError, KeyError) as exc:
            reason = str(exc).split(":", 1)[0].replace("\n", " ")[:80] or "fetch_failed"
            failures[f"source_{reason}"] += 1
            source_summaries.append(f'{source["id"]}: failed ({reason})')
            continue
        for entry in entries:
            channel = match_channel(entry, channel_config, aliases)
            if not channel:
                continue
            raw_url = strip_safe_query_marker(entry.get("url", ""), source.get("strip_query_markers", []))
            url, reason, unprobed_local = inspect_url(raw_url, channel)
            if reason:
                failures[reason] += 1
                continue
            logo = inspect_logo(entry.get("logo", ""), channel) if entry.get("logo") else ""
            found[channel["id"]].append({
                "channel": channel,
                "url": url,
                "logo": logo,
                "source_priority": int(source.get("priority", 100)),
                "reachable": False,
                "secure": url.startswith("https://"),
                "unprobed": unprobed_local,
                "probe_ms": None,
                "reported_ms": entry.get("reported_ms"),
                "resolution": resolution_hint(entry),
            })

    selected = {}
    for channel in channel_config:
        unique = {}
        for candidate in found[channel["id"]]:
            unique.setdefault(candidate["url"], candidate)
        candidates = sorted(unique.values(), key=lambda c: (
            c["unprobed"],
            c["reported_ms"] if c["reported_ms"] is not None else 10**9,
            -(c["resolution"] or 0),
            not c["secure"],
            c["source_priority"],
            c["url"],
        ))
        probed = 0
        for candidate in candidates:
            if channel.get("prefer_hd") and candidate["resolution"] is not None and candidate["resolution"] < 720:
                failures["explicit_sd_excluded"] += 1
                candidate["skip"] = True
                continue
            if candidate["unprobed"] or probed >= max_probes:
                continue
            probed += 1
            reachable, probe_reason, final_url, probe_ms, manifest_resolution = probe_hls(candidate["url"], channel, probe_timeout)
            if not reachable:
                failures[probe_reason] += 1
                candidate["probe_error"] = probe_reason
                continue
            final_url, final_reason, final_unprobed = inspect_url(final_url, channel)
            if final_reason:
                failures[final_reason] += 1
                candidate["skip"] = True
                continue
            candidate["url"] = final_url
            candidate["reachable"] = True
            candidate["secure"] = final_url.startswith("https://")
            candidate["probe_ms"] = probe_ms
            candidate["unprobed"] = final_unprobed
            candidate["resolution"] = manifest_resolution or candidate["resolution"]
            if channel.get("prefer_hd") and candidate["resolution"] is not None and candidate["resolution"] < 720:
                failures["explicit_sd_excluded"] += 1
                candidate["skip"] = True
        candidates = [candidate for candidate in candidates if not candidate.get("skip")]
        candidates.sort(key=lambda c: (
            not c["reachable"],
            -(c["resolution"] or 0),
            not c["secure"],
            c["probe_ms"] if c["probe_ms"] is not None else 10**9,
            c["reported_ms"] if c["reported_ms"] is not None else 10**9,
            c["source_priority"],
            c["url"],
        ))
        selected[channel["id"]] = candidates[:limit]

    total = sum(len(items) for items in selected.values())
    missing = [channel["name"] for channel in channel_config if not selected[channel["id"]]]
    if total == 0:
        raise ValueError("no_target_channel_has_a_usable_line")

    now = dt.datetime.now(dt.timezone.utc)
    shanghai = now.astimezone(dt.timezone(dt.timedelta(hours=8)))
    lines = ["#EXTM3U"]
    counts = {}
    for channel in channel_config:
        items = selected[channel["id"]]
        counts[channel["name"]] = len(items)
        for candidate in items:
            lines.append(make_extinf(channel, candidate["logo"]))
            lines.append(candidate["url"])
    playlist = "\n".join(lines) + "\n"
    validated_counts = validate_output(playlist, channel_config)
    if validated_counts != {channel["id"]: len(selected[channel["id"]]) for channel in channel_config if selected[channel["id"]]}:
        raise ValueError("output_channel_count_mismatch")

    unprobed_count = sum(1 for items in selected.values() for candidate in items if candidate["unprobed"])
    runner_failed_count = sum(1 for items in selected.values() for candidate in items if candidate.get("probe_error"))
    report = [f"Updated (Asia/Shanghai): {shanghai:%Y-%m-%d %H:%M:%S}", f"Updated (UTC): {now:%Y-%m-%d %H:%M:%S}", f"Runner-unverified selected lines: {runner_failed_count}", f"Non-public/unprobed selected lines: {unprobed_count}", "", "Channels:"]
    for channel in channel_config:
        items = selected[channel["id"]]
        known_hd = sum(1 for item in items if item["resolution"] is not None and item["resolution"] >= 720)
        unknown = sum(1 for item in items if item["resolution"] is None)
        runner_ok = sum(1 for item in items if item["reachable"])
        report.append(f"- {channel['name']}: {counts[channel['name']]} line(s); runner reachable {runner_ok}, HD tagged {known_hd}, resolution unknown {unknown}")
    if missing:
        report.extend(["", "Missing channels (not published):", *[f"- {name}" for name in missing]])
    report.extend(["", "Sources:", *[f"- {item}" for item in source_summaries], "", "Failures (counts only; URLs omitted):"])
    report.extend([f"- {name}: {count}" for name, count in sorted(failures.items())] or ["- none"])
    report_text = "\n".join(report) + "\n"
    atomic_write(output, playlist)
    atomic_write(status_path, report_text)
    print(report_text, end="")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "site/channels.m3u")
    parser.add_argument("--status", type=Path, default=ROOT / "site/status.txt")
    args = parser.parse_args()
    try:
        return build(args.output, args.status)
    except Exception as exc:
        print(f"Build failed: {str(exc).replace(chr(10), ' ')[:160]}", file=sys.stderr)
        print("Existing output files were left unchanged.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
