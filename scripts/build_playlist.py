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
from functools import lru_cache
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
NON_LIVE_NAME = re.compile(r"(点播|回放|录播|宣传片|推广|广告|测试画面|测试信号|promo|trailer|\bvod\b)", re.I)
FIXED_VIDEO_SUFFIXES = (".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv")
SENSITIVE_QUERY_MARKERS = ("token", "auth", "signature", "secret", "credential", "password", "passwd", "session", "expires", "expiry", "keypair", "hdnts", "xamz")
SENSITIVE_QUERY_KEYS = {"key", "sig", "sign", "policy"}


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
                "tvg_name": attrs.get("tvg-name", "").strip(),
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


def parse_txt_playlist(text: str) -> list[dict]:
    """Parse the minimal `name,url` / `name,#genre#` format used by collect-txt."""
    entries = []
    group = ""
    for raw in text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split(",", 1)
        if len(fields) != 2:
            continue
        name, value = fields[0].strip(), fields[1].strip()
        if value.casefold() in {"#genre#", "#genre"}:
            group = name
            continue
        if not name or not value:
            continue
        entries.append({"name": name, "tvg_name": name, "display": name, "id": "", "url": value, "group": group, "logo": "", "reported_ms": None})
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


def source_flag_for_channel(source: dict, flag: str, channel_id: str, default: bool = False) -> bool:
    if not bool(source.get(flag, default)):
        return False
    allowed_ids = source.get(f"{flag}_channel_ids")
    return allowed_ids is None or channel_id in allowed_ids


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


@lru_cache(maxsize=256)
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


def inspect_url(raw_url: str, channel: dict, check_dns: bool = True) -> tuple[str | None, str | None, bool]:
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
    if parts.fragment:
        return None, "fragment_rejected", False
    if has_sensitive_query(parts.query):
        return None, "sensitive_query_rejected", False
    if parts.scheme.lower() in {"http", "https"} and not parts.path.lower().endswith((".m3u8", ".m3u", ".ts")):
        return None, "not_hls_playlist_url", False
    host_reason = classify_host(host)
    if host_reason:
        return None, "non_public_host_rejected", False
    allowed = channel.get("allowed_hosts", [])
    if not host_is_allowed(host, allowed):
        return None, "host_not_allowlisted", False
    # Runner DNS failures can be regional or transient. Keep the syntactically
    # safe candidate as unverified; a resolved private address is still rejected.
    host_reason = resolve_host(host) if check_dns else None
    dns_unverified = host_reason in {"dns_failed", "dns_check_unavailable"}
    if host_reason and not dns_unverified:
        return None, host_reason, False
    netloc = host.lower()
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port:
        netloc += f":{port}"
    if multicast_marker:
        netloc = "@" + netloc
    return urllib.parse.urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, "")), None, dns_unverified


def has_sensitive_query(query: str) -> bool:
    """Keep ordinary playback options, but never publish credential-like query values."""
    for key, _ in urllib.parse.parse_qsl(query, keep_blank_values=True):
        normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
        if normalized in SENSITIVE_QUERY_KEYS or any(marker in normalized for marker in SENSITIVE_QUERY_MARKERS):
            return True
    return False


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
        if parts.fragment or parts.username or parts.password or has_sensitive_query(parts.query):
            raise urllib.error.URLError("redirect_credentials_or_sensitive_query_rejected")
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


def match_channel(entry: dict, channels_by_id: dict[str, dict], aliases: dict[str, set[str]]) -> tuple[dict | None, str]:
    name_ids = set()
    for key in (entry.get("tvg_name", ""), entry.get("display", ""), entry.get("name", "")):
        matches = aliases.get(normalized_name(key), set())
        if len(matches) > 1:
            return None, "ambiguous_channel_name"
        name_ids.update(matches)
    if len(name_ids) != 1:
        return None, "channel_name_conflict" if name_ids else "channel_name_unmatched"
    channel_id = next(iter(name_ids))
    id_matches = aliases.get(normalized_name(entry.get("id", "")), set()) if entry.get("id") else set()
    if len(id_matches) > 1:
        return None, "ambiguous_tvg_id"
    if id_matches and channel_id not in id_matches:
        return None, "channel_id_name_conflict"
    return channels_by_id[channel_id], "tvg_id_and_name" if id_matches else "name_only"


def endpoint_key(url: str) -> tuple[str, str, str, str]:
    parts = urllib.parse.urlsplit(url)
    return (parts.hostname.lower() if parts.hostname else "", str(parts.port or ""), parts.path.rstrip("/"), parts.query)


def channel_url_is_excluded(channel: dict, url: str) -> bool:
    key = endpoint_key(url)
    return any(endpoint_key(excluded) == key for excluded in channel.get("excluded_urls", []))


def candidate_selection_key(candidate: dict) -> tuple:
    """Honor explicit channel pins, then rank evidence and baseline history."""
    return (
        not candidate.get("pinned", False),
        int(candidate.get("preferred_order", 0)),
        not candidate.get("reachable", False),
        -(candidate.get("resolution") or 0),
        not candidate.get("baseline", False),
        not candidate.get("secure", False),
        int(candidate.get("source_priority", 100)),
        candidate.get("url", ""),
    )


def select_candidate_lines(candidates: list[dict], limit: int) -> list[dict]:
    """Prefer distinct hosts, then fill remaining slots by the same simple rank."""
    ordered = sorted(candidates, key=candidate_selection_key)
    selected = []
    seen_hosts = set()
    for candidate in ordered:
        host = urllib.parse.urlsplit(candidate["url"]).hostname or ""
        if host and host not in seen_hosts:
            selected.append(candidate)
            seen_hosts.add(host)
        if len(selected) >= limit:
            return selected
    for candidate in ordered:
        if candidate not in selected:
            selected.append(candidate)
        if len(selected) >= limit:
            break
    return selected


def is_obviously_non_live(entry: dict) -> bool:
    url = entry.get("url", "")
    path = urllib.parse.urlsplit(url).path.lower()
    return path.endswith(FIXED_VIDEO_SUFFIXES) or bool(NON_LIVE_NAME.search(f'{entry.get("name", "")} {entry.get("display", "")}'))


def is_explicitly_invalid_probe(reason: str) -> bool:
    # A runner-side 404 can be region-specific; 410 is an explicit removal.
    return reason == "http_410"


def validate_coverage(covered: int, previous: int, minimum: int, ratio: float) -> None:
    if covered < minimum:
        raise ValueError(f"coverage_below_minimum:{covered}<{minimum}")
    if previous and covered < int(previous * ratio + 0.999999):
        raise ValueError(f"coverage_drop_guard:{covered}<{previous}*{ratio}")


def all_sources_failed(source_summaries: list[dict]) -> bool:
    return not source_summaries or all("failed" in item for item in source_summaries)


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
        parts = urllib.parse.urlsplit(entry["url"])
        if parts.fragment or has_sensitive_query(parts.query):
            raise ValueError("output_contains_fragment_or_sensitive_query")
    return dict(counts)


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as handle:
        handle.write(content)
        temp_name = handle.name
    Path(temp_name).replace(path)


def build(output: Path, status_path: Path) -> int:
    resolve_host.cache_clear()
    channel_config = read_json(ROOT / "config/channels.json")["channels"]
    source_config = read_json(ROOT / "config/sources.json")
    limit = min(3, max(1, int(source_config.get("max_lines_per_channel", 3))))
    timeout = int(source_config.get("request_timeout_seconds", 15))
    probe_timeout = int(source_config.get("probe_timeout_seconds", 6))
    max_probes = max(0, int(source_config.get("max_probes_total", 12)))
    aliases: dict[str, set[str]] = defaultdict(set)
    channels_by_id = {channel["id"]: channel for channel in channel_config}
    for channel in channel_config:
        for name in [channel["id"], channel["name"], *channel.get("aliases", [])]:
            aliases[normalized_name(name)].add(channel["id"])

    failures = Counter()
    found = defaultdict(list)
    baseline_covered = set()
    source_summaries = []
    # The checked-in playlist is a fallback candidate with a modest tie-break,
    # not a reserved set of slots. Current source evidence can outrank it.
    baseline_path = ROOT / "site/channels.m3u"
    if baseline_path.is_file():
        for entry in parse_m3u(baseline_path.read_text(encoding="utf-8")):
            channel, _ = match_channel(entry, channels_by_id, aliases)
            if not channel or is_obviously_non_live(entry):
                continue
            raw_url = entry.get("url", "")
            if channel_url_is_excluded(channel, raw_url):
                failures["channel_url_excluded"] += 1
                continue
            _, reason, unprobed = inspect_url(raw_url, channel, check_dns=False)
            if reason:
                failures[f"baseline_{reason}"] += 1
                continue
            found[channel["id"]].append({
                "channel": channel, "url": raw_url, "logo": entry.get("logo", ""),
                "source_priority": 100, "reachable": False, "secure": raw_url.startswith("https://"),
                "unprobed": unprobed, "probe_ms": None, "reported_ms": None,
                "resolution": resolution_hint(entry), "baseline": True,
                "output_eligible": True, "sources": ["published-baseline"],
            })
            baseline_covered.add(channel["id"])
    sources = sorted((s for s in source_config["sources"] if s.get("enabled", True)), key=lambda s: int(s.get("priority", 100)))
    for source in sources:
        try:
            text = fetch_text(source["url"], timeout)
            entries = parse_txt_playlist(text) if source.get("format", "m3u").lower() == "txt" else parse_m3u(text)
            source_counts = {"id": source.get("id", "unknown"), "fetched": len(entries), "matched": 0, "candidate": 0, "probe_eligible": 0, "output_eligible": 0, "usage_note": source.get("usage_note", "")}
            source_summaries.append(source_counts)
        except (OSError, ValueError, urllib.error.URLError, KeyError) as exc:
            reason = str(exc).split(":", 1)[0].replace("\n", " ")[:80] or "fetch_failed"
            failures[f"source_{reason}"] += 1
            source_summaries.append({"id": source.get("id", "unknown"), "failed": reason})
            continue
        for entry in entries:
            channel, match_reason = match_channel(entry, channels_by_id, aliases)
            if not channel:
                if match_reason == "channel_id_name_conflict":
                    failures[match_reason] += 1
                continue
            source_counts["matched"] += 1
            if is_obviously_non_live(entry):
                failures["obvious_non_live_excluded"] += 1
                continue
            raw_url = strip_safe_query_marker(entry.get("url", ""), source.get("strip_query_markers", []))
            if channel_url_is_excluded(channel, raw_url):
                failures["channel_url_excluded"] += 1
                continue
            eligible = source_flag_for_channel(source, "output_eligible", channel["id"])
            probe_eligible = source_flag_for_channel(source, "probe_eligible", channel["id"], default=eligible)
            url, reason, unprobed_local = inspect_url(raw_url, channel, check_dns=probe_eligible)
            if reason:
                failures[reason] += 1
                continue
            source_counts["candidate"] += 1
            if probe_eligible:
                source_counts["probe_eligible"] += 1
            if eligible:
                source_counts["output_eligible"] += 1
            logo = inspect_logo(entry.get("logo", ""), channel) if eligible and entry.get("logo") else ""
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
                "baseline": False,
                "probe_eligible": probe_eligible,
                "output_eligible": eligible,
                "sources": [source.get("id", "unknown")],
            })

    if all_sources_failed(source_summaries):
        raise ValueError("all_sources_failed_existing_output_preserved")

    for channel in channel_config:
        for preferred_order, raw_url in enumerate(channel.get("preferred_urls", [])):
            if channel_url_is_excluded(channel, raw_url):
                raise ValueError(f"preferred_url_is_excluded:{channel['id']}")
            url, reason, unprobed = inspect_url(raw_url, channel, check_dns=False)
            if reason:
                raise ValueError(f"invalid_preferred_url:{channel['id']}:{reason}")
            found[channel["id"]].append({
                "channel": channel, "url": url, "logo": "", "source_priority": 0,
                "reachable": False, "secure": url.startswith("https://"),
                "unprobed": unprobed, "probe_ms": None, "reported_ms": None,
                "resolution": None, "baseline": False, "pinned": True,
                "preferred_order": preferred_order,
                "probe_eligible": False, "output_eligible": True,
                "sources": ["channel-config-fixed"],
            })

    selected = {}
    remaining_probes = max_probes
    max_probes_per_channel = max(0, int(source_config.get("max_probes_per_channel", 2)))
    for channel in channel_config:
        # Merge exact/HTTP-HTTPS endpoint duplicates across all sources. Keep
        # a baseline copy as the URL representation when it is the same line.
        unique = {}
        for candidate in found[channel["id"]]:
            key = endpoint_key(candidate["url"])
            if key not in unique:
                unique[key] = candidate
            else:
                existing = unique[key]
                existing_was_pinned = existing.get("pinned", False)
                existing["sources"] = sorted(set(existing["sources"] + candidate["sources"]))
                existing["resolution"] = max(existing.get("resolution") or 0, candidate.get("resolution") or 0) or None
                existing["source_priority"] = min(existing["source_priority"], candidate["source_priority"])
                existing["output_eligible"] = existing["output_eligible"] or candidate["output_eligible"]
                existing["probe_eligible"] = existing.get("probe_eligible", existing["output_eligible"]) or candidate.get("probe_eligible", False)
                existing["pinned"] = existing.get("pinned", False) or candidate.get("pinned", False)
                if candidate.get("pinned") and not existing_was_pinned:
                    candidate["sources"] = existing["sources"]
                    candidate["resolution"] = existing["resolution"]
                    candidate["source_priority"] = existing["source_priority"]
                    candidate["output_eligible"] = existing["output_eligible"]
                    candidate["probe_eligible"] = False
                    unique[key] = candidate
                elif candidate.get("baseline") and not existing.get("baseline"):
                    candidate["sources"] = existing["sources"]
                    candidate["resolution"] = existing["resolution"]
                    candidate["source_priority"] = existing["source_priority"]
                    unique[key] = candidate
        candidates = [candidate for candidate in unique.values() if candidate["output_eligible"]]
        probe_candidates = [candidate for candidate in unique.values() if candidate.get("probe_eligible", candidate["output_eligible"])]
        probe_candidates.sort(key=candidate_selection_key)
        channel_probes = 0
        for candidate in probe_candidates:
            if channel.get("prefer_hd") and candidate["resolution"] is not None and candidate["resolution"] < 720:
                failures["explicit_sd_excluded"] += 1
                candidate["skip"] = True
                continue
            if candidate["unprobed"] or remaining_probes <= 0 or channel_probes >= max_probes_per_channel:
                continue
            remaining_probes -= 1
            channel_probes += 1
            reachable, probe_reason, final_url, probe_ms, manifest_resolution = probe_hls(candidate["url"], channel, probe_timeout)
            if not reachable:
                if is_explicitly_invalid_probe(probe_reason):
                    failures[f"explicit_invalid_{probe_reason}"] += 1
                    candidate["skip"] = True
                    continue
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
        selected[channel["id"]] = select_candidate_lines(candidates, limit)

    total = sum(len(items) for items in selected.values())
    missing = [channel["name"] for channel in channel_config if not selected[channel["id"]]]
    if total == 0:
        raise ValueError("no_target_channel_has_a_usable_line")
    covered = sum(bool(items) for items in selected.values())
    previous_covered = len(baseline_covered)
    validate_coverage(covered, previous_covered, int(source_config.get("minimum_covered_channels", 55)), float(source_config.get("minimum_coverage_ratio", 0.9)))
    required = set(source_config.get("required_channel_ids", []))
    missing_required = sorted(channel_id for channel_id in required if not selected.get(channel_id))
    if missing_required:
        raise ValueError("required_channels_missing:" + ",".join(missing_required))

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
    runner_reachable_count = sum(1 for items in selected.values() for candidate in items if candidate["reachable"])
    runner_unverified_count = total - runner_reachable_count
    report = [f"Updated (Asia/Shanghai): {shanghai:%Y-%m-%d %H:%M:%S}", f"Updated (UTC): {now:%Y-%m-%d %H:%M:%S}", f"Coverage: {covered}/{len(channel_config)} channels; {total} lines", f"Manifest reachable from runner: {runner_reachable_count}", f"Selected lines not verified by runner: {runner_unverified_count}", f"DNS-unverified selected lines: {unprobed_count}", "", "Channels:"]
    for channel in channel_config:
        items = selected[channel["id"]]
        known_hd = sum(1 for item in items if item["resolution"] is not None and item["resolution"] >= 720)
        unknown = sum(1 for item in items if item["resolution"] is None)
        runner_ok = sum(1 for item in items if item["reachable"])
        report.append(f"- {channel['name']}: {counts[channel['name']]} line(s); manifest reachable from runner {runner_ok}, HD tagged {known_hd}, resolution unknown {unknown}")
    if missing:
        report.extend(["", "Missing channels (not published):", *[f"- {name}" for name in missing]])
    report.extend(["", "Sources:"])
    for item in source_summaries:
        if item.get("failed"):
            report.append(f"- {item['id']}: failed ({item['failed']})")
        else:
            eligibility = "publication-eligible" if item.get("output_eligible", 0) else "probe-only"
            report.append(f"- {item['id']}: fetched {item['fetched']}; matched {item['matched']}; candidates {item['candidate']}; probe-eligible {item.get('probe_eligible', 0)}; output-eligible {item['output_eligible']} ({eligibility})")
            if item.get("usage_note"):
                report.append(f"  use: {item['usage_note']}")
    report.extend(["", "Failures (counts only; URLs omitted):"])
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
