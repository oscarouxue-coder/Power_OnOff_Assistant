"""Stop only a uniquely identified power test that actually owns the requested port."""
from dataclasses import dataclass
import re

from src.core.host_resource_lock import physical_key
from src.models.capabilities import CapabilityError
from src.services.capability_jobs import TERMINAL
from src.services.qt_job_control import QtJobControl


@dataclass(frozen=True)
class PortOwner:
    project: str
    job: str
    port: str


def port_owner(host, port):
    held = [item for item in host._service.resources.lease_entries()
            if item.resource_key == physical_key('serial:' + port)]
    candidates = set()
    for item in held:
        execution = host._executions.get(item.project_id)
        if (item.state != 'held' or execution is None or execution.capabilities is None
                or not re.fullmatch(r'[0-9a-f]{32}', item.owner_id)):
            continue
        jobs = execution.capabilities.jobs
        with jobs.lock:
            try:
                row = jobs._row(item.owner_id)
            except CapabilityError as error:
                if error.code == 'job_not_found':
                    continue
                raise
            if row['state'] not in TERMINAL and row['capability_id'] in ('aging.start', 'service_aging.monitor'):
                candidates.add(PortOwner(item.project_id, item.owner_id, port))
    if not held:
        return None
    if len(candidates) != 1:
        raise ValueError(f'{port} 的占用无法唯一对应本机正在运行的挂测。请在任务历史核对占用。')
    owner = candidates.pop()
    if any(item.state != 'held' or item.project_id != owner.project or
           item.owner_id not in (owner.job, f'serial-session:{owner.project}:{port}') for item in held):
        raise ValueError(f'{port} 还有其他占用，请先核对资源。')
    return owner


def request_stop(host, owner):
    if port_owner(host, owner.port) != owner:
        raise ValueError('串口占用已变化，请核对当前任务。')
    execution = host._executions[owner.project]
    if owner.job in execution.resume.series_jobs:
        raise ValueError('任务属于续跑批次，请在原任务中核对当前阶段并请求安全停止。')
    result = QtJobControl(execution).stop_active(owner.job)
    if result.get('job_id') != owner.job or result.get('state') != 'stop_requested':
        raise ValueError('停止回执与原任务不一致，请核对任务历史。')


def finished(host, owner):
    execution = host._executions.get(owner.project)
    if execution is None or execution.closing or execution.capabilities is None:
        raise ValueError('原项目已关闭，串口续办已取消。')
    jobs = execution.capabilities.jobs
    with jobs.lock:
        state = jobs._row(owner.job)['state']
        worker = jobs.threads.get(owner.job)
        if state in ('unknown', 'failed'):
            raise ValueError('原挂测收尾结果待核对，串口续办已停止。')
        done = state in TERMINAL and not (worker and worker.is_alive())
    if done and port_owner(host, owner.port) is not None:
        raise ValueError('原挂测已结束，串口已有新的占用，请重新核对。')
    return done
