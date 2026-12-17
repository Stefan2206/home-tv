#!/usr/bin/env python3
"""Build a full IPTV catalog and validate favorite streams with FFmpeg."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import time
import sys
import tempfile
import unicodedata
import urllib.request

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
VERSION = '2.5'

_EPG_ROOT = 'https://epgshare01.online/epgshare01/'

DEFAULT_EPG_SOURCES = [
    {
        'name': name,
        'ids_url': f'{_EPG_ROOT}epg_ripper_{region}1.txt',
        'url': f'{_EPG_ROOT}epg_ripper_{region}1.xml.gz'
    }
    for name, region in [
        ('Germany', 'DE'),
        ('Switzerland', 'CH'),
        ('United Kingdom', 'UK'),
        ('New Zealand', 'NZ')
    ]
]

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')

QUALITY_RE = re.compile(
    r'\b(2160|1080|720|576|540|480|360|270|240)p\b',
    re.I
)

DECORATION_RE = re.compile(
    r'\s*(?:\([^)]*(?:p|HD|Germany|Deutschland)[^)]*\)|\[[^]]*\])',
    re.I
)


@dataclass
class Channel:
    name: str
    url: str
    attrs: dict[str, str] = field(default_factory=dict)
    directives: list[str] = field(default_factory=list)
    source_index: int = 0
    device_preferred: bool = False


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace('+00:00', 'Z')
    )


def normalize(value: str) -> str:
    value = DECORATION_RE.sub('', value)

    value = re.sub(
        r'\s+(?:UHD|FHD|HD|SD)\s*$',
        '',
        value,
        flags=re.I
    )

    value = (
        unicodedata.normalize('NFKD', value)
        .encode('ascii', 'ignore')
        .decode()
    )

    return re.sub(
        r'[^a-z0-9]+',
        '',
        value.casefold()
    )


def match_name(value: str) -> str:
    value = re.sub(r'\[[^]]*\]', '', value)

    value = re.sub(
        r'\(\s*(?:\d{3,4}p|HD|FHD|UHD|SD)\s*\)',
        '',
        value,
        flags=re.I
    )

    value = re.sub(
        r'\s+(?:\d{3,4}p|HD|FHD|UHD|SD)\s*$',
        '',
        value,
        flags=re.I
    )

    value = (
        unicodedata.normalize('NFKD', value)
        .encode('ascii', 'ignore')
        .decode()
    )

    return re.sub(r'[^a-z0-9]+', '', value.casefold())


def language_members(
    channels: list[Channel],
    sources: list[str],
    language: str
) -> set[str]:

    indexes = {
        i
        for i, url in enumerate(sources)
        if urlsplit(url).path.rstrip('/').endswith(
            f'/languages/{language}.m3u'
        )
    }

    return {
        probe_signature(c)
        for c in channels
        if c.source_index in indexes
    }


def device_matches(
    favorite: dict,
    channels: list[Channel],
    sources: list[str]
) -> set[str]:

    """
    Prefer a device-tested source/name combination only
    if it identifies one distinct playback candidate.

    A screenshot does not identify a URL, so this is
    a preference, not a verified stream pin.
    """

    spec = favorite.get('device_preference') or {}

    titles = {
        v.strip().casefold()
        for v in spec.get('source_names', [])
    }

    urls = set(spec.get('sources', []))

    signatures = {
        probe_signature(c)
        for c in channels
        if 0 <= c.source_index < len(sources)
        and sources[c.source_index] in urls
        and c.name.strip().casefold() in titles
    }

    return signatures if len(signatures) == 1 else set()


def channel_key(channel: Channel) -> str:
    tvg_id = base_tvg_id(
        channel.attrs.get('tvg-id', '')
    )

    if tvg_id:
        return f'id:{tvg_id.casefold()}'

    return f'name:{normalize(channel.name)}'


def base_tvg_id(value: str) -> str:
    return re.sub(
        r'@(SD|HD|FHD|UHD|4K)$',
        '',
        value,
        flags=re.I
    )


def quality(channel: Channel) -> str:
    match = QUALITY_RE.search(channel.name)

    if match:
        pixels = int(match.group(1))

        if pixels == 1080:
            return '1080p'

        if pixels == 720:
            return '720p'

        if pixels == 2160:
            return '2160p'

        return 'SD'

    marker = (
        f"{channel.name} "
        f"{channel.attrs.get('tvg-id', '')}"
    ).upper()

    if '@HD' in marker or re.search(r'\bHD\b', marker):
        return 'HD-unspecified'

    return 'SD/unknown'


def preference(channel: Channel) -> tuple[int, int, int, int]:

    if (
        channel.attrs.get('tvg-id', '').casefold()
        == 'rtlzwei.de@sd'
        and channel.name.casefold() == 'rtl zwei'
        and channel.url
        == 'https://dash4.antik.sk/live/test_rtl_zwei_tizen/playlist.m3u8'
    ):
        return (100, 0, 1, -channel.source_index)

    q = quality(channel)

    q_score = {
        '1080p': 50,
        '720p': 40,
        '2160p': 30,
        'HD-unspecified': 25,
        'SD': 20,
        'SD/unknown': 10
    }[q]

    flags = channel.name.casefold()

    available_score = (
        -20 if 'offline' in flags
        else -10 if 'geo-blocked' in flags
        else 0
    )

    secure_score = (
        1 if channel.url.startswith('https://')
        else 0
    )

    return (
        q_score,
        available_score,
        secure_score,
        -channel.source_index
    )


def parse_m3u(
    text: str,
    source_index: int = 0
) -> tuple[list[Channel], list[str]]:

    lines = [
        line.strip()
        for line in text.lstrip('\ufeff').splitlines()
    ]

    while lines and not lines[0]:
        lines.pop(0)

    epg_urls: list[str] = []

    if lines and lines[0].startswith('#EXTM3U'):

        for key, value in ATTR_RE.findall(lines[0]):

            if key in {'url-tvg', 'x-tvg-url'}:

                epg_urls.extend(
                    part.strip()
                    for part in value.split(',')
                    if part.strip()
                )

    channels: list[Channel] = []

    pending: tuple[str, dict[str, str]] | None = None

    directives: list[str] = []

    for line in lines[1:]:

        if line.startswith('#EXTINF:'):

            quoted = False
            split_at = None

            for pos, char in enumerate(line):

                if char == '"':
                    quoted = not quoted

                elif char == ',' and not quoted:
                    split_at = pos
                    break

            if split_at is not None:

                left = line[:split_at]
                sep = ','
                name = line[split_at + 1:]

            else:

                left = line
                sep = ''
                name = ''

            if not sep:

                pending = None
                directives = []
                continue

            pending = (
                name.strip(),
                dict(ATTR_RE.findall(left))
            )

            directives = []

        elif pending and line.startswith('#'):

            directives.append(line)

        elif pending and line:

            name, attrs = pending

            if line.startswith(('http://', 'https://')):

                channels.append(
                    Channel(
                        name,
                        line,
                        attrs,
                        directives.copy(),
                        source_index
                    )
                )

            pending = None
            directives = []

    return channels, epg_urls


def deduplicate(
    channels: Iterable[Channel]
) -> tuple[list[Channel], int]:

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


def fetch(
    url: str,
    timeout: int,
    user_agent: str
) -> str:

    request = urllib.request.Request(
        url,
        headers={'User-Agent': user_agent}
    )

    with urllib.request.urlopen(
        request,
        timeout=timeout
    ) as response:

        return response.read().decode('utf-8-sig')


def extinf(
    channel: Channel,
    group: str,
    display_name: str | None = None,
    epg_id: str | None = None
) -> str:

    attrs = dict(channel.attrs)

    attrs['group-title'] = group

    if display_name:
        attrs['tvg-name'] = display_name

    if epg_id:
        attrs['tvg-id'] = epg_id

    attr_text = ' '.join(
        f'{key}="{value}"'
        for key, value in attrs.items()
    )

    return (
        f'#EXTINF:-1 {attr_text},'
        f'{display_name or channel.name}'
    ).replace('-1 ,', '-1,')


def favorite_ids(favorite: dict) -> list[str]:

    return [
        base_tvg_id(value).casefold()
        for value in favorite.get('tvg_ids', [])
    ]


def strict_language(favorite: dict) -> str:

    if favorite.get('strict_language'):

        language = favorite.get(
            'language',
            ''
        ).casefold()

        if not language:

            raise ValueError(
                f"Strict language missing for "
                f"{favorite['name']}"
            )

        return language

    return ''


def stream_key(channel: Channel) -> tuple:

    return (
        channel.url,
        channel.attrs.get('tvg-id', '').casefold(),
        channel.attrs.get('http-user-agent', ''),
        channel.attrs.get('http-referrer', ''),
        tuple(channel.directives)
    )


def candidates_for(
    favorite: dict,
    channels: list[Channel],
    sources: list[str],
    options: dict
) -> list[Channel]:

    ids = favorite_ids(favorite)

    aliases = {
        match_name(alias)
        for alias in favorite.get('aliases', [])
    }

    device_signatures = device_matches(
        favorite,
        channels,
        sources
    )

    alias_language = favorite.get(
        'alias_language',
        ''
    )

    alias_members = (
        language_members(
            channels,
            sources,
            alias_language
        )
        if alias_language
        else set()
    )

    regional_aliases = (
        bool(favorite.get('allow_source_alias_match'))
        and bool(alias_language)
    )

    language = strict_language(favorite)

    regional_id_only = (
        bool(ids)
        and not favorite.get('language')
        and bool(
            options.get(
                'require_configured_ids_for_regional_favorites',
                False
            )
        )
    )

    if language:

        aliases.add(
            match_name(favorite['name'])
        )

        aliases.add(
            match_name(
                re.sub(
                    ' English$',
                    '',
                    favorite['name'],
                    flags=re.I
                )
            )
        )

        lang_indexes = {
            i
            for i, url in enumerate(sources)
            if urlsplit(url).path.rstrip('/').endswith(
                f'/languages/{language}.m3u'
            )
        }

        eligible = {
            probe_signature(channel)
            for channel in channels
            if channel.source_index in lang_indexes
        }

    else:

        eligible = None

    priority = list(
        options.get(
            'quality_priority',
            [
                '1080p',
                '720p',
                '2160p',
                '540p',
                '480p',
                '360p',
                'unknown'
            ]
        )
    )

    for marker, before in [
        ('HD-unspecified', '540p'),
        ('576p', '540p')
    ]:

        if marker not in priority:

            index = (
                priority.index(before)
                if before in priority
                else len(priority)
            )

            priority.insert(index, marker)

    def rank(channel: Channel) -> tuple:

        tvg_id = base_tvg_id(
            channel.attrs.get('tvg-id', '')
        ).casefold()

        id_rank = (
            len(ids) - ids.index(tvg_id)
            if tvg_id in ids
            else 0
        )

        match = QUALITY_RE.search(channel.name)

        q = (
            match.group(0).lower()
            if match
            else 'HD-unspecified'
            if quality(channel) == 'HD-unspecified'
            else 'unknown'
        )

        q_rank = (
            len(priority) - priority.index(q)
            if q in priority
            else 0
        )

        return (
            int(
                probe_signature(channel)
                in device_signatures
            ),
            id_rank,
            int(preference(channel)[0] == 100),
            q_rank,
            *preference(channel)
        )

    matches: dict[tuple, Channel] = {}

    for channel in channels:

        tvg_id = base_tvg_id(
            channel.attrs.get('tvg-id', '')
        ).casefold()

        alias_match = (
            match_name(channel.name) in aliases
        )

        if tvg_id not in ids and not alias_match:

            continue

        signature = probe_signature(channel)

        regional_alias_match = (
            regional_aliases
            and alias_match
            and signature in alias_members
        )

        if (
            regional_id_only
            and tvg_id not in ids
            and not regional_alias_match
        ):

            continue

        if eligible is not None:

            if signature not in eligible:

                continue

            region = (
                tvg_id.split('@', 1)[0]
                .rsplit('.', 1)[-1]
            )

            if (
                language == 'eng'
                and region in {'de', 'at', 'ch'}
            ):

                continue

        key = stream_key(channel)

        if (
            key not in matches
            or rank(channel) > rank(matches[key])
        ):

            matches[key] = channel

    return sorted(
        (
            replace(
                c,
                device_preferred=(
                    probe_signature(c)
                    in device_signatures
                )
            )
            for c in matches.values()
        ),
        key=rank,
        reverse=True
    )


def http_input_options(
    channel: Channel
) -> list[str]:

    attrs = {
        key.casefold(): value
        for key, value in channel.attrs.items()
    }

    for directive in channel.directives:

        key, sep, value = directive.partition('=')

        if sep and key.casefold() in {
            '#extvlcopt:http-user-agent',
            '#extvlcopt:http-referrer',
            '#extvlcopt:http-referer'
        }:

            attrs[
                key.split(':', 1)[1].casefold()
            ] = value

    result = []

    for flag, keys in [

        (
            '-user_agent',
            ('http-user-agent', 'user-agent')
        ),

        (
            '-referer',
            (
                'http-referrer',
                'http-referer',
                'referrer',
                'referer'
            )
        )

    ]:

        value = next(
            (
                attrs[key]
                for key in keys
                if attrs.get(key)
            ),
            None
        )

        if value and not any(
            char in value for char in '\r\n'
        ):

            result.extend([flag, value])

    return result


def probe_signature(channel: Channel) -> str:

    payload = json.dumps(
        [
            channel.url,
            http_input_options(channel)
        ]
    )

    return hashlib.sha256(
        payload.encode('utf-8')
    ).hexdigest()


def probe_stream(
    channel: Channel,
    options: dict
) -> tuple[bool, str]:

    """
    Decode a real video sample instead of
    checking only HTTP availability.
    """

    duration = max(
        1,
        int(
            options.get(
                'sample_duration_seconds',
                5
            )
        )
    )

    timeout = max(
        duration + 2,
        int(
            options.get(
                'timeout_seconds',
                20
            )
        )
    )

    reject_black = bool(
        options.get(
            'reject_black_video',
            True
        )
    )

    black_threshold = duration * 0.8

    filters = (

        [
            '-vf',
            (
                f'blackdetect=d={black_threshold:g}'
                ':pix_th=0.10:pic_th=0.98'
            )
        ]

        if reject_black
        else []

    )

    command = [

        'ffmpeg',

        '-hide_banner',

        '-loglevel',
        'info',

        '-nostdin',

        '-protocol_whitelist',
        'http,https,tcp,tls,crypto',

        '-rw_timeout',
        str(timeout * 1000000),

        *http_input_options(channel),

        '-i',
        channel.url,

        '-map',
        '0:v:0',

        '-map',
        '0:a:0?',

        *filters,

        '-t',
        str(duration),

        '-progress',
        'pipe:1',

        '-nostats',

        '-f',
        'null',

        '-'

    ]

    try:

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors='replace',
            timeout=timeout,
            check=False
        )

    except subprocess.TimeoutExpired:

        return False, 'timeout'

    frames = 0
    elapsed_us = 0

    for line in result.stdout.splitlines():

        key, _, value = line.partition('=')

        if (
            key == 'frame'
            and value.strip().isdigit()
        ):

            frames = max(
                frames,
                int(value)
            )

        if key == 'out_time_us':

            try:

                elapsed_us = max(
                    elapsed_us,
                    int(value)
                )

            except ValueError:

                pass

    if (
        result.returncode == 0
        and frames >= 2
        and elapsed_us >= duration * 800000
    ):

        if reject_black:

            black_durations = [

                float(value)

                for value in re.findall(
                    r'black_duration:([0-9]+(?:\.[0-9]+)?)',
                    result.stderr
                )

            ]

            if any(
                value >= black_threshold
                for value in black_durations
            ):

                return False, 'mostly_black_video'

        metrics = options.get('_probe_metrics')

        if metrics is not None:

            output = (

                result.stderr.rsplit(
                    'Output #0',
                    1
                )[-1]

                if 'Output #0' in result.stderr
                else ''

            )

            match = re.search(
                r'Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b',
                output
            )

            if match:

                metrics.update(
                    width=int(match.group(1)),
                    height=int(match.group(2))
                )

        return True, 'video_decoded'

    if result.returncode:

        return (
            False,
            f'ffmpeg_exit_{result.returncode}'
        )

    return False, 'insufficient_decoded_video'


def previous_details(status_path: Path) -> dict:

    try:

        previous = json.loads(
            status_path.read_text(
                encoding='utf-8'
            )
        )

        return {

            row['name']: row

            for row in previous.get(
                'favorite_details',
                []
            )

        }

    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError
    ):

        return {}


def pick_favorite(
    favorite: dict,
    candidates: list[Channel],
    options: dict,
    prior: dict,
    validate: bool
) -> tuple[Channel | None, dict]:

    name = favorite['name']

    language = strict_language(favorite)

    last_good = prior.get('last_working') or {}

    if (

        options.get(
            'require_configured_ids_for_regional_favorites',
            False
        )

        and not favorite.get('language')

        and favorite_ids(favorite)

    ):

        allowed_keys = {
            f'id:{value}'
            for value in favorite_ids(favorite)
        }

        if last_good.get('channel_key') not in allowed_keys:

            last_good = {}

    report = {

        'name': name,

        'language': language or None,

        'candidate_count': len(candidates),

        'attempts': [],

        'checked_at': (
            utc_now() if validate else None
        ),

        'last_working': last_good or None,

        'device_preferred_candidates': sum(
            c.device_preferred
            for c in candidates
        )

    }

    previous = next(

        (

            channel

            for channel in candidates

            if channel.url == last_good.get('url')

            and channel_key(channel)
            == last_good.get('channel_key')

        ),

        None

    )

    if (

        previous

        and not any(
            c.device_preferred
            for c in candidates
        )

        and options.get(
            'prefer_previous_working_stream',
            True
        )

    ):

        candidates = [

            previous,

            *[

                channel

                for channel in candidates

                if channel is not previous

            ]

        ]

    def finish(
        selected: Channel | None,
        status: str
    ):

        report.update({

            'status': status,

            'selected_channel': (
                selected.name
                if selected
                else None
            ),

            'selected_tvg_id': (
                selected.attrs.get('tvg-id')
                if selected
                else None
            ),

            'selected_quality': (

                QUALITY_RE.search(
                    selected.name
                ).group(0).lower()

                if selected
                and QUALITY_RE.search(
                    selected.name
                )

                else quality(selected)
                if selected
                else None

            ),

            'selected_url': (
                selected.url
                if selected
                else None
            ),

            'device_source_name_match': bool(
                selected
                and selected.device_preferred
            ),

            'retained_last_working': (
                status
                == 'last_known_good_unverified'
            )

        })

        return selected, report

    if not candidates:

        return finish(
            None,
            'not_found'
        )

    if not validate:

        return finish(
            candidates[0],
            'not_checked'
        )

    limited = candidates[

        :max(

            1,

            int(
                options.get(
                    'max_candidates_per_channel',
                    20
                )
            )

        )

    ]

    retries = max(

        1,

        int(
            options.get(
                'retry_attempts',
                2
            )
        )

    )

    preferred = next(

        (
            c
            for c in limited
            if c.device_preferred
        ),

        None

    )

    comparison_limit = max(

        1,

        min(

            5,

            int(
                options.get(
                    'compare_working_candidates',
                    1
                )
            )

        )

    )

    quality_order = {

        1080: 6,

        720: 5,

        2160: 4,

        576: 3,

        540: 2,

        480: 1

    }

    def accept(channel, metrics):

        report['last_working'] = {

            'url': channel.url,

            'channel_key': channel_key(channel),

            'checked_at': utc_now()

        }

        report['measured_resolution'] = (
            metrics or None
        )

        selected, detail = finish(
            channel,
            'working'
        )

        if metrics.get('height'):

            detail['selected_declared_quality'] = (
                detail['selected_quality']
            )

            detail['selected_quality'] = (
                f"{metrics['height']}p"
            )

        return selected, detail

    for attempt in range(
        1,
        retries + 1
    ):

        if attempt > 1:

            time.sleep(

                max(

                    0,

                    int(
                        options.get(
                            'retry_delay_seconds',
                            3
                        )
                    )

                )

            )

        best = None

        tested_since_success = 0

        seen = set()

        for channel in limited:

            signature = probe_signature(channel)

            if signature in seen:

                continue

            seen.add(signature)

            if best is not None:

                tested_since_success += 1

            metrics = {}

            ok, reason = probe_stream(

                channel,

                {
                    **options,
                    '_probe_metrics': metrics
                }

            )

            report['attempts'].append({

                'channel': channel.name,

                'tvg_id': channel.attrs.get('tvg-id'),

                'url': channel.url,

                'probe_signature': signature,

                'attempt': attempt,

                'status': (
                    'working' if ok else 'failed'
                ),

                'reason': reason,

                'measured_resolution': (
                    metrics or None
                )

            })

            if ok:

                if (
                    channel.device_preferred
                    or comparison_limit == 1
                ):

                    return accept(
                        channel,
                        metrics
                    )

                height = metrics.get(
                    'height',
                    0
                )

                score = (

                    quality_order.get(
                        height,
                        0
                    ),

                    height

                )

                if best is None or score > best[0]:

                    best = (
                        score,
                        channel,
                        metrics
                    )

                if height == 1080:

                    break

            if (

                best is not None

                and tested_since_success
                >= comparison_limit - 1

            ):

                break

        if best is not None:

            if (

                preferred is not None

                and options.get(
                    'retain_device_preferred',
                    False
                )

            ):

                return finish(

                    preferred,

                    'device_source_match_runner_unverified'

                )

            return accept(
                best[1],
                best[2]
            )

    if (

        preferred is not None

        and options.get(
            'retain_device_preferred',
            False
        )

    ):

        return finish(

            preferred,

            'device_source_match_runner_unverified'

        )

    if options.get(
        'remove_failed_channels',
        False
    ):

        return finish(
            None,
            'unavailable'
        )

    if (

        previous is not None

        and options.get(
            'retain_last_known_good',
            True
        )

    ):

        return finish(

            previous,

            'last_known_good_unverified'

        )

    return finish(
        candidates[0],
        'unavailable'
    )


def render_selected(
    catalog: list[Channel],
    epg_urls: list[str],
    selections: list[tuple[str, Channel]],
    epg_ids: dict[str, str] | None = None,
    alternatives: list[Channel] | None = None
) -> str:

    epg_ids = epg_ids or {}

    header = '#EXTM3U'

    unique_epg = list(
        dict.fromkeys(epg_urls)
    )

    if unique_epg:

        header += (

            f' x-tvg-url="{",".join(unique_epg)}"'

            f' url-tvg="{",".join(unique_epg)}"'

        )

    lines = [header]

    for display_name, channel in selections:

        lines.extend([

            extinf(

                channel,

                'Favorites',

                display_name,

                epg_ids.get(
                    channel_key(channel)
                )

            ),

            *channel.directives,

            channel.url

        ])

    for channel in sorted(

        catalog,

        key=lambda item: (

            normalize(item.name),

            item.name.casefold()

        )

    ):

        lines.extend([

            extinf(

                channel,

                'All Channels A-Z',

                epg_id=epg_ids.get(
                    channel_key(channel)
                )

            ),

            *channel.directives,

            channel.url

        ])

    for channel in alternatives or []:

        lines.extend([

            extinf(
                channel,
                'Favorite alternatives'
            ),

            *channel.directives,

            channel.url

        ])

    return '\n'.join(lines) + '\n'


def render(
    catalog: list[Channel],
    epg_urls: list[str],
    favorites: list[dict]
) -> tuple[str, list[str], list[str]]:

    """
    Compatibility helper for existing offline tests.
    """

    selected = []

    missing = []

    for favorite in favorites:

        matches = candidates_for(

            favorite,

            catalog,

            [],

            {}

        )

        if matches:

            selected.append(

                (
                    favorite['name'],
                    matches[0]
                )

            )

        else:

            missing.append(
                favorite['name']
            )

    return (

        render_selected(

            catalog,

            epg_urls,

            selected

        ),

        [name for name, _ in selected],

        missing

    )


def apply_favorite_selections(
    catalog: list[Channel],
    selections: list[tuple[str, Channel]]
) -> list[Channel]:

    """
    Update chosen streams without deleting existing
    A-Z channel identities.
    """

    chosen = {

        channel_key(channel): channel

        for channel in catalog

    }

    url_owner = {

        channel.url: key

        for key, channel in chosen.items()

    }

    for _, channel in selections:

        key = channel_key(channel)

        owner = url_owner.get(
            channel.url
        )

        if owner is not None and owner != key:

            continue

        previous = chosen.get(key)

        if previous is not None:

            url_owner.pop(
                previous.url,
                None
            )

        chosen[key] = channel

        url_owner[channel.url] = key

    return list(
        chosen.values()
    )


def epg_key(value: str) -> str:

    return re.sub(

        r'[\s._-]+',

        '',

        unicodedata.normalize(
            'NFKC',
            value
        ).casefold()

    )


def load_epg_metadata(
    config: dict,
    channels: list[Channel],
    source_files
):

    """
    Read companion channel-ID lists.

    No programme data is copied or hosted.
    Only unambiguous channel identifiers are matched.

    EPG failures do not abort the playlist build.
    """

    if source_files:

        return [], {}, []

    guides = config.get(

        'epg_sources',

        DEFAULT_EPG_SOURCES

    )

    urls = []

    reports = []

    raw_ids = {}

    normalized = {}

    for guide in guides:

        report = {

            'name': guide['name'],

            'url': guide['url']

        }

        reports.append(report)

        try:

            listing = fetch(

                guide['ids_url'],

                config['request_timeout_seconds'],

                config['user_agent']

            )

            ids = {

                guide_id

                for line in listing.splitlines()

                if re.fullmatch(

                    r'[^"<>\r\n]+\.[a-z]{2}',

                    (
                        guide_id := html.unescape(
                            line.strip()
                        )
                    ),

                    re.I

                )

            }

            if not ids:

                raise ValueError(
                    'No channel identifiers in the guide list'
                )

            for guide_id in ids:

                raw_ids.setdefault(

                    guide_id.casefold(),

                    set()

                ).add(guide_id)

                normalized.setdefault(

                    epg_key(guide_id),

                    set()

                ).add(guide_id)

            report.update(

                status='ok',

                available_ids=len(ids)

            )

            urls.append(
                guide['url']
            )

        except Exception as exc:

            report.update(

                status='failed',

                error=str(exc)

            )

    matched = {}

    aliases = {

        'mjh-sky-hgtv': 'HGTV.nz'

    }

    for channel in channels:

        tvg_id = base_tvg_id(
            channel.attrs.get('tvg-id', '')
        )

        if not tvg_id:

            continue

        lookup = aliases.get(

            tvg_id.casefold(),

            tvg_id

        )

        values = raw_ids.get(

            lookup.casefold(),

            set()

        )

        if not values and '@' not in lookup:

            if re.search(
                r'\.[a-z]{2}$',
                lookup,
                re.I
            ):

                values = normalized.get(

                    epg_key(lookup),

                    set()

                )

        if len(values) == 1:

            matched[
                channel_key(channel)
            ] = next(iter(values))

    guide_owners = {}

    for key, guide_id in matched.items():

        guide_owners.setdefault(

            guide_id.casefold(),

            set()

        ).add(key)

    for key, guide_id in list(matched.items()):

        if len(
            guide_owners[guide_id.casefold()]
        ) > 1:

            if key != f'id:{guide_id.casefold()}':

                del matched[key]

    return urls, matched, reports


def atomic_text(
    path: Path,
    content: str
) -> None:

    path.parent.mkdir(

        parents=True,

        exist_ok=True

    )

    fd, temp_name = tempfile.mkstemp(

        prefix=f'.{path.name}.',

        dir=path.parent

    )

    try:

        with os.fdopen(

            fd,

            'w',

            encoding='utf-8',

            newline='\n'

        ) as handle:

            handle.write(content)

        os.replace(
            temp_name,
            path
        )

    finally:

        if os.path.exists(temp_name):

            os.unlink(temp_name)


def fallback_language_matches(
    channel: Channel,
    source: dict,
    language: str
) -> bool:

    if not language:

        return True

    declared = channel.attrs.get(

        'tvg-language',

        ''

    ).strip()

    if declared:

        languages = {

            item.strip().casefold()

            for item in re.split(

                '[,;|/]',

                declared

            )

        }

        accepted = (

            {'eng', 'en', 'english'}

            if language == 'eng'

            else {
                'deu',
                'de',
                'ger',
                'german',
                'deutsch'
            }

            if language == 'deu'

            else {language}

        )

        return bool(
            languages & accepted
        )

    overrides = {

        base_tvg_id(tvg_id).casefold(): value.casefold()

        for tvg_id, value in source.get(

            'language_overrides',

            {}

        ).items()

    }

    tvg_id = base_tvg_id(

        channel.attrs.get(
            'tvg-id',
            ''
        )

    ).casefold()

    return overrides.get(tvg_id) == language


def apply_fallback_sources(
    results,
    config,
    sources,
    source_reports,
    prior,
    validate,
    source_files,
    workers
):

    fallback_sources = config.get(

        'fallback_sources',

        []

    )

    if not fallback_sources or source_files:

        return results

    unresolved = [

        i

        for i, (channel, detail)
        in enumerate(results)

        if detail['status'] not in {

            'working',

            'not_checked',

            'device_source_match_runner_unverified'

        }

    ]

    if not unresolved:

        return results

    optional_channels = []

    source_by_index = {}

    for source in fallback_sources:

        url = source['url']

        index = (
            len(sources)
            + len(source_by_index)
        )

        source_by_index[index] = source

        try:

            text = fetch(

                url,

                config['request_timeout_seconds'],

                config['user_agent']

            )

            channels, _ = parse_m3u(

                text,

                index

            )

            if not channels:

                raise ValueError(
                    'Fallback source contained no HTTP(S) entries'
                )

            optional_channels.extend(channels)

            source_reports.append({

                'url': url,

                'role': 'fallback',

                'entries': len(channels),

                'status': 'ok'

            })

        except Exception as exc:

            source_reports.append({

                'url': url,

                'role': 'fallback',

                'status': 'failed',

                'error': str(exc)

            })

    options = dict(

        config.get(
            'stream_validation',
            {}
        )

    )

    options['max_candidates_per_channel'] = min(

        10,

        max(

            1,

            int(

                options.get(
                    'max_candidates_per_channel',
                    20
                )

            )

        )

    )

    options['retry_attempts'] = 1

    def try_fallback(i):

        favorite = config['favorites'][i]

        original, detail = results[i]

        language = strict_language(favorite)

        eligible = [

            channel

            for channel in optional_channels

            if fallback_language_matches(

                channel,

                source_by_index[
                    channel.source_index
                ],

                language

            )

            and not (

                language == 'eng'

                and base_tvg_id(

                    channel.attrs.get(
                        'tvg-id',
                        ''
                    )

                ).split('@', 1)[0]
                .rsplit('.', 1)[-1]
                .casefold()

                in {'de', 'at', 'ch'}

            )

        ]

        matching_favorite = dict(favorite)

        matching_favorite['strict_language'] = False

        matching_favorite['aliases'] = (

            list(
                favorite.get(
                    'aliases',
                    []
                )
            )

            + [

                favorite['name'],

                re.sub(

                    ' English$',

                    '',

                    favorite['name'],

                    flags=re.I

                )

            ]

        )

        candidates = candidates_for(

            matching_favorite,

            eligible,

            [],

            options

        )

        tested_signatures = {

            item.get('probe_signature')

            for item in detail.get(
                'attempts',
                []
            )

        }

        candidates = [

            channel

            for channel in candidates

            if probe_signature(channel)
            not in tested_signatures

        ]

        if not candidates:

            detail['fallback_candidate_count'] = 0

            detail['fallback_status'] = 'not_found'

            return i, (original, detail)

        selected, fallback_detail = pick_favorite(

            favorite,

            candidates,

            options,

            prior.get(
                favorite['name'],
                {}
            ),

            validate

        )

        use_fallback = (

            selected is not None

            and (

                fallback_detail['status'] == 'working'

                or original is None

                or (

                    fallback_detail['status']
                    == 'last_known_good_unverified'

                    and detail['status']
                    != 'last_known_good_unverified'

                )

            )

        )

        merged = dict(

            fallback_detail

            if use_fallback

            else detail

        )

        merged['primary_status'] = detail['status']

        merged['fallback_status'] = (
            fallback_detail['status']
        )

        merged['fallback_candidate_count'] = (
            len(candidates)
        )

        merged['candidate_count'] = (

            detail['candidate_count']

            + len(candidates)

        )

        merged['attempts'] = (

            detail['attempts']

            + [

                {

                    **attempt,

                    'source': 'fallback'

                }

                for attempt
                in fallback_detail['attempts']

            ]

        )

        merged['selected_source'] = (

            'fallback'

            if use_fallback

            else 'primary'

        )

        if use_fallback:

            merged['selected_source_url'] = (

                source_by_index[
                    selected.source_index
                ]['url']

            )

        return (

            i,

            (

                selected
                if use_fallback
                else original,

                merged

            )

        )

    with ThreadPoolExecutor(
        max_workers=workers
    ) as pool:

        replacements = list(

            pool.map(

                try_fallback,

                unresolved

            )

        )

    updated = list(results)

    for i, result in replacements:

        updated[i] = result

    return updated


def build(
    config_path: Path,
    output_path: Path,
    status_path: Path,
    source_files: list[Path] | None = None,
    validate_local_sources: bool = False
) -> int:

    started = utc_now()

    source_reports: list[dict] = []

    all_channels: list[Channel] = []

    epg_urls: list[str] = []

    prior = previous_details(status_path)

    try:

        config = json.loads(

            config_path.read_text(
                encoding='utf-8'
            )

        )

        sources = config['sources']

        optional_source_urls = set(

            config.get(
                'optional_source_urls',
                []
            )

        )

        options = config.get(

            'stream_validation',

            {}

        )

        validate = (

            bool(
                options.get('enabled')
            )

            and (

                not source_files

                or validate_local_sources

            )

        )

        if validate:

            if options.get(

                'scope',

                'favorites'

            ) != 'favorites':

                raise ValueError(
                    'Only favorites validation is supported'
                )

            if (

                options.get(

                    'engine',

                    'ffmpeg'

                ).lower() != 'ffmpeg'

                or not shutil.which('ffmpeg')

            ):

                raise RuntimeError(
                    'FFmpeg is required for stream validation'
                )

        if (

            source_files

            and len(source_files) != len(sources)

        ):

            raise ValueError(

                'The number of --source-file values '

                'must match config sources'

            )

        for index, url in enumerate(sources):

            try:

                if source_files:

                    text = source_files[index].read_text(

                        encoding='utf-8-sig'

                    )

                else:

                    text = fetch(

                        url,

                        config['request_timeout_seconds'],

                        config['user_agent']

                    )

                channels, source_epg = parse_m3u(

                    text,

                    index

                )

                if not channels:

                    raise ValueError(
                        'Source contained no HTTP(S) entries'
                    )

            except Exception as exc:

                source_reports.append({

                    'url': url,

                    'status': 'failed',

                    'error': str(exc)

                })

                if (
                    url in optional_source_urls
                    and not source_files
                ):

                    continue

                raise

            all_channels.extend(channels)

            epg_urls.extend(source_epg)

            source_reports.append({

                'url': url,

                'entries': len(channels),

                'status': 'ok'

            })

        catalog, removed = deduplicate(

            all_channels

        )

        if len(catalog) < int(

            config['minimum_channels']

        ):

            raise ValueError(

                f'Safety check failed: '

                f'only {len(catalog)} channels'

            )

        def check(favorite: dict):

            candidates = candidates_for(

                favorite,

                all_channels,

                sources,

                options

            )

            return pick_favorite(

                favorite,

                candidates,

                options,

                prior.get(

                    favorite['name'],

                    {}

                ),

                validate

            )

        workers = max(

            1,

            min(

                12,

                int(

                    options.get(

                        'parallel_workers',

                        6

                    )

                )

            )

        )

        with ThreadPoolExecutor(
            max_workers=workers
        ) as pool:

            results = list(

                pool.map(

                    check,

                    config['favorites']

                )

            )

        results = apply_fallback_sources(

            results,

            config,

            sources,

            source_reports,

            prior,

            validate,

            source_files,

            workers

        )

        details = [

            detail

            for _, detail in results

        ]

        selections = [

            (

                detail['name'],

                channel

            )

            for channel, detail in results

            if channel is not None

        ]

        found = [

            name

            for name, _ in selections

        ]

        missing = [

            detail['name']

            for detail in details

            if detail['name'] not in found

        ]

        original_catalog_size = len(catalog)

        original_catalog_keys = {

            channel_key(channel)

            for channel in catalog

        }

        catalog = apply_favorite_selections(

            catalog,

            selections

        )

        if not original_catalog_keys.issubset({

            channel_key(channel)

            for channel in catalog

        }):

            raise ValueError(
                'A-Z catalog lost an existing channel identity'
            )

        if len(catalog) < int(

            config['minimum_channels']

        ):

            raise ValueError(
                'Safety check failed after applying favorites'
            )

        guide_urls, epg_ids, epg_reports = (

            load_epg_metadata(

                config,

                [

                    *catalog,

                    *(channel for _, channel in selections)

                ],

                source_files

            )

        )

        epg_urls.extend(guide_urls)

        alternatives = []

        if options.get(

            'include_favorite_alternatives',

            False

        ):

            selected_signatures = {

                probe_signature(ch)

                for _, ch in selections

            }

            seen = set(
                selected_signatures
            )

            details_by_name = {

                d['name']: d

                for d in details

            }

            for favorite in config['favorites']:

                aliases = {

                    match_name(v)

                    for v in favorite.get(
                        'aliases',
                        []
                    )

                }

                aliases.add(

                    match_name(
                        favorite['name']
                    )

                )

                aliases.add(

                    match_name(

                        re.sub(

                            ' (English|Deutsch)$',

                            '',

                            favorite['name'],

                            flags=re.I

                        )

                    )

                )

                ids = set(
                    favorite_ids(favorite)
                )

                related = []

                for ch in all_channels:

                    if (

                        base_tvg_id(

                            ch.attrs.get(
                                'tvg-id',
                                ''
                            )

                        ).casefold() in ids

                        or match_name(ch.name) in aliases

                    ):

                        signature = probe_signature(ch)

                        if signature not in seen:

                            seen.add(signature)

                            alternatives.append(ch)

                            related.append({

                                'name': ch.name,

                                'tvg_id': ch.attrs.get(
                                    'tvg-id'
                                ),

                                'source': sources[
                                    ch.source_index
                                ]

                            })

                details_by_name[

                    favorite['name']

                ]['alternative_entries'] = related

        playlist = render_selected(

            catalog,

            epg_urls,

            selections,

            epg_ids,

            alternatives

        )

        reparsed, _ = parse_m3u(

            playlist

        )

        expected_entries = (

            len(catalog)

            + len(found)

            + len(alternatives)

        )

        if len(reparsed) != expected_entries:

            raise ValueError(

                f'Output validation failed: '

                f'{len(reparsed)} of '

                f'{expected_entries} entries'

            )

        counts: dict[str, int] = {}

        for channel in catalog:

            resolution = quality(channel)

            counts[resolution] = (

                counts.get(
                    resolution,
                    0
                )

                + 1

            )

        report = {

            'status': 'ok',

            'started_at': started,

            'finished_at': utc_now(),

            'sources': source_reports,

            'version': VERSION,

            'source_entries': len(all_channels),

            'catalog_channels': len(catalog),

            'original_catalog_channels': (
                original_catalog_size
            ),

            'epg': {

                'sources': epg_reports,

                'urls': list(
                    dict.fromkeys(epg_urls)
                ),

                'matched_catalog_channels': sum(

                    channel_key(channel) in epg_ids

                    for channel in catalog

                ),

                'matched_favorites': sum(

                    channel_key(channel) in epg_ids

                    for _, channel in selections

                ),

                'note': (

                    'ID-list match only; '

                    'programme coverage in IPTVX '

                    'must be checked.'

                )

            },

            'favorite_entries': [

                {

                    'name': name,

                    'source_name': channel.name,

                    'source_tvg_id': channel.attrs.get(
                        'tvg-id'
                    ),

                    'exported_tvg_id': epg_ids.get(

                        channel_key(channel),

                        channel.attrs.get('tvg-id')

                    ),

                    'group': 'Favorites'

                }

                for name, channel in selections

            ],

            'output_entries': expected_entries,

            'favorite_alternative_entries': (
                len(alternatives)
            ),

            'favorites_device_source_match_runner_unverified': [

                detail['name']

                for detail in details

                if detail['status']
                == 'device_source_match_runner_unverified'

            ],

            'duplicate_candidates_removed': removed,

            'resolution_counts': counts,

            'favorites_found': found,

            'favorites_missing': missing,

            'favorites_not_found': [

                detail['name']

                for detail in details

                if detail['status'] == 'not_found'

            ],

            'favorites_excluded': missing,

            'favorites_working': [

                detail['name']

                for detail in details

                if detail['status'] == 'working'

            ],

            'favorites_unavailable': [

                detail['name']

                for detail in details

                if detail['status'] in {

                    'not_found',

                    'unavailable',

                    'last_known_good_unverified',

                    'device_source_match_runner_unverified'

                }

            ],

            'favorites_not_checked': [

                detail['name']

                for detail in details

                if detail['status'] == 'not_checked'

            ],

            'favorite_details': details,

            'stream_validation_enabled': validate,

            'last_good_output_retained': False,

            'note': (

                'Video samples and mostly-black frames '

                'are checked from the runner only. '

                'This does not identify programme content '

                'or rights slates. '

                'A-Z and favorite alternatives are not '

                'guaranteed playable. '

                'Device preferences match source and title '

                'only, not a verified device URL. '

                'Language is based on source classification, '

                'not speech analysis. '

                'Playback in Dubai and licensing '

                'are not guaranteed.'

            )

        }

        atomic_text(

            output_path,

            playlist

        )

        atomic_text(

            status_path,

            json.dumps(

                report,

                ensure_ascii=False,

                indent=2

            ) + '\n'

        )

        return 0

    except Exception as exc:

        report = {

            'status': 'failed',

            'started_at': started,

            'finished_at': utc_now(),

            'sources': source_reports,

            'error': f'{type(exc).__name__}: {exc}',

            'last_good_output_retained': (
                output_path.exists()
            ),

            'favorite_details': list(

                prior.values()

            )

        }

        atomic_text(

            status_path,

            json.dumps(

                report,

                ensure_ascii=False,

                indent=2

            ) + '\n'

        )

        print(

            report['error'],

            file=sys.stderr

        )

        return 1


def main() -> int:

    parser = argparse.ArgumentParser()

    parser.add_argument(

        '--config',

        type=Path,

        default=ROOT / 'config.json'

    )

    parser.add_argument(

        '--output',

        type=Path,

        default=ROOT / 'home-tv.m3u'

    )

    parser.add_argument(

        '--status',

        type=Path,

        default=ROOT / 'status.json'

    )

    parser.add_argument(

        '--source-file',

        type=Path,

        action='append',

        default=[]

    )

    parser.add_argument(

        '--validate-local-sources',

        action='store_true',

        help='Also probe URLs when using local playlist fixtures'

    )

    args = parser.parse_args()

    return build(

        args.config,

        args.output,

        args.status,

        args.source_file or None,

        args.validate_local_sources

    )


if __name__ == '__main__':

    raise SystemExit(main())
