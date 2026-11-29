"""How uploader.py decides whether the TV is in art mode when the answer is not obvious.

tv.art_mode is None until the TV has reported it, and from samsungframetv 4.2.0 again
after every close of the connection. Art API 6.0 says art mode is on while the TV is
in standby. Runs against an in-memory stand-in for the TV:

    python -m unittest discover -s tests -v
"""
import base64
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uploader  # noqa: E402

PNG_1X1 = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')
FILES = ['one.png', 'two.png', 'three.png']


class FakeTV:
    """Art mode the way samsungframetv 4.2.0 reports it.
    rest:    REST PowerState, 'on' or 'standby', or None when REST does not answer.
    answers: the art channel's reply to get_artmode, 'on' or 'off', or None for no reply."""

    def __init__(self, art_mode, answers='on', rest='on'):
        self.art_mode = art_mode
        self.answers = answers
        self.rest = rest
        self.queries = 0
        self.uploads = 0

    def _reply(self):
        self.queries += 1
        if self.answers is None:
            raise RuntimeError('TV did not answer the art request')
        self.art_mode = self.answers == 'on'   # the library updates art_mode from the reply
        return self.answers

    async def in_artmode(self):
        if self.rest == 'on':
            return self._reply() == 'on'
        self.art_mode = False
        return False

    async def get_artmode(self):
        return self._reply()

    async def get_power_state(self):
        if self.rest is None:
            return 'off'
        try:
            art = self._reply()
        except RuntimeError:
            art = None
        state = {'on': 'art', 'off': 'tv', None: 'on'}[art] if self.rest == 'on' else 'standby'
        if state != 'on':
            self.art_mode = state == 'art'
        return state

    async def upload(self, file_data, file_type='png', matte='none', portrait_matte='none'):
        self.uploads += 1
        return 'MY_F%04d' % self.uploads


class ArtModeTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        media = os.path.join(tmp.name, 'media')
        os.makedirs(media)
        for name in FILES:
            with open(os.path.join(media, name), 'wb') as f:
                f.write(PNG_1X1)

        env = mock.patch.dict(os.environ, {
            'SAMSUNG_TV_ART_CACHE_FILE': os.path.join(tmp.name, 'uploaded_files_cache.json'),
            'SAMSUNG_TV_ART_MEDIA_ROOT': media,
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ('SAMSUNG_TV_ART_MQTT_HOST', 'SAMSUNG_TV_ART_MQTT_DISCOVERY'):
            os.environ.pop(name, None)

        async def no_sleep(seconds, *args, **kwargs):
            return None
        sleep = mock.patch.object(uploader.asyncio, 'sleep', no_sleep)
        sleep.start()
        self.addCleanup(sleep.stop)

        self.mon = uploader.monitor_and_display('192.0.2.1', media)
        self.mon.program_data_path = os.path.join(tmp.name, 'uploaded_files.json')

    async def upload(self, tv):
        self.mon.tv = tv
        with self.assertLogs('Main', level='INFO') as logs:
            await self.mon.upload_files(list(FILES))
        return [r.getMessage() for r in logs.records if r.levelname == 'WARNING']

    async def test_unknown_art_mode_is_confirmed_with_the_tv_and_the_batch_uploads(self):
        tv = FakeTV(art_mode=None, answers='on')   # e.g. the library reconnected mid-batch

        warnings = await self.upload(tv)

        self.assertEqual(tv.uploads, 3)
        self.assertEqual(tv.queries, 1)   # asked once, then the library knows again
        self.assertEqual(warnings, [])

    async def test_batch_stops_with_one_warning_when_the_tv_cannot_confirm_art_mode(self):
        tv = FakeTV(art_mode=None, answers=None)

        warnings = await self.upload(tv)

        self.assertEqual(tv.uploads, 0)
        self.assertEqual(tv.queries, 3)   # one round of in_artmode + get_artmode x2, not one per file
        self.assertEqual(len(warnings), 1)
        self.assertIn('skipping the remaining 3 upload(s)', warnings[0])

    async def test_known_not_in_art_mode_skips_without_asking_and_says_so(self):
        tv = FakeTV(art_mode=False)

        warnings = await self.upload(tv)

        self.assertEqual(tv.uploads, 0)
        self.assertEqual(tv.queries, 0)
        self.assertEqual(len(warnings), 1)
        self.assertIn('TV is not in art mode', warnings[0])

    async def test_standby_is_not_art_mode_even_when_the_art_channel_says_on(self):
        self.mon.tv = tv = FakeTV(art_mode=True, answers='on', rest='standby')   # Art API 6.0, asleep

        self.assertFalse(await self.mon._query_artmode())
        self.assertIs(tv.art_mode, False)

    async def test_art_channel_is_still_asked_when_the_library_cannot_name_the_state(self):
        rest_silent = FakeTV(art_mode=None, answers='on', rest=None)
        old_library = FakeTV(art_mode=None, answers='on', rest='standby')
        old_library.get_power_state = None   # libraries before get_power_state()
        for label, tv in (('REST does not answer', rest_silent), ('no get_power_state', old_library)):
            with self.subTest(label):
                self.mon.tv = tv
                self.assertTrue(await self.mon._query_artmode())


if __name__ == '__main__':
    unittest.main()
