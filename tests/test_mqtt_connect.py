"""MQTT connection handling in uploader.py when the broker is not there at startup.

Uses a stand-in for the paho client, so it needs neither a broker nor paho. Run from
the repo root:

    python -m unittest discover -s tests -v
"""
import json
import logging
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uploader  # noqa: E402

SELECTION_TOPIC = 'frame_tv/selected_collections/state'


class FakeInfo:
    rc = 0
    mid = 1

    def wait_for_publish(self, timeout=None):
        pass


class FakeClient:
    """The parts of paho's Client the uploader touches. connect() fails the way an
    unreachable broker does; connect_async() + loop_start() only record the call."""

    def __init__(self, **kwargs):
        self.calls = []
        self.subscribed = []
        self.published = []

    def username_pw_set(self, username, password=None):
        pass

    def enable_logger(self):
        pass

    def reconnect_delay_set(self, min_delay=1, max_delay=120):
        pass

    def connect(self, host, port=1883, keepalive=60):
        raise OSError(113, 'No route to host')

    def connect_async(self, host, port=1883, keepalive=60):
        self.calls.append('connect_async')

    def loop_start(self):
        self.calls.append('loop_start')

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)
        return (0, 1)

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload))
        return FakeInfo()

    def last(self, topic):
        return [p for t, p in self.published if t == topic][-1]

    def topics(self):
        return [t for t, _ in self.published]


class MqttLateConnectTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        media = os.path.join(tmp.name, 'media')
        os.makedirs(os.path.join(media, 'Monet'))
        with open(os.path.join(media, 'Monet', 'Water_Lilies.jpg'), 'wb') as f:
            f.write(b'\xff\xd8\xff' + b'0' * 64)

        env = mock.patch.dict(os.environ, {
            'SAMSUNG_TV_ART_CACHE_FILE': os.path.join(tmp.name, 'uploaded_files_cache.json'),
            'SAMSUNG_TV_ART_MEDIA_ROOT': media,
            'SAMSUNG_TV_ART_CSV_PATH': os.path.join(tmp.name, 'missing.csv'),
            'SAMSUNG_TV_ART_MQTT_HOST': 'mosquitto',
            'SAMSUNG_TV_ART_MQTT_DISCOVERY': 'true',
            'SAMSUNG_TV_ART_MQTT_CLIENT_ID': 'test-uploader',
        })
        env.start()
        self.addCleanup(env.stop)

        self.client = None

        def make_client(**kwargs):
            self.client = FakeClient(**kwargs)
            return self.client
        for target, name, new in (
            (uploader, 'mqtt', types.SimpleNamespace(Client=make_client, MQTTv311=4)),
            (uploader.time, 'sleep', lambda seconds: None),   # the CONNACK wait in _init_mqtt
            (uploader.threading, 'Timer', mock.MagicMock()),  # the bootstrap timers
        ):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)

        self.mon = uploader.monitor_and_display('192.0.2.1', media, sync=False)
        self.addCleanup(lambda: logging.getLogger().removeHandler(getattr(self.mon, '_mqtt_log_handler', None)))

    def start_without_broker(self):
        """Startup as the container sees it when the broker is unreachable, followed by
        the fallback selection and the end of initialize()."""
        self.mon._init_mqtt()
        self.mon._startup_in_progress = True
        self.mon._publish_mqtt_discovery()
        self.mon._publish_slideshow_state()
        self.mon.selected_collections = ['Monet']
        self.mon._publish_selected_collections_state()
        self.mon._startup_in_progress = False
        self.mon._in_art_mode = True
        self.mon._publish_slideshow_state()

    def connack(self):
        self.mon._on_mqtt_connect(self.client, None, {}, 0)

    def test_unreachable_broker_leaves_the_client_retrying_and_queues_nothing(self):
        with self.assertLogs('Main', level='WARNING') as logs:
            self.start_without_broker()

        self.assertEqual(self.client.calls, ['connect_async', 'loop_start'])
        self.assertTrue(any('retrying in the background' in r.getMessage() for r in logs.records))
        self.assertIsNone(self.mon._mqtt)
        # Only the QoS 0 heartbeat _init_mqtt sends itself; no state reached the client,
        # so nothing stale is waiting to be flushed when the broker appears.
        self.assertEqual(self.client.topics(), ['frame_tv/diag/online'])

    def test_late_connack_subscribes_and_publishes_what_a_startup_connect_does(self):
        self.start_without_broker()
        self.client.published.clear()

        self.connack()

        self.assertIs(self.mon._mqtt, self.client)
        self.assertEqual(self.client.subscribed[-3:],
                         [SELECTION_TOPIC, 'frame_tv/cmd/#', 'frame_tv/slideshow/presets'])
        for topic in (
            'homeassistant/sensor/frame_tv_art_selected_artwork/config',
            'homeassistant/sensor/frame_tv_art_selected_collections/config',
            'homeassistant/sensor/frame_tv_art_collections/config',
            'homeassistant/sensor/frame_tv_art_settings/config',
            'frame_tv/selected_artwork/state/availability',
            'frame_tv/collections/attributes',
            'frame_tv/settings/attributes',
            'frame_tv/slideshow/state',
            'frame_tv/slideshow/available',
        ):
            self.assertIn(topic, self.client.topics())
        self.assertIs(json.loads(self.client.last('frame_tv/slideshow/attributes'))['uploading'], False)
        # In art mode the artwork comes from the main loop, not from a made-up value here.
        self.assertNotIn('frame_tv/selected_artwork/state', self.client.topics())
        # A retained selection may still be on its way; ours must not race it.
        self.assertNotIn(SELECTION_TOPIC, self.client.topics())

    def test_late_connack_outside_art_mode_republishes_the_unavailable_sentinel(self):
        self.start_without_broker()
        self.mon._in_art_mode = False

        self.connack()

        self.assertEqual(self.client.last('frame_tv/selected_artwork/state'), 'Unavailable')
        self.assertIs(json.loads(self.client.last('frame_tv/selected_artwork/attributes'))['in_art_mode'], False)

    def test_selection_is_published_only_if_the_broker_sent_none(self):
        self.start_without_broker()
        self.connack()
        self.client.published.clear()

        retained = types.SimpleNamespace(topic=SELECTION_TOPIC, payload=b'Monet')
        self.mon._on_mqtt_message(self.client, None, retained)
        self.mon._bootstrap_selection_state()
        self.assertNotIn(SELECTION_TOPIC, self.client.topics())
        self.assertFalse(self.mon._pending_selection_change)  # same selection: no reseed

        self.connack()  # reconnect to a broker that lost its retained messages
        self.client.published.clear()
        self.mon._bootstrap_selection_state()
        self.assertEqual(self.client.last(SELECTION_TOPIC), 'Monet')

    async def test_fallback_selection_is_not_published_into_a_fresh_connection(self):
        """The broker appears just before initialize() picks its fallback: a retained
        selection may still be in transit, so the fallback must wait for the bootstrap."""
        async def nothing(*args, **kwargs):
            return None
        self.mon.get_api_version = nothing
        self.mon.get_current_artwork = nothing
        self.mon._init_mqtt()
        self.connack()
        self.client.published.clear()

        await self.mon.initialize()

        self.assertEqual(self.mon.selected_collections, ['Monet'])
        self.assertNotIn(SELECTION_TOPIC, self.client.topics())

        self.mon._bootstrap_selection_state()  # grace period over, nothing retained arrived
        self.assertEqual(self.client.last(SELECTION_TOPIC), 'Monet')


if __name__ == '__main__':
    unittest.main()
