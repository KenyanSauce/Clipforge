"""The YouTube uploader must read the resumable response, not the chunk tuple.

When this parser was wrong every attempt raised after the upload had already
succeeded, so the clip stayed queued and was re-uploaded on the next tick — ten
public duplicates in nine minutes, and the channel's daily upload limit gone.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipforge.posters import youtube


class _FakeRequest:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def next_chunk(self):
        return self.chunks.pop(0)


class YoutubeUploadTests(unittest.TestCase):
    def _post(self, chunks, opts=None):
        tmp = Path(tempfile.mkdtemp())
        secrets = tmp / "client_secret.json"
        secrets.write_text("{}")
        video = tmp / "clip.mp4"
        video.write_bytes(b"\x00" * 16)
        insert = mock.MagicMock(return_value=_FakeRequest(chunks))
        service = mock.MagicMock()
        service.videos.return_value.insert = insert
        with mock.patch.object(youtube, "_client_secrets_path", return_value=secrets), \
                mock.patch.object(youtube, "_service", return_value=service), \
                mock.patch.dict("sys.modules", {"googleapiclient.http": mock.MagicMock()}):
            return youtube.post(str(video), "a clip", opts=opts)

    def test_a_finished_upload_is_reported_as_posted(self):
        self.assertEqual(self._post([(None, {"id": "abc123"})]),
                         "ok(https://youtu.be/abc123)")

    def test_a_private_upload_keeps_its_draft_marker(self):
        self.assertEqual(self._post([(None, {"id": "abc123"})], {"privacy": "private"}),
                         "ok(https://youtu.be/abc123 private)")

    def test_a_response_without_an_id_is_reported_as_a_failure(self):
        self.assertIn("no video id", self._post([(None, {})]))

    def test_a_transport_error_is_reported_as_a_failure(self):
        class Boom:
            def next_chunk(self):
                raise OSError("connection reset")

        tmp = Path(tempfile.mkdtemp())
        (tmp / "client_secret.json").write_text("{}")
        video = tmp / "clip.mp4"
        video.write_bytes(b"\x00")
        service = mock.MagicMock()
        service.videos.return_value.insert.return_value = Boom()
        with mock.patch.object(youtube, "_client_secrets_path", return_value=tmp / "client_secret.json"), \
                mock.patch.object(youtube, "_service", return_value=service), \
                mock.patch.dict("sys.modules", {"googleapiclient.http": mock.MagicMock()}):
            res = youtube.post(str(video), "a clip")
        self.assertTrue(res.startswith("fail(upload:"))


if __name__ == "__main__":
    unittest.main()
