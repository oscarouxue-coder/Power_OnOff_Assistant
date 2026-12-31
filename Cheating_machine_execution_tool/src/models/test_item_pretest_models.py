"""测试项预备测试的独立请求及结果。"""
from dataclasses import dataclass, field
from typing import Optional

from line_check_assistant.config_store import ChannelConfig
from line_check_assistant.test_item_config_store import OrderConfig, TelnetSettings
from src.models.command_checks import checks_for_channel


@dataclass(frozen=True)
class PretestRequest:
    channels: tuple[ChannelConfig, ...]
    order: OrderConfig
    telnet: Optional[TelnetSettings]
    command_checks: Optional[tuple[dict, ...]] = None
    dut_channels: dict = field(default_factory=dict)

    @property
    def command_count(self):
        return len(self.order.items if self.command_checks is None else self.command_checks)

    def commands_for(self, channel):
        if self.command_checks is None:
            return self.order.items
        number = int(channel.section.rsplit('_', 1)[1])
        return checks_for_channel(self.command_checks, number, self.dut_channels)


@dataclass
class PretestResult:
    total: int
    executed: int = 0
    passed: int = 0
    failed: int = 0
    unchecked: int = 0
    device_errors: int = 0
    cancelled: bool = False

    @property
    def skipped(self) -> int:
        return self.total - self.executed
