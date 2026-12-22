"""Property login selection uses editor values for validation and frozen files for work."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from line_check_assistant.test_item_config_store import TelnetSettings, TestItemConfigStore
from src.models.property_consistency import (FILE_NAME, defaults, property_login_summary,
                                             require_property_login, validate)
from src.services.project_store import ProjectStore
from src.services.property_consistency_config import load_property_login, load_property_settings


class PropertyLoginConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'test_project_config.ini'
        self.settings = dict(defaults(), enabled=True, login_method='telnet')
        self.settings['items'][0]['enabled'] = True
        self.telnet = TelnetSettings(user='fixture-operator', password='fixture-private%value',
                                     port=2323, timeout=12, login_success_flag='>')

    def test_older_projects_use_ubus_and_ignore_telnet_until_switched(self):
        original = dict(self.settings)
        del original['login_method']
        original['ubus_credentials'] = dict(username='fixture-web', password='fixture-web-secret')
        settings = validate(original, require_credentials=True)
        self.assertEqual(settings['login_method'], 'ubus')
        self.assertNotIn('login_method', original)
        self.assertEqual(property_login_summary(settings), '属性一致性检测 · UBUS 只读查询')
        self.assertIsNone(load_property_login(self.root, settings))
        settings['login_method'] = 'telnet'
        with self.assertRaisesRegex(ValueError, 'Telnet'):
            validate(settings, require_credentials=True)
        saved = validate(settings, require_credentials=True, telnet=asdict(self.telnet))
        self.assertEqual(saved['ubus_credentials'], original['ubus_credentials'])
        self.assertNotIn(self.telnet.password, json.dumps(saved))
        with self.assertRaisesRegex(ValueError, '登录方式'):
            validate(dict(settings, login_method='unknown'))
        disabled = dict(settings, enabled=False)
        self.assertIsNone(load_property_login(self.root, disabled))
        self.assertEqual(property_login_summary(disabled), '')

    def test_telnet_mode_does_not_import_legacy_web_credentials(self):
        del self.settings['ubus_credentials']
        (self.root / FILE_NAME).write_text(json.dumps(self.settings), encoding='utf-8')
        with patch('line_check_assistant.sample_upgrade_settings_store.SampleUpgradeSettingsStore.load') as old:
            saved = load_property_settings(self.root, migrate_legacy=True)
        old.assert_not_called()
        self.assertEqual(saved['ubus_credentials'], defaults()['ubus_credentials'])
        self.assertEqual(validate(saved, telnet=self.telnet, require_credentials=True), saved)

    def test_draft_rejects_invalid_login_before_network_access(self):
        for key, value in (('user', ''), ('password', ''), ('user', 'a\rb'), ('password', 'a\nb'),
                           ('input_user_flag', ''), ('input_password_flag', ' '), ('login_success_flag', ''),
                           ('login_success_flag', '>\x00'), ('port', 0), ('port', 65536), ('timeout', 0),
                           ('timeout', 601), ('telnet_no_user_password_flag', 2)):
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, 'Telnet'):
                validate(self.settings, telnet=replace(self.telnet, **{key: value}), require_credentials=True)

    def test_cms_command_allowlist_and_receipt_do_not_echo_secrets(self):
        for command, label in (('sh', '发送 sh'), ('', '仅回车')):
            telnet = replace(self.telnet, login_after_input_str=command)
            require_property_login(self.settings, telnet)
            summary = property_login_summary(self.settings, asdict(telnet))
            self.assertIn('Telnet', summary)
            self.assertIn(label, summary)
            self.assertNotIn(telnet.user, summary)
            self.assertNotIn(telnet.password, summary)
        for command in ('other-private-command', 'sh\n', 'sh\rx', 'sh ; echo x'):
            telnet = replace(self.telnet, login_after_input_str=command)
            with self.assertRaisesRegex(ValueError, '登录后命令') as error:
                require_property_login(self.settings, telnet)
            self.assertNotIn(command, str(error.exception))
            with self.assertRaisesRegex(ValueError, '登录后命令'):
                property_login_summary(self.settings, telnet)
            plain = replace(telnet, login_success_flag='#')
            require_property_login(self.settings, plain)
            self.assertNotIn('登录后', property_login_summary(self.settings, plain))

    def test_only_saved_login_is_read_from_the_supplied_snapshot(self):
        store = TestItemConfigStore(self.path)
        config = replace(store.load(), telnet=self.telnet)
        store.save(config)
        snapshot = self.root / 'snapshot'
        ProjectStore._copy_config(self.root, snapshot)
        store.save(replace(config, telnet=replace(self.telnet, password='other-secret', port=2324)))
        self.assertEqual(load_property_login(snapshot, self.settings), self.telnet)
        self.assertEqual(load_property_login(self.root, self.settings).port, 2324)

    def test_no_auth_snapshot_needs_only_port_timeout_and_success_prompt(self):
        self.path.write_text('[telnet]\ntelnet_no_user_password_flag=1\nport=23\ntimeout=5\n'
                             'login_success_flag=#\n', encoding='utf-8')
        login = load_property_login(self.root, self.settings)
        self.assertEqual((login.user, login.password, login.telnet_no_user_password_flag), ('', '', 1))
        with self.assertRaisesRegex(ValueError, '登录成功提示符'):
            require_property_login(self.settings, replace(login, login_success_flag=''))

    def test_cms_legacy_default_and_explicit_empty_match_saved_editor(self):
        for command in ('', 'login_after_input_str=\n'):
            self.path.write_text('[telnet]\ntelnet_no_user_password_flag=1\nport=23\ntimeout=5\n'
                                 'login_success_flag=>\n' + command, encoding='utf-8')
            login = load_property_login(self.root, self.settings)
            editor = TestItemConfigStore(self.path).load().telnet
            self.assertEqual(login.login_after_input_str, editor.login_after_input_str)
            self.assertEqual(property_login_summary(self.settings, login), property_login_summary(self.settings, editor))

    def test_missing_or_malformed_saved_login_never_uses_editor_defaults(self):
        section = ('[telnet]\nport=23\ntimeout=5\nlogin_success_flag=#\n'
                   'input_user_flag=Login:\ninput_password_flag=Password:\n')
        for body in (None, '', 'invalid-private-value', section, section + 'user=test\n',
                     '[DEFAULT]\npassword=invalid-private-value\n' + section + 'user=test\n',
                     section + 'telnet_no_user_password_flag=invalid-private-value\n',
                     section + 'telnet_no_user_password_flag=1\nport=invalid-private-value\n'):
            if body is not None:
                self.path.write_text(body, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'Telnet') as error:
                load_property_login(self.root, self.settings)
            self.assertNotIn('invalid-private-value', str(error.exception))
