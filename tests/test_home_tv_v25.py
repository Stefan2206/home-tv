import json
import tempfile
import unittest

from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch
from src import build_playlist as bp


DE = 'https://test.invalid/languages/deu.m3u'
EN = 'https://test.invalid/languages/eng.m3u'
INDEX = 'https://test.invalid/index.category.m3u'


def channel(name, ident, url, index=0):
    return bp.Channel(
        name,
        'https://test.invalid/' + url,
        {'tvg-id': ident},
        [],
        index
    )


class HomeTV25Tests(unittest.TestCase):

    def test_german_alias_recovers_regional_id_only_in_german_source(self):

        sat = {
            'name': 'SAT.1',
            'tvg_ids': ['SAT1.de'],
            'aliases': ['Sat.1 Schweiz', 'SAT.1'],
            'allow_source_alias_match': True,
            'alias_language': 'deu'
        }

        good = channel(
            'SAT.1 Schweiz (720p)',
            'SAT1.de@Schweiz',
            'sat'
        )

        gold = channel(
            'SAT.1 Gold',
            'SAT1Gold.de',
            'gold'
        )

        foreign = channel(
            'SAT.1',
            'SAT1.it',
            'foreign',
            2
        )

        candidates = bp.candidates_for(
            sat,
            [good, gold, foreign],
            [DE, EN, INDEX],
            {
                'require_configured_ids_for_regional_favorites': True
            }
        )

        self.assertEqual(
            [c.url for c in candidates],
            [good.url]
        )


    def test_tlc_languages_are_separate_and_asia_eligible(self):

        ger = channel(
            'TLC (Germany) (576p)',
            'TLC.de@SD',
            'tlc-de'
        )

        asia = channel(
            'TLC Asia (1080p)',
            'TLC.asia',
            'tlc-asia',
            1
        )

        other = channel(
            'TLC (Poland)',
            'TLC.pl',
            'tlc-pl',
            2
        )

        english = {
            'name': 'TLC English',
            'tvg_ids': ['TLC.uk'],
            'aliases': ['TLC', 'TLC Asia'],
            'strict_language': True,
            'language': 'eng'
        }

        german = {
            'name': 'TLC Deutsch',
            'tvg_ids': ['TLC.de'],
            'aliases': ['TLC (Germany)'],
            'strict_language': True,
            'language': 'deu'
        }

        for f, expected in [
            (english, asia),
            (german, ger)
        ]:

            candidates = bp.candidates_for(
                f,
                [ger, asia, other],
                [DE, EN, INDEX],
                {}
            )

            self.assertEqual(
                [c.url for c in candidates],
                [expected.url]
            )

        self.assertEqual(
            bp.candidates_for(
                english,
                [ger, other],
                [DE, EN, INDEX],
                {}
            ),
            []
        )


    def test_device_match_precedes_hd_and_is_not_removed_by_runner_failure(self):

        f = {
            'name': 'ZDF',
            'tvg_ids': ['ZDF.de'],
            'device_preference': {
                'sources': [DE],
                'source_names': ['ZDF']
            }
        }

        preferred = channel(
            'ZDF',
            'ZDF.de@SD',
            'local'
        )

        hd = channel(
            'ZDF HD (1080p)',
            'ZDF.de@HD',
            'other'
        )

        opts = {
            'retain_device_preferred': True,
            'remove_failed_channels': True,
            'retry_attempts': 1,
            'compare_working_candidates': 3
        }

        ranked = bp.candidates_for(
            f,
            [hd, preferred],
            [DE],
            opts
        )

        self.assertEqual(
            ranked[0].url,
            preferred.url
        )

        self.assertTrue(
            ranked[0].device_preferred
        )

        with patch.object(
            bp,
            'probe_stream',
            side_effect=lambda c, o: (
                c.url == hd.url,
                'mock'
            )
        ):

            selected, report = bp.pick_favorite(
                f,
                ranked,
                opts,
                {},
                True
            )

        self.assertEqual(
            selected.url,
            preferred.url
        )

        self.assertEqual(
            report['status'],
            'device_source_match_runner_unverified'
        )

        self.assertIsNone(
            report['last_working']
        )

        self.assertTrue(
            report['device_source_name_match']
        )


    def test_ambiguous_device_name_not_treated_as_preference(self):

        f = {
            'name': 'ZDF',
            'device_preference': {
                'sources': [DE],
                'source_names': ['ZDF']
            }
        }

        a = channel(
            'ZDF',
            'ZDF.de',
            'a'
        )

        b = channel(
            'ZDF',
            'ZDF.de',
            'b'
        )

        self.assertFalse(
            bp.device_matches(
                f,
                [a, b],
                [DE]
            )
        )


    def test_measured_resolution_can_override_nominal_ranking(self):

        f = {
            'name': 'ZDF',
            'tvg_ids': ['ZDF.de']
        }

        first = channel(
            'ZDF (1080p)',
            'ZDF.de',
            'a'
        )

        second = channel(
            'ZDF',
            'ZDF.de',
            'b'
        )

        def probe(c, o):

            o['_probe_metrics'].update(
                height=540
                if c.url == first.url
                else 1080
            )

            return True, 'video_decoded'

        with patch.object(
            bp,
            'probe_stream',
            side_effect=probe
        ):

            selected, report = bp.pick_favorite(
                f,
                [first, second],
                {
                    'compare_working_candidates': 3
                },
                {},
                True
            )

        self.assertEqual(
            selected.url,
            second.url
        )

        self.assertEqual(
            report['measured_resolution']['height'],
            1080
        )


    def test_ffmpeg_measured_resolution(self):

        c = channel(
            'ZDF',
            'ZDF.de',
            'a'
        )

        metrics = {}

        result = CompletedProcess(
            [],
            0,
            'frame=120\nout_time_us=5000000\n',
            (
                'Input #0\n'
                ' Video: h264, 640x360\n'
                'Output #0, null\n'
                ' Stream #0:0: Video: wrapped_avframe, '
                'yuv420p, 1920x1080'
            )
        )

        with patch.object(
            bp.subprocess,
            'run',
            return_value=result
        ):

            self.assertEqual(
                bp.probe_stream(
                    c,
                    {
                        '_probe_metrics': metrics
                    }
                ),
                (
                    True,
                    'video_decoded'
                )
            )

        self.assertEqual(
            metrics,
            {
                'width': 1920,
                'height': 1080
            }
        )


    def test_optional_international_source_failure_does_not_replace_good_catalog(self):

        with tempfile.TemporaryDirectory() as tmp:

            d = Path(tmp)

            config = {
                'sources': [DE, INDEX],
                'optional_source_urls': [INDEX],
                'favorites': [],
                'minimum_channels': 1,
                'request_timeout_seconds': 1,
                'user_agent': 'test',
                'stream_validation': {
                    'enabled': False
                },
                'epg_sources': []
            }

            cp = d / 'config.json'

            cp.write_text(
                json.dumps(config)
            )

            def fetch(url, *args):

                if url == INDEX:

                    raise OSError(
                        'optional source offline'
                    )

                return (
                    '#EXTM3U\n'
                    '#EXTINF:-1 tvg-id="ZDF.de",ZDF\n'
                    'https://test.invalid/a\n'
                )

            with patch.object(
                bp,
                'fetch',
                side_effect=fetch
            ):

                self.assertEqual(
                    bp.build(
                        cp,
                        d / 'out.m3u',
                        d / 'status.json'
                    ),
                    0
                )

            status = json.loads(
                (d / 'status.json').read_text()
            )

            self.assertEqual(
                status['sources'][1]['status'],
                'failed'
            )

            self.assertEqual(
                status['catalog_channels'],
                1
            )


    def test_alternative_group_keeps_same_identity_variant(self):

        with tempfile.TemporaryDirectory() as tmp:

            d = Path(tmp)

            config = {
                'sources': [DE],
                'favorites': [
                    {
                        'name': 'ZDF',
                        'tvg_ids': ['ZDF.de']
                    }
                ],
                'minimum_channels': 1,
                'request_timeout_seconds': 1,
                'user_agent': 'test',
                'stream_validation': {
                    'enabled': False,
                    'include_favorite_alternatives': True
                },
                'epg_sources': []
            }

            cp = d / 'config.json'

            cp.write_text(
                json.dumps(config)
            )

            source = d / 'source.m3u'

            source.write_text(
                '#EXTM3U\n'
                '#EXTINF:-1 tvg-id="ZDF.de",ZDF (1080p)\n'
                'https://test.invalid/a\n'
                '#EXTINF:-1 tvg-id="ZDF.de",ZDF\n'
                'https://test.invalid/b\n'
            )

            output = d / 'out.m3u'

            status = d / 'status.json'

            self.assertEqual(
                bp.build(
                    cp,
                    output,
                    status,
                    [source]
                ),
                0
            )

            channels, _ = bp.parse_m3u(
                output.read_text()
            )

            self.assertEqual(
                [
                    c.attrs['group-title']
                    for c in channels
                ],
                [
                    'Favorites',
                    'All Channels A-Z',
                    'Favorite alternatives'
                ]
            )

            self.assertEqual(
                channels[-1].url,
                'https://test.invalid/b'
            )

            self.assertEqual(
                json.loads(
                    status.read_text()
                )['favorite_alternative_entries'],
                1
            )


if __name__ == '__main__':

    unittest.main()
