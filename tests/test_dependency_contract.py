"""Optional smoke check against the actual pinned package; never signs in."""

import importlib.metadata
import importlib.util
import inspect
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec('pyicloud'), 'optional Apple dependency is not installed')
class RealDependencyContract(unittest.TestCase):
    def test_small_segment_transport_is_session_local_with_no_retries(self):
        import requests
        from urllib3.connection import HTTPSConnection
        from icloud_immich.apple import _install_apple_transport

        original_options = list(HTTPSConnection.default_socket_options)
        one, other = requests.Session(), requests.Session()
        try:
            _install_apple_transport(one, 1200)
            adapter = one.get_adapter('https://setup.icloud.com/')
            self.assertIn((socket.IPPROTO_TCP, socket.TCP_MAXSEG, 1200),
                          adapter.poolmanager.connection_pool_kw['socket_options'])
            self.assertEqual(adapter.max_retries.total, 0)
            self.assertTrue(one.verify)
            self.assertEqual(HTTPSConnection.default_socket_options, original_options)
            _install_apple_transport(other)
            self.assertNotIn('socket_options',
                other.get_adapter('https://setup.icloud.com/').poolmanager.connection_pool_kw)
        finally:
            one.close()
            other.close()

    def test_actual_dependency_wraps_service_outage_as_failed_login(self):
        from pyicloud import PyiCloudService
        from pyicloud.exceptions import PyiCloudAPIResponseException, PyiCloudFailedLoginException
        from icloud_immich.apple import _cached_auth_failure

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(socket.socket, 'connect', side_effect=AssertionError('no external connection')), \
             patch.object(socket, 'getaddrinfo', side_effect=AssertionError('no DNS')):
            service = PyiCloudService('synthetic@example.invalid', None,
                cookie_directory=temp, authenticate=False, refresh_interval=None)
            service.session.data['session_token'] = 'synthetic-token'
            try:
                for status in (401, 403, 429, 500, 503):
                    with patch.object(service.session, 'post', side_effect=
                                      PyiCloudAPIResponseException('secret-response-body', status)):
                        with self.assertRaises(PyiCloudFailedLoginException) as caught:
                            service._authenticate_with_token()
                    category = _cached_auth_failure(caught.exception, [])
                    self.assertEqual(category, f'apple_cached_auth_http_{status}')
                    self.assertNotIn('secret', category)
            finally:
                service.session.close()

    def test_pinned_service_offline_constructor_contract(self):
        self.assertEqual(importlib.metadata.version('pyicloud'), '2026.11.2')
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('no external connection')), \
             patch.object(socket, 'create_connection', side_effect=AssertionError('no external connection')), \
             patch.object(socket, 'getaddrinfo', side_effect=AssertionError('no DNS')):
            from pyicloud import PyiCloudService
            signature = inspect.signature(PyiCloudService)
            for name in ('authenticate', 'accept_terms', 'with_family', 'locate', 'refresh_interval'):
                self.assertIn(name, signature.parameters)
            with tempfile.TemporaryDirectory() as temp:
                service = PyiCloudService('synthetic@example.invalid', 'synthetic-not-a-credential',
                    cookie_directory=temp, authenticate=False, accept_terms=False,
                    refresh_interval=None, with_family=False, locate=False, verify=True)
                try:
                    self.assertTrue(service.session.verify)
                    self.assertIn('pause_2fa', inspect.signature(service.authenticate).parameters)
                    self.assertTrue(callable(service._supports_trusted_device_bridge))
                    self.assertTrue(callable(service.get_webservice_url))
                    self.assertTrue(callable(service.request_2fa_code))
                finally:
                    service._password_raw = None
                    service.session.close()

    def test_pinned_service_resumes_only_trusted_cache_in_regular_mode(self):
        from pyicloud import PyiCloudService

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(socket.socket, 'connect', side_effect=AssertionError('no external connection')), \
             patch.object(socket, 'getaddrinfo', side_effect=AssertionError('no DNS')):
            service = PyiCloudService('synthetic@example.invalid', 'synthetic-not-a-credential',
                cookie_directory=temp, authenticate=False, refresh_interval=None)
            try:
                service.session.data['session_token'] = 'synthetic-untrusted-token'
                with patch.object(service, '_validate_token', return_value={
                    'hsaTrustedBrowser': False,
                    'dsInfo': {'hsaVersion': 2},
                }):
                    self.assertTrue(service._try_reuse_cached_session(False, pause_2fa=True))
                    self.assertTrue(service.requires_2fa)
                    self.assertFalse(service.request_2fa_code())
                    self.assertFalse(service._try_reuse_cached_session(False, pause_2fa=False))
            finally:
                service._password_raw = None
                service.session.close()


if __name__ == '__main__':
    unittest.main()
