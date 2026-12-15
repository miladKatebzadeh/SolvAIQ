import json
import unittest
import uuid
from unittest.mock import Mock, patch

from .stop_client import StopClient


class StopClientTests(unittest.TestCase):
    def setUp(self):
        self.epoch = str(uuid.uuid4())
        self.client = StopClient('https://control.example.test', 'r'*48)
        self.conn = Mock()
        self.resp = self.conn.getresponse.return_value
        self.resp.status = 200
        self.headers = {'Cache-Control': 'no-store, private'}
        self.resp.getheader.side_effect = lambda key, default=None: self.headers.get(key, default)
        self.resp.read.return_value = json.dumps({'epoch': self.epoch}).encode()
        self.factory = patch('remediation_executor.stop_client.http.client.HTTPSConnection', return_value=self.conn)
        self.make = self.factory.start()
        self.addCleanup(self.factory.stop)

    def test_valid_response_and_fixed_path(self):
        self.assertEqual(self.client(), self.epoch)
        self.conn.request.assert_called_once_with('GET', '/api/remediation/stop-state/', headers={
            'Authorization': 'Bearer ' + 'r'*48, 'Accept-Encoding': 'identity',
            'Cache-Control': 'no-cache', 'Connection': 'close'})
        self.resp.read.assert_called_once_with(513)
        self.conn.close.assert_called_once()

    def test_status_and_cache_fail_closed(self):
        for status in (301, 403, 503):
            self.resp.status = status
            self.assertIsNone(self.client())
        self.resp.status = 200
        for headers in ({}, {'Cache-Control': 'private'}, {'Cache-Control': 'no-store', 'Age': '1'},
                        {'Cache-Control': 'no-store', 'Content-Encoding': 'gzip'}):
            self.headers = headers
            self.assertIsNone(self.client())

    def test_malformed_and_oversize_response(self):
        for raw in (b'{}', b'{"epoch":null}', b'{"epoch":"bad"}', b'{"epoch":1,"epoch":2}',
                    b'x'*513, json.dumps({'epoch': self.epoch, 'extra': True}).encode()):
            self.resp.read.return_value = raw
            self.assertIsNone(self.client())

    def test_network_failure_and_elapsed_bound(self):
        self.make.side_effect = OSError('partition')
        self.assertIsNone(self.client())
        self.make.side_effect = None
        with patch('remediation_executor.stop_client.time.monotonic', side_effect=[0, 5]):
            self.assertIsNone(self.client())
