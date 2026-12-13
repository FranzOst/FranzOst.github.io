"""Exercise the external link checker without making network requests."""

import socket
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import check_site


class ExternalLinkTests(unittest.TestCase):
    url = "https://example.org/"

    @patch("urllib.request.urlopen")
    def test_unknown_host_is_broken(self, request):
        request.side_effect = URLError(socket.gaierror(socket.EAI_NONAME, "Unknown host"))
        self.assertEqual(check_site.fetch(self.url)[0], "broken")

    @patch("urllib.request.urlopen")
    def test_temporary_dns_failure_is_retried(self, request):
        response = MagicMock()
        response.__enter__.return_value.status = 200
        request.side_effect = [URLError(socket.gaierror(socket.EAI_AGAIN, "Try again")), response]
        self.assertEqual(check_site.fetch(self.url), ("ok", "200"))
        self.assertEqual([call.args[0].method for call in request.call_args_list], ["HEAD", "GET"])

    @patch("urllib.request.urlopen")
    def test_persistent_resolver_outage_is_unverified(self, request):
        request.side_effect = URLError(socket.gaierror(socket.EAI_AGAIN, "Try again"))
        self.assertEqual(check_site.fetch(self.url)[0], "unverified")
        self.assertEqual(request.call_count, 2)
