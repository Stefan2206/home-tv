#!/usr/bin/env python3
"""Build one stable M3U from public IPTV-org playlists using only stdlib."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
QUALITY_RE = re.compile(r"\b(2160|1080|720|576|540|480|360|270|240)p\b", re.I)
DECORATION_RE = re.compile(r"\s*(?:\([^)]*(?:p|HD|Germany|Deutschland)[^)]*\)|\[[^]]*\])", re.I)


@dataclass
class Channel:
    name: str
    url: str
    attrs: dict[str, str] = field(default_factory=dict)
    directives: list[str] = field(default_factory=list)
    source_index: int = 0


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize(value: str) -> str:
    value = DECORATION_RE.sub("", value)
    value = re.sub(r"\s+(?:UHD|FHD|HD|SD)\s*$", "", value, flags=re.I)
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def channel_key(channel: Channel) -> str:
    tvg_id = base_tvg_id(channel.attrs.get("tvg-id", ""))
    return f"id:{tvg_id.casefold()}" if tvg_id else f"name:{normalize(channel.name)}"


def base_tvg_id(value: str) -> str:
    return re.sub(r"@(SD|HD|FHD|UHD|4K)$", "", value, flags=re.I)


def quality(channel: Channel) -> str:
    match = QUALITY_RE.search(channel.name)
    if match:
        pixels = int(match.group(1))
        if pixels == 1080:
            return "1080p"
        if pixels == 720:
            return "720p"
        if pixels == 2160:
            return "2160p"
        return "SD"
    marker = f"{channel.name} {channel.attrs.get('tvg-id', '')}".upper()
    if "@HD" in marker or re.search(r"\bHD\b", marker):
        return "HD-unspecified"
    return "SD/unknown"


def preference(channel: Channel) -> tuple[int, int, int, int]:
    # This variant played in the user's IPTVX test in Dubai without a VPN.
    if (
        channel.attrs.get("tvg-id", "").casefold() == "rtlzwei.de@sd"
        and channel.name.casefold() == "rtl zwei"
        and channel.url == "https://dash4.antik.sk/live/test_rtl_zwei_tizen/playlist.m3u8"
    ):
        return (100, 0, 1, -channel.source_index)

    q = quality(channel)
    q_score = {"1080p": 50, "720p": 40, "2160p": 30, "HD-unspecified": 25,
               "SD": 20, "SD/unknown": 10}[q]
    flags = channel.name.casefold()
    available_score = -20 if "offline" in flags else (-10 if "geo-blocked" in flags else 0)
    secure_score = 1 if channel.url.startswith("https://") else 0
    return q_score, available_score, secure_score, -channel.source_index


def parse_m3u(text: str, source_index: int = 0) -> tuple[list[Channel], list[str]]:
    lines = [line.strip() for line in text.replace("\r\n", "\n").split("\n")]
    epg_urls: list[str] = []
    if lines and lines[0].startswith("#EXTM3U"):
        for key, value in ATTR_RE.findall(lines[0]):
            if key in {"url-tvg", "x-tvg-url"}:
                epg_urls.extend(part.strip() for part in value.split(",") if part.strip())
    channels: list[Channel] = []
    pending: tuple[str, dict[str, str]] | None = None
    directives: list[str] = []
    for line in lines[1:]:
        if line.startswith("#EXTINF:"):
            left, sep, name = line.partition(",")
            if not sep:
                pending = None
                directives = []
                continue
            pending = (name.strip(), dict(ATTR_RE.findall(left)))
            directives = []
        elif pending and line.startswith("#"):
            directives.append(line)
        elif pending and line:
            name, attrs = pending
            if line.startswith(("http://", "https://")):
                channels.append(Channel(name, line, attrs, directives.copy(), source_index))
            pending = None
            directives = []
    return channels, epg_urls


def deduplicate(channels: Iterable[Channel]) -> tuple[list[Channel], int]:
    chosen: dict[str, Channel] = {}
    seen_urls: set[str] = set()
    removed = 0
    for channel in channels:
        key = channel_key(channel)
        if channel.url in seen_urls:
            removed += 1
            continue
        current = chosen.get(key)
        if current is None:
            chosen[key] = channel
            seen_urls.add(channel.url)
        elif preference(channel) > preference(current):
            seen_urls.discard(current.url)
            chosen[key] = channel
            seen_urls.add(channel.url)
            removed += 1
        else:
            removed += 1
    return list(chosen.values()), removed


def fetch(url: str, timeout: int, user_agent: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8-sig")


def extinf(channel: Channel, group: str, display_name: str | None = None) -> str:
    attrs = dict(channel.attrs)
    attrs["group-title"] = group
    attr_text = " ".join(f'{key}="{value}"' for key, value in attrs.items())
    return f"#EXTINF:-1 {attr_text},{display_name or channel.name}".replace("-1 ,", "-1,")


def render(catalog: list[Channel], epg_urls: list[str], favorites: list[dict]) -> tuple[str, list[str], list[str]]:
    by_name = {normalize(channel.name): channel for channel in catalog}
    by_id = {base_tvg_id(channel.attrs.get("tvg-id", "")).casefold(): channel for channel in catalog
             if channel.attrs.get("tvg-id")}
    favorite_channels: list[tuple[str, Channel]] = []
    missing: list[str] = []
    for favorite in favorites:
        match = next((by_id.get(tvg_id.casefold()) for tvg_id in favorite.get("tvg_ids", [])
                      if by_id.get(tvg_id.casefold())), None)
        if match is None:
            match = next((by_name.get(normalize(alias)) for alias in favorite["aliases"]
                          if by_name.get(normalize(alias))), None)
        if match:
            favorite_channels.append((favorite["name"], match))
        else:
            missing.append(favorite["name"])
    header = "#EXTM3U"
    unique_epg = list(dict.fromkeys(epg_urls))
    if unique_epg:
        header += f' x-tvg-url="{",".join(unique_epg)}"'
    lines = [header]
    for display_name, channel in favorite_channels:
        lines.extend([extinf(channel, "Favorites", display_name), *channel.directives, channel.url])
    for channel in sorted(catalog, key=lambda item: (normalize(item.name), item.name.casefold())):
        lines.extend([extinf(channel, "All Channels A-Z"), *channel.directives, channel.url])
    return "\n".join(lines) + "\n", [name for name, _ in favorite_channels], missing


def atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def build(config_path: Path, output_path: Path, status_path: Path, source_files: list[Path] | None = None) -> int:
    started = utc_now()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    source_reports: list[dict] = []
    all_channels: list[Channel] = []
    epg_urls: list[str] = []
    try:
        if source_files and len(source_files) != len(config["sources"]):
            raise ValueError("The number of --source-file values must match config sources")
        for index, url in enumerate(config["sources"]):
            text = (source_files[index].read_text(encoding="utf-8-sig") if source_files else
                    fetch(url, config["request_timeout_seconds"], config["user_agent"]))
            channels, source_epg = parse_m3u(text, index)
            if not channels:
                raise ValueError(f"Source contained no playable HTTP(S) entries: {url}")
            all_channels.extend(channels)
            epg_urls.extend(source_epg)
            source_reports.append({"url": url, "entries": len(channels), "status": "ok"})
        catalog, removed = deduplicate(all_channels)
        if len(catalog) < int(config["minimum_channels"]):
            raise ValueError(f"Safety check failed: only {len(catalog)} channels")
        playlist, found, missing = render(catalog, epg_urls, config["favorites"])
        reparsed, _ = parse_m3u(playlist)
        expected_entries = len(catalog) + len(found)
        if len(reparsed) != expected_entries:
            raise ValueError(f"Output validation failed: {len(reparsed)} of {expected_entries} entries")
        counts: dict[str, int] = {}
        for channel in catalog:
            counts[quality(channel)] = counts.get(quality(channel), 0) + 1
        report = {
            "status": "ok", "started_at": started, "finished_at": utc_now(),
            "sources": source_reports, "source_entries": len(all_channels),
            "catalog_channels": len(catalog), "output_entries": expected_entries,
            "duplicate_candidates_removed": removed, "resolution_counts": counts,
            "favorites_found": found, "favorites_missing": missing,
            "last_good_output_retained": False,
            "note": "Availability and licensing are not independently verified by this workflow. See README."
        }
        atomic_text(output_path, playlist)
        atomic_text(status_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return 0
    except Exception as exc:
        report = {
            "status": "failed", "started_at": started, "finished_at": utc_now(),
            "sources": source_reports, "error": f"{type(exc).__name__}: {exc}",
            "last_good_output_retained": output_path.exists()
        }
        atomic_text(status_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(report["error"], file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--output", type=Path, default=ROOT / "home-tv.m3u")
    parser.add_argument("--status", type=Path, default=ROOT / "status.json")
    parser.add_argument("--source-file", type=Path, action="append", default=[])
    args = parser.parse_args()
    return build(args.config, args.output, args.status, args.source_file or None)


if __name__ == "__main__":
    raise SystemExit(main())
