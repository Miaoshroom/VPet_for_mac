# 插件配置指南

主要内容：怎么开关插件、每个插件配置大概能改什么，以及 v2 `PluginHost` 插件开发约定。

## 插件开关

插件是否加载由 `config/plugin_loader.json` 控制。

```json
{
  "plugins": [
    "show_sticker",
    "eat_files",
    "music_dance",
    "tomato_clock",
    "side_hide"
  ]
}
```

数组里的名字就是要加载的插件。想临时关闭某个插件，就把它从数组里移除（或在编辑器「插件开关」Tab 中取消勾选保存）。

如需彻底卸载插件，标准流程为：**先在编辑器「插件开关」取消勾选并保存，再删除对应插件文件或目录**（若直接删除目录，启动加载器会跳过缺失入口，不影响其余插件加载）。

例如只保留贴纸和贴墙藏起：

```json
{
  "plugins": [
    "show_sticker",
    "side_hide"
  ]
}
```

## 插件自己的配置

每个插件的详细配置放在：

```text
config/plugin_config/
```

当前已有：

| 文件 | 插件 | 用来改什么 |
| --- | --- | --- |
| `show_sticker.json` | 自动发表情 | 表情列表、出现间隔、显示位置、显示大小 |
| `eat_files.json` | 吃文件 | 吃文件动画、废纸篓路径 |
| `music_dance.json` | 随音乐跳舞 | 音量阈值、节拍对齐、白名单音乐应用、舞蹈动作、单次动画插入概率 |
| `tomato_clock.json` | 番茄钟 | 工作/休息时长、计时器位置、动作分组 |
| `side_hide.json` | 贴墙藏起 | 贴边触发距离、贴墙/爬墙偏移比例、拖出阈值、轻点敲敲与自动爬下参数 |

## show_sticker：自动发表情

配置文件：

```text
config/plugin_config/show_sticker.json
```

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用 |
| `stickers` | 可随机显示的贴纸 id 列表 |
| `interval_min_ms` | 两次贴纸之间的最短间隔 |
| `interval_max_ms` | 两次贴纸之间的最长间隔 |
| `display_duration_ms` | 单个贴纸显示多久 |
| `size_ratio` | 贴纸相对桌宠大小的比例 |
| `position_x` | 贴纸横向位置比例 |
| `position_y` | 贴纸纵向位置比例 |

安静模式（如 `side_hide` 生效）期间会自动隐藏当前贴纸并暂停弹出新贴纸。

## eat_files：吃文件

配置文件：

```text
config/plugin_config/eat_files.json
```

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用 |
| `single_animation` | 吃文件时播放的 `single` 动作 |
| `trash_path` | 文件最后移动到哪里，默认是 `~/.Trash` |

`single_animation` 对应的动作必须在 `config/modes.json` 里注册为 `single`，并且在当前状态下有可播放素材。

文件图标叠在动画上的位置、大小、显示区间等参数直接复用 care_overlay.json 中 "eat" 的配置，不再放在插件配置中。

## music_dance：随音乐跳舞

配置文件：

```text
config/plugin_config/music_dance.json
```

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用 |
| `helper` | 音频采集 Helper 方案目录名（默认 `"btrack"`，对应 `plugins/music_dance/helpers/<name>/bin/audio_helper`） |
| `start_threshold` | 白名单应用正在输出且系统音量 RMS 大于 0 并达到该值持续 `0.8s` 时起舞 |
| `stop_threshold` | RMS 音量降到该值或以下并持续 `1.5s` 时停舞 |
| `beat_sync` | 是否开启主节拍时钟（`MasterBeatClock`）外部时钟对齐（默认 `true`） |
| `music_apps` | 白名单音乐软件 Bundle ID 列表（默认网易云音乐与 MyGo Music，精确或点号前缀匹配）。只有白名单命中且系统未静音时才跳舞，`[]` 会禁用自动起舞 |
| `phased_modes` | 可选舞蹈动作列表 |
| `phased_loop_min` | 每次舞蹈最少循环次数 |
| `phased_loop_max` | 每次舞蹈最多循环次数 |
| `single_modes` | 跳舞中可插入的单次动作 |
| `single_insert_chance` | 插入单次动作的概率 |
| `single_repeat_min` | 单次动作最少重复次数 |
| `single_repeat_max` | 单次动作最多重复次数 |

该插件自包含在 `plugins/music_dance/`（`plugin.py`、`connector.py`、`dev_hud.py`、`helpers/btrack/`），随附预编译 macOS `arm64` CoreAudio Helper（Intel 机型或需离线重编可执行 `uv run python plugins/music_dance/helpers/btrack/build.py`）。系统静音时不会触发起舞；若白名单应用持续输出但连续 10 秒收到全零帧，或组件启动/架构不兼容/意外退出，会弹出非模态指引提示并同步面板状态。`phased_modes` 里的动作一定要是 `phased`，`single_modes` 里的动作一定要是 `single`。当用户把桌宠拖到屏幕边缘进入高优先级安静模式时，跳舞会自动被抢占并停止。

## tomato_clock：番茄钟

配置文件：

```text
config/plugin_config/tomato_clock.json
```

| 字段 | 说明 |
| --- | --- |
| `default_group` | 默认动作分组 |
| `default_mode` | 默认工作动作 |
| `default_focus_minutes` | 默认专注分钟数 |
| `default_rest_minutes` | 默认休息分钟数 |
| `focus_minutes` | 专注时长可选项 |
| `rest_minutes` | 休息时长可选项 |
| `rest_mode` | 休息时播放的动作 |
| `timer_window_y_offset_px` | 计时器窗口纵向偏移 |
| `timer_window_move_step_px` | 计时器窗口微调步长 |
| `groups` | 菜单里的动作分组 |

动作分组例子：

```json
{
  "groups": {
    "study": {
      "title": "学习",
      "modes": [
        "study",
        "study_two",
        "calligraphy",
        "study_paint"
      ]
    }
  }
}
```

`groups.*.modes` 里的动作都应该是适合长时间播放的 `loop` 或 `phased` 动作。若被更高优先级安静模式抢占，番茄钟会仅退让动画控制权并保留倒计时与计时窗口，退出安静模式后自动接回番茄动画。

## side_hide：贴墙藏起

配置文件：

```text
config/plugin_config/side_hide.json
```

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用 |
| `edge_trigger_px` | 手动拖到屏幕左/右边缘多少像素内松手触发吸附贴墙 |
| `snap_offset_left_ratio` | 吸附左边缘时按窗口宽度的水平偏移比例（默认 `-0.438`，随缩放自适应） |
| `snap_offset_right_ratio` | 吸附右边缘时按窗口宽度的水平偏移比例（默认 `0.439`，随缩放自适应） |
| `climb_offset_left_ratio` | 沿左墙下滑时按窗口宽度的水平偏移比例（默认 `-0.28`） |
| `climb_offset_right_ratio` | 沿右墙下滑时按窗口宽度的水平偏移比例（默认 `0.28`） |
| `drag_exit_distance_px` | 贴墙态下按住任意可见区域拖动超过该像素后退出贴墙并无缝衔接正常拖拽 |
| `enable_knock_on_click` | 贴墙态下轻点桌宠是否播放敲敲（`knock`）动作 |
| `auto_descend_enabled` | 贴墙久待后是否自动沿墙爬到底部并恢复默认待机 |
| `auto_descend_min_ms` | 自动沿墙爬下的最短等待毫秒数（默认 `1800000`） |
| `auto_descend_max_ms` | 自动沿墙爬下的最长等待毫秒数（默认 `3600000`） |
| `descend_speed_px_per_sec` | 沿墙爬下的垂直速度（像素/秒，默认 `110`） |

行为说明：
- 手动拖动桌宠到屏幕左/右边缘松手即可吸附贴墙（动作 ID 固定按 `side_hide_{left|right}_{main|knock}` 解析）并进入**安静模式**：自动停止随机移动、自动待机切换、随机 single 插播、随机发表情与音乐跳舞，并阻断自动照顾及 AI 视觉动作。
- 贴墙久待到达随机空闲时间后会切到 `climb_{left|right}` 沿墙爬到底部，播完收尾后回到屏内并恢复默认待机。
- 贴墙期间轻点可触发一次敲敲（`knock`），按住拖动超过 `drag_exit_distance_px` 会立刻解除贴墙并无缝进入常规提起拖拽；点击状态栏「回到预设位置」或切换为无素材状态（如 `ill`）也会自动退出。

## 插件开发约定

如果要新增插件，至少下面这几个地方要对上。

### 1. 插件文件名

插件名写在 `config/plugin_loader.json` 里，例如：

```json
{
  "plugins": [
    "side_hide"
  ]
}
```

对应文件：

```text
plugins/side_hide.py
```

如果插件是目录形式，也可以是：

```text
plugins/eat_files/plugin.py
plugins/music_dance/plugin.py
```

### 2. 插件类名

插件类名使用大驼峰加 `Plugin`。

```text
show_sticker -> ShowStickerPlugin
music_dance -> MusicDancePlugin
tomato_clock -> TomatoClockPlugin
side_hide -> SideHidePlugin
```

### 3. 插件基础接口（v2 `PluginHost`）

新插件统一采用 **API v2**，只接收 `PluginHost` 实例作为构造参数（旧 v1 插件缺省 `PLUGIN_API_VERSION = 1` 仍继续接收 `context` 字典以保持向后兼容）。

#### 类元数据与生命周期方法

```python
from core.plugin_host import PRIORITY_QUIET_MODE

class MyPlugin:
    PLUGIN_API_VERSION = 2
    PLUGIN_NAME = "my_plugin"
    MENU_TITLE = "我的插件"  # 编辑器「插件开关」与右键/状态面板会自动发现

    def __init__(self, host) -> None:
        self._host = host
        self._enabled = True

    def menu_title(self) -> str:
        return self.MENU_TITLE

    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def start(self) -> None:
        ...

    def shutdown(self) -> None:
        ...
```

> 若插件需要自定义子菜单（而非简单开关），可实现 `build_menu(self, root_menu: QMenu) -> None`。

#### 动作控制权优先级常量（`core.plugin_host`）

| 常量 | 数值 | 适用场景 |
| --- | --- | --- |
| `PRIORITY_DEFAULT` | `0` | 默认 / 最低优先级 |
| `PRIORITY_BACKGROUND` | `10` | 后台响应型动作（如 `music_dance`） |
| `PRIORITY_SESSION` | `20` | 持续会话型动作（如 `tomato_clock`） |
| `PRIORITY_QUIET_MODE` | `30` | 用户主动进入的安静/独占模式（如 `side_hide`） |

高优先级可抢占低优先级；抢占时 `PluginRuntime` 会**先切换 owner** 再触发旧 owner 的 `on_preempted` 回调，防止旧回调误释放新锁。

#### `PluginHost` 核心方法一览（`core/plugin_host/host.py`）

| 分组 | 方法 | 说明 |
| --- | --- | --- |
| **独占控制权** | `can_start_exclusive()` | 检查当前是否无养成活动、照顾动画或不可打断 `single` 动画运行 |
| | `try_begin_exclusive(owner, priority, *, on_preempted=None, quiet=False)` | 申请控制权；成功后自动停 `mode_autoswitch` 并打断 `auto_move` |
| | `end_exclusive(owner, *, resume_mode=True)` | 释放控制权、停播并解除 `visual_override`；`shutdown()` 传 `resume_mode=False` |
| **托管式动画** | `play_phased(owner, action_id, *, loop_forever=True, loop_count=1, on_finished=None, on_loop_entered=None, external_loop_clock=False)` | 经宿主唯一通道播放分段动画并自动维护 `visual_override`；`on_loop_entered` 在 `start` 首次进入 `loop` 时触发一次 |
| | `finish_phased(owner, *, on_finished=None)` | 触发当前分段动画进入 `end` 收尾阶段 |
| | `refresh_phased_state(owner)` | 表现状态变化后将当前循环切到新状态变体 |
| | `stop_playback(owner)` | 立即停播当前托管动画（不释放独占锁） |
| | `is_action_available(action_id)` / `pet_state()` | 查询当前状态下分段动作是否可播及当前表现状态 |
| | `is_single_available(action_id)` / `play_single(owner, action_id, *, on_finished=None, external_clock=False)` | 查询单次动作是否可播，并经宿主安全播放可打断的 `single` 动画（可选外部时钟驱动） |
| | `playback_loop_progress(owner)` / `sync_playback_elapsed_ms(owner, elapsed_ms)` | 查询当前托管动画进度 `(elapsed_ms, duration_ms)`，并在外部时钟模式下按毫秒同步帧位置 |
| | `set_pet_glow(owner, color, blur_radius=0.0)` | 为当前独占动作设置或清除桌宠外发光效果 |
| **窗口几何** | `window_rect()` / `screen_bounds()` | 获取窗口全局矩形与所在屏幕 `(geometry, availableGeometry)` |
| | `move_window(x, y)` | 移动窗口并同步重排状态面板与聊天窗口 |
| | `cancel_active_user_interaction()` | 立即取消正在进行的按住互动（如吸附时跳过 `raise` 收尾） |
| **交互与信号** | `register_drag_finished_hook(callback)` | 注册拖拽松手钩子；返回 `True` 表示接管松手流程 |
| | `notify_plugin_state_changed()` | 插件运行期主动变更启停状态时，通知宿主刷新状态面板开关显示 |
| | `set_pointer_override(owner, *, on_click=None, on_drag_start=None, drag_threshold_px=None)` / `clear_pointer_override(owner)` | 接管或解除窗口左键点击与拖拽 |
| | `is_interaction_active(owner=None)` / `pause_for_interaction()` / `resume_after_interaction()` | 查询是否处于用户或外部单次互动中，以及在用户互动期间统一暂停与恢复托管插件动画 |
| | `pet_state_changed` / `interaction_finished` / `return_preset_requested` / `window_resized` / `drag_moved` | Qt 信号，通知表现状态变化、互动结束、「回到预设位置」、窗口尺寸变化与拖拽移动 |

#### v2 插件架构红线

1. **只依赖 `PluginHost` 与配置模块**：禁止直接持有或访问 `PetWindow`、`PetAnimationDirector`、`SinglePlayer`、`ModeAutoSwitch`、`AutoMoveController` 或 `window._label`。
2. **禁止直连上屏与轮询**：禁止连接 `window.set_pixmap`，禁止用 `QTimer.singleShot(50, ...)` 轮询等待动画结束。
3. **禁止向窗口硬贴业务方法**：窗口与输入/显示控制器只保留通用宿主钩子，不写具体插件逻辑。
4. **禁止无生命周期保护的定时回调**：所有定时器须挂载在受控 `QObject` 下并在 `shutdown()` 清理。
5. **保持自动发现约定**：保留 `PLUGIN_NAME`、`MENU_TITLE` 与开关/生命周期方法，即可被菜单和编辑器自动识别。

## 注意事项

1. 改完配置要重启桌宠，多数配置是在插件启动时读取的，不会实时刷新
