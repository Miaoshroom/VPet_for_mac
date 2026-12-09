# 素材与配置修改指南

主要内容：文档入口页。换桌宠图片、加动作、调自动行为、开关插件等都先看这个。

## 可以改什么

- 替换已有动画的图片帧
- 给已有动作补充不同状态的素材
- 新增一个动作，并让它出现在菜单或自动待机里
- 调整启动、退出、随机插入动画
- 调整鼠标按压、拖动不同区域时触发的动作
- 调整桌宠自动移动的动作、速度和边界
- 配置活动（工作、学习、运动、休息等），调整需求、消耗和奖励
- 配置商店物品目录，修改价格、效果等
- 调整使用物品时 PNG 图标的叠层位置和显示参数
- 开关插件，或修改插件自己的配置
- 配置 AI 聊天（对话、贴纸、动作、长期记忆、人设等）

## 文档入口

| 想做的事 | 看哪里 |
| --- | --- |
| 替换图片、整理动画目录、新增动作素材 | [ASSETS.md](ASSETS.md) |
| 开关插件、修改插件参数、了解插件命名 | [PLUGINS.md](PLUGINS.md) |
| 桌宠存档文件 | [SAVES.md](PLUGINS.md) |
| 使用编辑器调整一些难以手动编辑的配置文件 | [EDITOR.md](EDITOR.md) |
| 配置 AI 聊天、对话风格、贴纸、长期记忆、人设 | [CHAT.md](CHAT.md) |

## 注意事项x

1. JSON 文件不能有注释，逗号也要严格。
2. 动作 id 必须和 `assets/animations/<动作id>` 的目录名一致。
3. `any` 是素材兜底目录，不是桌宠的第五种状态。

桌宠真正的表现状态只有：

```text
happy
normal
poor_condition
ill
```

如果某个动作没有当前状态的素材，桌宠才会尝试找同动作下的 `any`。

## 常用配置文件

| 文件 | 做什么的 |
| --- | --- |
| `config/modes.json` | 注册动作：动作 id、菜单显示名、动作类型 |
| `config/action_settings.json` | 默认动作、提起动作、自动待机、启动退出动画、随机插入动画 |
| `config/interaction_map.json` | 鼠标按压、点击、拖动不同区域时触发什么 |
| `config/move_settings.json` | 自动移动开关、移动间隔、移动速度、屏幕边界 |
| `config/window_settings.json` | 开发模式开关，记录桌宠窗口大小、位置、UI 窗口位置 |
| `config/activity_settings.json` | 活动列表：工作、学习、运动、休息等，含需求、消耗和奖励 |
| `config/item_catalog.json` | 商店物品目录：食物、饮料、药品、清洁、礼物 |
| `config/care_overlay.json` | 使用商店物品时叠加物品 PNG 的位置和显示参数 |
| `config/app_settings.json` | 应用全局设置，目前只有存档位置 |
| `config/plugin_loader.json` | 启用哪些插件 |
| `config/plugin_config/*.json` | 插件自己的配置 |
| `config/chat/ai_settings.json` | AI 聊天：提供方、模型、API Key、超时、温度等 |
| `config/chat/pet_persona.json` | AI 聊天：桌宠人设、性格、语气 |
| `config/chat/user_profile.json` | AI 聊天：用户偏好、称呼、边界 |
| `config/chat/prompt_rules.json` | AI 聊天：对话规则和风格约束 |
| `config/chat/ai_actions.json` | AI 聊天：可用动画动作和物品 |
| `config/chat/pet_stickers.json` | AI 聊天：桌宠贴纸注册 |
| `config/chat/storage.json` | AI 聊天：历史、记忆、贴纸等存储路径 |

其中 `modes.json` , `action_settings.json` , `plugin_loader.json` ， `interaction_map.json` ， `care_overlay.json` 可在桌宠编辑器中编辑，编辑器文档 [PLUGINS.md](PLUGINS.md)

## modes.json：动作注册表

每个动作都要先在 `config/modes.json` 里注册。

```json
{
  "id": "touch_head",
  "title": "摸头",
  "type": "phased"
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 动作 id，必须对应 `assets/animations/<动作id>` |
| `title` | 菜单里显示的中文名 |
| `type` | 动作类型，只能是 `loop`、`phased`、`single` |

动作类型怎么选：

| 类型 | 需要的素材阶段 | 适合什么 |
| --- | --- | --- |
| `loop` | `loop` | 一直循环播放的待机动作 |
| `phased` | `start`、`loop`、`end` | 有开始、持续、结束的动作，比如摸头、睡觉、跳舞 |
| `single` | `single` | 播一次就结束的动作，比如启动、退出、升级 |

## action_settings.json：默认动作

`config/action_settings.json` 控制桌宠自己会播的动作

| 字段 | 说明 |
| --- | --- |
| `default_mode` | 启动后进入的默认循环动作 |
| `press_mode` | 默认按住桌宠时触发的动作 |
| `press_warmup_mode` | 默认按住动作进入持续循环前，额外先播放的 `loop` 动作；留空或删除表示不播放 |
| `press_warmup_loop_min` | `press_warmup_mode` 最少播放次数 |
| `press_warmup_loop_max` | `press_warmup_mode` 最多播放次数 |
| `auto_idle_modes` | 空闲时会随机切换的动作列表 |
| `idle_autoswitch_interval_min_ms` | 自动切换待机动作的最短间隔，单位毫秒 |
| `idle_autoswitch_interval_max_ms` | 自动切换待机动作的最长间隔，单位毫秒 |
| `startup` | 启动时随机选择的 `single` 动作列表 |
| `shutdown` | 退出时随机选择的 `single` 动作列表 |
| `single_insert_modes` | 空闲时随机插入的 `single` 动作列表 |
| `single_insert_interval_min_ms` | 随机插入单次动画的最短间隔 |
| `single_insert_interval_max_ms` | 随机插入单次动画的最长间隔 |

注意事项：这里引用的动作必须已经写在 `modes.json` 里。`press_mode` 只能放 `phased`，`press_warmup_mode` 只能放 `loop`，`auto_idle_modes` 只能放 `loop` 或 `phased`，`startup`、`shutdown`、`single_insert_modes` 只能放 `single`。

按住动作的播放顺序：

```text
press_mode.start
-> press_warmup_mode.loop 播放 press_warmup_loop_min 到 press_warmup_loop_max 次
-> press_mode.loop 持续播放
-> 松手后播放 press_mode.end
```

当前提起动作的配置示例：

```json
{
  "press_mode": "raise_raised_static",
  "press_warmup_mode": "raise_raised_dynamic",
  "press_warmup_loop_min": 2,
  "press_warmup_loop_max": 3
}
```

## interaction_map.json：鼠标互动区域配置

`config/interaction_map.json` 把桌宠显示区域切成一个网格，再指定某些格子被按压、点击、拖动时做什么。

当前配置使用：

```json
{
  "grid": {
    "rows": 7,
    "cols": 7
  }
}
```

意思是把桌宠画面切成 7 行、7 列。行列都从 0 开始数。

一个区域例子：

```json
{
  "name": "touch_head_handle",
  "row_start": 0,
  "row_end": 1,
  "col_start": 2,
  "col_end": 4,
  "press": {
    "type": "press_mode",
    "mode": "touch_head"
  }
}
```

这表示：按住第 0 到 1 行、第 2 到 4 列时，播放 `touch_head`。

行为类型：

| 类型 | 说明 |
| --- | --- |
| `none` | 什么都不做 |
| `move_window` | 拖动桌宠窗口 |
| `press_mode` | 按住时播放某个动作，松开后恢复 |
| `switch_mode` | 切换到某个动作 |

## move_settings.json：自动移动配置

`config/move_settings.json` 控制桌宠的自动移动

| 字段 | 说明 |
| --- | --- |
| `enabled_default` | 默认是否开启自动移动 |
| `interval_min_ms` | 两次移动之间的最短间隔 |
| `interval_max_ms` | 两次移动之间的最长间隔 |
| `tick_ms` | 移动刷新间隔，通常不用改 |
| `moves` | 自动移动可选动作列表 |
| `boundary_px` | 桌宠可以靠近屏幕边缘的范围 |
| `distance_min_px` | 单次移动的最低距离 |
| `distance_max_px` | 单次移动的最高距离（同时作为方向加权上限，0 表示不限制；爬墙触顶吸附除外） |
| `edge_snap_chance` | 水平移动接近左右边缘时直接走到墙根，以及爬墙时直接爬到顶边的概率（0~1） |
| `wall_climb_chance` | 水平移动走到左右墙根后顺势衔接爬墙的概率（0~1） |
| `wall_return_min_px` | 停在左右屏外后自动回到屏幕内边线以内的最小距离（像素，默认 `30`） |
| `wall_return_max_px` | 停在左右屏外后自动回到屏幕内边线以内的最大距离（像素，默认 `80`；设为 `0` 关闭自动回归） |

注意事项：`mode` 必须是一个已注册动作，通常要选带方向感的动作，比如 `walk_left`、`crawl_right`、`climb_left`。

## window_settings.json：窗口配置和开发模式开关

`config/window_settings.json` 开发模式开关，记录桌宠窗口大小、位置、UI 窗口位置。

| 字段 | 说明 |
| --- | --- |
| `display_size` | 桌宠显示尺寸 |
| `display_x` | 桌宠窗口横向位置 |
| `display_y` | 桌宠窗口纵向位置 |
| `preset_position.right_margin` | 回到预设位置时，距主屏幕可用区域右边的距离，默认 24 像素 |
| `preset_position.bottom_margin` | 回到预设位置时，距主屏幕可用区域下边的距离，默认 24 像素 |
| `dev_mode` | 是否显示开发调试信息 |
| `ui_windows` | 养成相关 UI 窗口的位置和大小记录 |

`ui_windows` 目前包含两个子窗口：

| 字段 | 说明 |
| --- | --- |
| `ui_windows.activity` | 活动选择窗口的 x、y、width、height |
| `ui_windows.shop_inventory` | 商店 / 背包窗口的 x、y、width、height |

如果桌宠跑到看不见的位置，点击顶部状态栏桌宠图标菜单中的“回到预设位置”，即可回到主屏幕右下角。位置会按当前桌宠大小和屏幕可用区域计算，避开菜单栏和 Dock；可以修改上述两个边距调整位置，修改后下次点击立即生效。这个预设位置独立于“设置启动位置”。

## activity_settings.json：活动配置

`config/activity_settings.json` 定义桌宠可以执行的各种活动，比如工作赚钱、学习积累经验、运动保持健康、休息恢复状态、日常互动提升好感。

每个活动包含以下字段：

| 字段 | 说明 |
| --- | --- |
| `id` | 活动唯一标识，用于内部引用 |
| `name` | 活动在菜单里显示的中文名 |
| `category` | 活动分类，比如"工作"、"学习"、"运动"、"休息"、"日常互动" |
| `duration_seconds` | 活动持续时长，单位秒 |
| `description` | 活动简短说明 |
| `requirements` | 开始活动需要达到的最低状态值（`energy` / `mood` / `health`） |
| `animation_id` | 活动期间播放的动作 id，必须在 `modes.json` 里注册 |
| `animation_candidates` | 可选，动画候选列表，桌宠会从中随机选择 |
| `costs` | 执行活动消耗的状态值（`energy` / `mood` 等） |
| `rewards` | 完成后获得的奖励（`money` / `exp` / `mood` / `health` / `affection`） |

例子：

```json
{
  "id": "work_cleaning",
  "name": "擦擦屏幕",
  "category": "工作",
  "duration_seconds": 900,
  "description": "接一份短委托，消耗体力和心情换取金币。",
  "requirements": {
    "energy": 30,
    "mood": 20,
    "health": 25
  },
  "animation_id": "work_clean",
  "costs": {
    "energy": 16,
    "mood": 8
  },
  "rewards": {
    "money": 30
  }
}
```

注意事项：
- `animation_id` 和 `animation_candidates` 里引用的动作必须已在 `modes.json` 注册。
- `requirements` 里的状态值不满足时，活动不会出现在菜单里。
- 没有 `animation_candidates` 时，桌宠使用 `animation_id` 指定的动作。

## item_catalog.json：商店物品目录

`config/item_catalog.json` 定义商店里可以购买的所有物品。

每个物品的字段：

| 字段 | 说明 |
| --- | --- |
| `id` | 物品唯一标识 |
| `name` | 物品在商店里显示的中文名 |
| `category` | 物品分类，目前有 `food`（食物）、`drink`（饮料）、`medicine`（药品）、`cleaning`（清洁）、`gift`（礼物） |
| `icon` | 物品图标文件名，对应素材目录里的 PNG |
| `price` | 购买价格，单位金币 |
| `effects` | 使用后的效果，可包含 `satiety`（饱腹度）、`mood`（心情）、`energy`（体力）、`health`（健康）、`cleanliness`（清洁度）、`affection`（亲密度） |
| `description` | 物品简短说明 |

例子：

```json
{
  "id": "rice_ball",
  "name": "饭团",
  "category": "food",
  "icon": "rice_ball.png",
  "price": 12,
  "effects": {
    "satiety": 24,
    "mood": 2
  },
  "description": "简单又顶饱的食物。"
}
```

注意事项：
- `category` 决定物品出现在商店的哪个分类页签。
- `effects` 里只需要写这个物品实际有效的属性，不需要把六个属性都写上。
- `icon` 图片需要放在对应的素材目录里。

## care_overlay.json：使用物品时的 PNG 叠层

`config/care_overlay.json` 控制从背包使用物品、自动使用物品、自动购买并使用物品时，商品 PNG 如何叠到照顾动画上。

| 字段 | 说明 |
| --- | --- |
| `enabled` | 是否启用使用物品时的 PNG 叠层 |
| `actions` | 按动作 id 和宠物状态写完整叠层配置 |

给 `eat`、`drink`、`gift` 添加叠层

`actions` 里的每个动作都按状态分开配置，比如 `actions.eat.normal` 和 `actions.eat.ill`。每个状态块都要完整写一份参数；没有全局默认值

这里只写真实宠物状态：`happy`、`normal`、`poor_condition`、`ill`。注意 `any` 是素材兜底目录，不是这里的配置状态。

单个状态配置字段：

| 字段 | 说明 |
| --- | --- |
| `item_icon_size_ratio` | 商品 PNG 的大小 |
| `item_icon_center_x_ratio` | 商品 PNG 中心点横向位置 |
| `item_icon_center_y_ratio` | 商品 PNG 中心点纵向位置 |
| `item_icon_visible_start_ratio` | 动画播放到多少比例时显示商品 PNG |
| `item_icon_visible_end_ratio` | 动画播放到多少比例时隐藏商品 PNG |
| `item_icon_opacity` | 商品 PNG 透明度 |
| `item_icon_layer` | 商品 PNG 叠放位置，`behind_front` 表示画在 `front` 图层后面 |
| `item_icon_background_enabled` | 是否给商品 PNG 额外画白色底板 |

## app_settings.json：应用全局设置

`config/app_settings.json` 是应用级别的全局配置。

| 字段 | 说明 |
| --- | --- |
| `save_location` | 存档存放位置 |

`save_location` 目前支持：

| 值 | 含义 |
| --- | --- |
| `"project_root"` | 存档放在项目根目录（`VPet_for_mac/`），方便开发调试 |

### 存档位置说明

默认是 `"project_root"`，存档文件直接落在项目根目录里，方便开发时随时查看和修改。

如果只是自己玩，建议把存档放到 macOS 标准的应用数据目录，这样升级桌宠或重新拉代码时不会误删存档。macOS 下标准路径是：

```text
~/Library/Application Support/VPet/
```

