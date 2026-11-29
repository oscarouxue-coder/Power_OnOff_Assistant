"""Recover one unfinished creation wizard per local workspace."""
import json
from pathlib import Path
import uuid

from src.core.host_resource_lock import HostResourceLock
from src.services.project_store import atomic_json


class ProjectWizardDraft:
    def __init__(self, directory):
        self.path = Path(directory).resolve() / 'project_wizard_draft.json'

    def read(self):
        if self.path.resolve() != self.path:
            raise ValueError('向导草稿路径已重定向')
        try:
            with self.path.open(encoding='utf-8') as stream:
                record = json.load(stream)
        except FileNotFoundError:
            return {'draft': None, 'token': ''}
        if (not isinstance(record, dict) or not isinstance(record.get('token'), str)
                or 'draft' not in record or not isinstance(record['draft'], (dict, type(None)))):
            raise ValueError('向导草稿格式无效，请核实工作区文件')
        return record

    def write(self, draft, expected_token):
        if draft is not None:
            fields = draft.keys() if isinstance(draft, dict) else ()
            base_fields = set(fields) - {'configuration_steps'}
            if (base_fields not in ({'name', 'directory', 'page', 'profile'}, {'name', 'parent_directory', 'page', 'profile'},
                               {'name', 'parent_directory', 'page', 'profile', 'environment'})
                    or ('configuration_steps' in fields and not isinstance(draft['configuration_steps'], dict))
                    or not isinstance(draft['name'], str)
                    or not isinstance(draft.get('parent_directory', draft.get('directory')), str)
                    or type(draft['page']) is not int or not isinstance(draft['profile'], dict)
                    or ('environment' in draft and not isinstance(draft['environment'], dict))
                    or len(json.dumps(draft, ensure_ascii=False)) > (1024 if 'configuration_steps' in fields else 128) * 1024):
                raise ValueError('向导草稿字段无效')
        with HostResourceLock(['configuration:' + str(self.path)], reentrant=False):
            if self.read()['token'] != expected_token:
                raise ValueError('向导草稿已更新，请重新打开核对')
            record = {'draft': draft, 'token': uuid.uuid4().hex}
            atomic_json(self.path, record)
            return record
