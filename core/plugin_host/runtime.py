"""插件运行时协调"""

from __future__ import annotations

from collections.abc import Callable

PRIORITY_DEFAULT = 0
PRIORITY_BACKGROUND = 10   # 如 music_dance
PRIORITY_SESSION = 20      # 如 tomato_clock
PRIORITY_QUIET_MODE = 30   # 如 side_hide（用户主动进入安静模式）


class PluginRuntime:
    def __init__(self) -> None:
        # 当前占用动作控制权的插件
        self._action_owner: str | None = None
        self._priority: int = PRIORITY_DEFAULT
        self._on_preempted: Callable[[], None] | None = None
        self._quiet: bool = False
        self._quiet_listeners: list[Callable[[bool], None]] = []

    def try_begin_action(
        self,
        plugin_name: str,
        priority: int = PRIORITY_DEFAULT,
        *,
        on_preempted: Callable[[], None] | None = None,
        quiet: bool = False,
    ) -> bool:
        next_priority = int(priority)
        next_quiet = bool(quiet)

        if self._action_owner is None or self._action_owner == plugin_name:
            previous_quiet = self._quiet
            self._action_owner = plugin_name
            self._priority = next_priority
            self._on_preempted = on_preempted
            self._quiet = next_quiet
            if self._quiet != previous_quiet:
                self._notify_quiet_listeners(self._quiet)
            return True

        if next_priority > self._priority:
            old_callback = self._on_preempted
            previous_quiet = self._quiet
            # 先切换 owner 再触发旧回调，避免旧回调里 end_action(old_owner) 误伤新锁
            self._action_owner = plugin_name
            self._priority = next_priority
            self._on_preempted = on_preempted
            self._quiet = next_quiet
            if old_callback is not None:
                old_callback()
            if self._quiet != previous_quiet:
                self._notify_quiet_listeners(self._quiet)
            return True

        return False

    def end_action(self, plugin_name: str) -> None:
        # 只有 owner 插件本人才能释放锁，避免其他插件误关
        if self._action_owner != plugin_name:
            return
        previous_quiet = self._quiet
        self._action_owner = None
        self._priority = PRIORITY_DEFAULT
        self._on_preempted = None
        self._quiet = False
        if previous_quiet:
            self._notify_quiet_listeners(False)

    def action_active(self) -> bool:
        # core 中的自动动作通过这个判断是否需要避让插件
        return self._action_owner is not None

    def action_owner(self) -> str | None:
        return self._action_owner

    def priority(self) -> int:
        return self._priority

    def quiet_active(self) -> bool:
        return self._quiet

    def add_quiet_listener(self, listener: Callable[[bool], None]) -> None:
        if listener not in self._quiet_listeners:
            self._quiet_listeners.append(listener)

    def remove_quiet_listener(self, listener: Callable[[bool], None]) -> None:
        if listener in self._quiet_listeners:
            self._quiet_listeners.remove(listener)

    def _notify_quiet_listeners(self, active: bool) -> None:
        for listener in tuple(self._quiet_listeners):
            listener(active)


__all__ = [
    "PRIORITY_BACKGROUND",
    "PRIORITY_DEFAULT",
    "PRIORITY_QUIET_MODE",
    "PRIORITY_SESSION",
    "PluginRuntime",
]
