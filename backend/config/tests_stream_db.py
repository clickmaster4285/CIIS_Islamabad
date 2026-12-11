"""Streaming responses give their DB connection back before the first chunk."""

from unittest import mock

from django.test import SimpleTestCase

from config.stream_db import DbReleasingStream, release_db_connections


class _Conn:
    def __init__(self, alias="default", atomic=False):
        self.alias = alias
        self.in_atomic_block = atomic
        self.closed = False

    def close(self):
        self.closed = True


class _Source:
    def __init__(self, chunks, events):
        self.chunks = chunks
        self.events = events
        self.closed = False

    def __iter__(self):
        for c in self.chunks:
            self.events.append(("chunk", c))
            yield c

    def close(self):
        self.closed = True


class StreamDbTests(SimpleTestCase):
    def test_release_skips_connections_inside_a_transaction(self):
        free, atomic = _Conn(), _Conn("other", atomic=True)
        with mock.patch("django.db.connections.all", return_value=[free, atomic]):
            release_db_connections()
        self.assertTrue(free.closed)
        self.assertFalse(atomic.closed)

    def test_connection_released_once_before_first_chunk_and_close_forwarded(self):
        events = []
        conn = _Conn()

        def fake_release():
            events.append(("release", conn.closed))
            conn.close()

        src = _Source([b"a", b"b"], events)
        with mock.patch("config.stream_db.release_db_connections", side_effect=fake_release):
            stream = DbReleasingStream(src)
            self.assertEqual(list(stream), [b"a", b"b"])
        self.assertEqual(events[0], ("release", False))  # before any chunk
        self.assertEqual([e for e in events if e[0] == "release"], [("release", False)])  # only once
        stream.close()
        self.assertTrue(src.closed)

    def test_live_stream_wrapper_releases_db_and_slot(self):
        from ops_central import stream_limits

        user = mock.Mock(pk=7)
        with mock.patch.object(stream_limits, "release") as release_slot, mock.patch(
            "config.stream_db.release_db_connections"
        ) as release_db:
            response = stream_limits.limited_streaming_response(iter([b"x", b"y"]), user)
            self.assertEqual(b"".join(response.streaming_content), b"xy")
            self.assertEqual(release_db.call_count, 1)
            response.close()
            release_slot.assert_called_once_with(user)
