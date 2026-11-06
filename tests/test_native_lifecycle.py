"""Six adapter lifecycle implementations, with native calls replaced by mocks."""
import importlib
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

ADAPTERS = [("ctp.md_api", "BeeMdApi"), ("ctp.td_api", "BeeTdApi"),
            ("ctp_mini.md_api", "MMdApi"), ("ctp_mini.td_api", "MTdApi"),
            ("ctp_rohon.md_api", "RHMdApi"), ("ctp_rohon.td_api", "RHTdApi")]


class NativeLifecycleTests(unittest.TestCase):
    def adapters(self):
        for name, cls in ADAPTERS:
            module = importlib.import_module("ctpbee.interface." + name)
            yield module, getattr(module, cls)

    def fake(self, created):
        return SimpleNamespace(_api_created=created, connect_status=False, login_status=False,
                               connect_required=False, login_required=False, gateway_name="test",
                               exit=Mock(), createFtdcMdApi=Mock(), createFtdcTraderApi=Mock(),
                               registerFront=Mock(), subscribePrivateTopic=Mock(),
                               subscribePublicTopic=Mock(), init=Mock())

    def test_disconnected_api_is_released_once(self):
        for module, cls in self.adapters():
            with self.subTest(adapter=cls.__name__):
                api = self.fake(True)
                cls.close(api)
                cls.close(api)
                api.exit.assert_called_once()
                self.assertFalse(api._api_created)

    def test_never_created_api_is_not_released(self):
        for module, cls in self.adapters():
            with self.subTest(adapter=cls.__name__):
                api = self.fake(False)
                api.connect_status = api.connect_required = True
                cls.close(api)
                api.exit.assert_not_called()

    def test_failed_connection_still_owns_and_releases_created_api(self):
        info = dict(userid="test", password="", brokerid="test", md_address="", td_address="")
        for module, cls in self.adapters():
            with self.subTest(adapter=cls.__name__):
                api = self.fake(False)
                api.registerFront.side_effect = ValueError("front registration failed")
                with patch.object(module, "get_folder_path", return_value=pathlib.Path("E:/AI")):
                    with self.assertRaisesRegex(ValueError, "front registration failed"):
                        cls.connect(api, info)
                self.assertTrue(api._api_created)
                cls.close(api)
                api.exit.assert_called_once()

    def test_release_failure_can_be_retried(self):
        for module, cls in self.adapters():
            with self.subTest(adapter=cls.__name__):
                api = self.fake(True)
                api.exit.side_effect = [RuntimeError("release failed"), None]
                with self.assertRaises(RuntimeError):
                    cls.close(api)
                self.assertTrue(api._api_created)
                cls.close(api)
                self.assertFalse(api._api_created)
                self.assertEqual(api.exit.call_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
