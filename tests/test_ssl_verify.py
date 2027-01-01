import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import certifi
import requests


class TestSslVerifyBundle(unittest.TestCase):
    def test_ca_bundle_includes_certifi_roots_and_legacy_globalsign_certs(self):
        from pancli.utils import api

        verify_path = api.get_ssl_verify()
        self.assertIsInstance(verify_path, str)
        self.assertTrue(os.path.isfile(verify_path))

        with open(verify_path, "r", encoding="utf-8") as f:
            bundle_text = f.read()
        with open(certifi.where(), "r", encoding="utf-8") as f:
            certifi_text = f.read()

        # Must contain standard certifi roots (so new CAs verify) AND legacy GlobalSign R3 certs
        self.assertIn(certifi_text.strip()[:200], bundle_text)
        self.assertIn("MIIDXzCCAkegAwIBAgILBAAAAAABIVhTCKIwDQYJKoZIhvcNAQELBQAwTDEgMB4G", bundle_text)

    def test_env_overrides_ssl_verify(self):
        from pancli.utils import api

        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as tf:
            tf.write("dummy-ca")
            custom_ca = tf.name
        try:
            with patch.dict(os.environ, {"BHPAN_CA_BUNDLE": custom_ca}, clear=False):
                self.assertEqual(api.get_ssl_verify(), custom_ca)
            with patch.dict(os.environ, {"BHPAN_SSL_VERIFY": "false"}, clear=False):
                self.assertIs(api.get_ssl_verify(), False)
        finally:
            os.unlink(custom_ca)

    def test_post_json_does_not_swallow_ssl_error_as_unbound_local(self):
        from pancli.utils import api

        with patch("pancli.utils.api.requests.post", side_effect=requests.exceptions.SSLError("cert failed")):
            with self.assertRaises(requests.exceptions.SSLError):
                api.post_json("https://bhpan.buaa.edu.cn/test", {"a": 1})

    def test_auth_session_passes_verify_to_redirect_and_token_calls(self):
        from pancli.utils import api, auth_session

        fake_session = MagicMock()
        auth_resp = MagicMock()
        auth_resp.text = '"challenge":"ch1","csrftoken":"cs1"'
        fake_session.get.return_value = auth_resp

        token_resp = MagicMock()
        token_resp.json.return_value = {"access_token": "tok123"}
        fake_session.post.return_value = token_resp

        redir_resp = MagicMock()
        redir_resp.headers = {"Location": "anyshare://oauth2/login/callback?code=abc"}

        with patch("pancli.utils.auth_session.requests.Session", return_value=fake_session), \
             patch("pancli.utils.auth_session.post_json", return_value={"redirect": "https://bhpan.buaa.edu.cn/redir"}), \
             patch("pancli.utils.auth_session.follow_redir_until_anyshare", return_value=redir_resp) as mock_redir, \
             patch.object(api, "get_ssl_verify", return_value="/tmp/custom-ca.pem"):
            tok = auth_session.get_access_token("https://bhpan.buaa.edu.cn", "u", "p")

        self.assertEqual(tok, "tok123")
        self.assertEqual(fake_session.get.call_args.kwargs.get("verify"), "/tmp/custom-ca.pem")
        self.assertEqual(mock_redir.call_args.kwargs.get("verify"), "/tmp/custom-ca.pem")
        self.assertEqual(fake_session.post.call_args.kwargs.get("verify"), "/tmp/custom-ca.pem")


if __name__ == "__main__":
    unittest.main()
