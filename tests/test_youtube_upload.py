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

    def test_title_description_and_tags_are_sent_as_separate_fields(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "client_secret.json").write_text("{}")
        video = tmp / "clip.mp4"
        video.write_bytes(b"\x00")
        insert = mock.MagicMock(return_value=_FakeRequest([(None, {"id": "abc"})]))
        service = mock.MagicMock()
        service.videos.return_value.insert = insert
        caption = "Dog steals the cake\n\nvia Streamex\n#Shorts #dog #funny"
        with mock.patch.object(youtube, "_client_secrets_path",
                               return_value=tmp / "client_secret.json"), \
                mock.patch.object(youtube, "_service", return_value=service), \
                mock.patch.dict("sys.modules", {"googleapiclient.http": mock.MagicMock()}):
            res = youtube.post(str(video), caption,
                               opts={"description": "He carried it to the sofa."})
        self.assertTrue(res.startswith("ok("))
        body = insert.call_args.kwargs["body"]
        self.assertEqual(body["snippet"]["title"], "Dog steals the cake")
        self.assertEqual(body["snippet"]["tags"], ["shorts", "dog", "funny"])
        self.assertIn("He carried it to the sofa.", body["snippet"]["description"])
        self.assertIn("via Streamex", body["snippet"]["description"])
        self.assertIn("#dog", body["snippet"]["description"])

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


class TokenScopeTests(unittest.TestCase):
    """A saved token refreshes with the scopes it was granted, not today's list.

    Widening SCOPES for a re-auth must not turn every working token into
    invalid_scope and stop uploads.
    """

    def _load(self, token: dict):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "token.json"
        path.write_text(__import__("json").dumps(token))
        with mock.patch.object(youtube, "_token_path", return_value=path), \
                mock.patch("google.oauth2.credentials.Credentials.from_authorized_user_file") as load:
            youtube._creds()
        return load.call_args[0][1]

    def test_the_granted_scopes_are_used(self):
        granted = ["https://www.googleapis.com/auth/youtube.upload"]
        self.assertEqual(self._load({"scopes": granted, "refresh_token": "r"}), granted)

    def test_a_token_without_recorded_scopes_falls_back_to_the_current_list(self):
        self.assertEqual(self._load({"refresh_token": "r"}), youtube.SCOPES)


if __name__ == "__main__":
    unittest.main()
