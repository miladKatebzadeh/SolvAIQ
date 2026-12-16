import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock, patch
import os

from .vector_http import VectorClient


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, OPSHUB_CHROMA_TLS='0', OPSHUB_CHROMA_TOKEN='',
                         OPSHUB_HARDENED_RUNTIME='0')
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        self.status = 200
        self.reply = {'id': 'aaaaaaaa-1111-2222-3333-444444444444'}
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                owner.calls.append((self.command, self.path, json.loads(body or b'null')))
                self.send_response(owner.status)
                self.end_headers()
                self.wfile.write(json.dumps(owner.reply).encode())

            do_GET = do_DELETE = do_POST

        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.client = VectorClient('127.0.0.1', server.server_port, 'default')
        self.client.prepare_embeddings = Mock(return_value=lambda texts: [[0.5, 0.1] for _ in texts])
        self.collection = self.client.get_or_create_collection('runbooks')
        self.root = '/api/v2/tenants/default_tenant/databases/default_database/collections'
        self.prefix = self.root + '/' + self.reply['id'] + '/'

    def test_round_trip_contract(self):
        self.assertEqual(self.calls[0], ('POST', self.root, {'name': 'runbooks', 'get_or_create': True}))
        self.reply = {}
        self.collection.upsert(ids=['1'], documents=['سلام'], metadatas=[{'document_id': '1'}])
        self.assertEqual(self.calls[-1][1], self.prefix + 'upsert')
        self.assertEqual(self.calls[-1][2]['embeddings'], [[0.5, 0.1]])
        self.assertEqual(self.calls[-1][2]['documents'], ['سلام'])
        self.reply = 1
        self.assertEqual(self.collection.count(), 1)
        self.assertEqual(self.calls[-1], ('GET', self.prefix + 'count', None))
        self.reply = {'ids': [['1']], 'documents': [['سلام']], 'distances': [[0.0]]}
        result = self.collection.query(query_texts=['سلام'], n_results=1, where={'section': 'ops'})
        self.assertEqual(result, self.reply)
        self.assertEqual(self.calls[-1][2]['query_embeddings'], [[0.5, 0.1]])
        self.assertEqual(self.calls[-1][2]['where'], {'section': 'ops'})
        self.collection.query(query_texts=['test'], n_results=1)
        self.assertNotIn('where', self.calls[-1][2])

    def test_no_cleartext_token_or_hardened_downgrade(self):
        for env in ({'OPSHUB_HARDENED_RUNTIME': '1'}, {'OPSHUB_CHROMA_TOKEN': 'fake'},
                    {'OPSHUB_CHROMA_TLS': '1', 'OPSHUB_CHROMA_TOKEN': 'fake',
                     'OPSHUB_CHROMA_AUTHORITY': 'different.test:443'}):
            with patch.dict(os.environ, env), self.assertRaises(ValueError):
                self.client.heartbeat()
        self.assertEqual(len(self.calls), 1)

    def test_maintenance(self):
        self.reply = {'ids': ['1']}
        self.collection.get(limit=10, offset=20, include=['metadatas'])
        self.assertEqual(self.calls[-1][2]['offset'], 20)
        self.collection.delete(ids=['1'])
        self.assertEqual(self.calls[-1][2], {'ids': ['1']})
        self.collection.delete(where={'document_id': '1'})
        self.assertEqual(self.calls[-1][2], {'where': {'document_id': '1'}})
        with self.assertRaises(ValueError):
            self.collection.delete(ids=[])
        self.status = 404
        self.client.delete_collection('runbooks')
        self.assertEqual(self.calls[-1], ('DELETE', self.root + '/runbooks', None))

    def test_reject_bad_responses_and_redirects(self):
        self.reply = {'id': '../other'}
        with self.assertRaises(ValueError):
            self.client.get_or_create_collection('runbooks')
        with self.assertRaises(ValueError):
            self.collection.count()
        for self.status in [302, 401, 503]:
            with self.assertRaises(RuntimeError):
                self.collection.count()
        with self.assertRaises(ValueError):
            VectorClient('example.org/path', 80, 'default')
