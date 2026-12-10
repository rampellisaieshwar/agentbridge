"""Credential Manager and platform-specific data directory tests."""
import ctypes
import os
import sys
import tempfile
import unittest
from unittest import mock

from agentbridge import config, wincred


class WinCredTests(unittest.TestCase):
    def test_windows_paths(self):
        with mock.patch.object(config.sys, 'platform', 'win32'), mock.patch.dict(os.environ, {'LOCALAPPDATA': '/local'}):
            self.assertEqual(config._default_home(), os.path.join('/local', 'agentbridge'))
        with mock.patch.object(config.sys, 'platform', 'win32'), mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(os.path, 'expanduser', return_value='/home/AppData/Local'):
            self.assertEqual(config._default_home(), os.path.join('/home/AppData/Local', 'agentbridge'))

    def test_config_selects_credential_manager(self):
        with mock.patch.object(config.sys, 'platform', 'win32'), mock.patch.object(wincred, 'write', return_value=True) as write, mock.patch.object(wincred, 'read', return_value='token'), mock.patch.object(config, 'write_config') as save:
            self.assertEqual(config.set_token('token'), 'keychain')
            write.assert_called_once_with('token', config.KEYCHAIN_SERVICE)
            save.assert_called_once_with({'TELEGRAM_BOT_TOKEN': None})
            self.assertEqual(config.token_location(), 'Windows Credential Manager')

    def test_failed_windows_store_does_not_save_plaintext(self):
        with mock.patch.object(config.sys, 'platform', 'win32'), mock.patch.object(wincred, 'write', return_value=False), mock.patch.object(config, 'write_config') as save:
            with self.assertRaises(RuntimeError):
                config.set_token('token')
            save.assert_not_called()

    def test_write_and_delete(self):
        api = mock.Mock()
        api.CredWriteW.return_value = True
        api.CredDeleteW.return_value = True
        with mock.patch.object(wincred, '_api', return_value=api):
            self.assertTrue(wincred.write('token', 'test-target'))
            self.assertTrue(wincred.delete('test-target'))
        api.CredWriteW.assert_called_once()
        api.CredDeleteW.assert_called_once_with('test-target', 1, 0)

    def test_read_frees_buffer(self):
        raw = 'test'.encode('utf-16-le')
        blob = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        cred = wincred.CREDENTIAL(CredentialBlobSize=len(raw), CredentialBlob=blob)
        api = mock.Mock()
        def read(target, kind, flags, result):
            ctypes.cast(result, ctypes.POINTER(ctypes.POINTER(wincred.CREDENTIAL)))[0] = ctypes.pointer(cred)
            return True
        api.CredReadW.side_effect = read
        with mock.patch.object(wincred, '_api', return_value=api):
            self.assertEqual(wincred.read('test-target'), 'test')
        api.CredFree.assert_called_once()

    @unittest.skipUnless(sys.platform == 'win32', 'Windows Credential Manager integration')
    def test_real_round_trip(self):
        import uuid
        target = 'agentbridge-test-' + uuid.uuid4().hex
        try:
            self.assertTrue(wincred.write('throwaway-token', target))
            self.assertEqual(wincred.read(target), 'throwaway-token')
            self.assertTrue(wincred.delete(target))
            self.assertEqual(wincred.read(target), '')
        finally:
            wincred.delete(target)


if __name__ == '__main__':
    unittest.main()
