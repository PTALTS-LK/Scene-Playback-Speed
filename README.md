# Scene Playback Speed（场景变速）

Blender 序列编辑器 / 时间轴的**平滑预览变速**插件：逐帧播放、不跳帧、音画同步，附带静音段检测与剪切。

预览专用——渲染输出不受影响。

---

## 与原项目的关系（fork 说明）

本仓库是 **VSE Playback Speed** 的 fork，fork 后改名为 **Scene Playback Speed**，在原有功能上继续开发。

| 项 | 内容 |
|---|---|
| 原始项目 | **VSE Playback Speed** —— 原作者 **Andre**，1.7.43 及此前的功能均由原作者完成 |
| 本 fork 名称 | **Scene Playback Speed**（扩展 id `scene_playback_speed`） |
| 本 fork 维护 | **PTALTS-LK**（上游作者之外的全部代码变更由本 fork 完成） |
| 本 fork 仓库 | <https://github.com/PTALTS-LK/Scene-Playback-Speed>（本仓库，只跟踪自己） |
| 原始项目发布页 | <https://github.com/AndreasLinnartz/vse-playback-speed>（原作者仓库，里面只有插件 zip，无源码） |
| 本 fork 基线 | 上游 **1.7.43** 版本的源码快照 |
| 本 fork 版本 | **1.7.43-lkrmk-0.0.1** |
| 许可证 | GPL-3.0-or-later（沿用上游，原作者版权声明保留） |

几点需要说明：

- **原始作者的 GitHub 仓库里只有插件 zip，没有插件源码**：因此本仓库不设置 `upstream` remote，也不以原作者仓库的提交历史为基线；本仓库只跟踪自己的提交。
- 若想对照 1.7.43 的原始实现，本地 `raw-plugin/` 保存着该版本的源码快照（已在 `.gitignore` 中排除，不纳入版本库），直接用 `diff -u raw-plugin/playback.py playback.py` 就行。
- **版本命名**采用 `上游版本-lkrmk-自身版本`：前面的数字跟着上游走，后面的 `0.0.1` 是本 fork 自己的计数。由于 Blender 对版本字符串有格式要求，落盘时会稍微变形：
  - `blender_manifest.toml` 的 `version` 必须是 Blender 能解析的版本号，写作 PEP 440 本地版本形式 **`1.7.43+lkrmk.0.0.1`**；
  - `bl_info["version"]` 只接受整数元组，写作 **`(1, 7, 43)`**；
  - README、git tag、发布包命名等场合统一使用 **`1.7.43-lkrmk-0.0.1`**。

---

## 相对上游 1.7.43 的改动

| 改动 | 说明 |
|---|---|
| **时间轴也提供变速控件** | Blender 5.0 起时间轴并入 Dope Sheet（`TIMELINE` 模式），其页脚区域被折叠，原插件挂的播放条画不出来。现在改为在 `DOPESHEET_HT_header` 里绘制控件，且只在 TIMELINE 模式生效——Dope Sheet / Action / GPencil 模式不会重复出现一份。旧版独立时间轴空间（`TIME_HT_header`）的挂载路径仍然保留。 |
| **接管条件放宽** | 原来必须有序列条带才接管播放，纯 3D 动画场景拖滑块毫无反应。现在：非 1× 一律接管；1× 且有条带仍接管（保持音画同步）；**1× 且没有任何条带时交回 Blender 原生播放器**，不拿插件时钟拖慢重场景。 |
| **暂停恢复修正** | 暂停后再按 Play 会正确复位暂停标记；无条带场景下拖动滑块也不会再被暂停状态卡死。 |
| **音频设备按需创建** | 场景里没有任何声音条带时不再创建 `aud` 设备、不再空转混音回调。 |

其余功能与上游 1.7.43 一致。

---

## 功能

- 播放条上的**速度滑块**（0.25× 步进）与**百分比滑块**：序列编辑器播放条和时间轴头部各一份，驱动同一个「每场景」设置
- 变速预览**不跳帧**（不是丢帧快进）
- 音频跟随同一时钟（跨剪切点也行）
- Blender 5.1+ 上**音高不变**（YouTube / VLC 那种变速不变调）；旧版本仍会变调
- **Detect Pauses**：检测长段静音或缺失音频（默认 10 秒）
- 红色停顿标记可手动拉伸后再 **Cut Pause**（涟漪删除，空隙自动合上）
- 可选**绿色 Edited 条**：从起点到最后一次剪切，已处理区域一目了然
- 可选 **Keep Playing After Jump**（Pauses 菜单）：预览中移动播放头，播放继续不中断

上游在 **Blender 4.2+** 与 **5.2.1** 上测试；本 fork 的改动在 **Blender 5.3** 上验证（时间轴控件依赖 5.0+ 的空间合并，4.2 走旧版 `TIME_HT_header` 路径）。

---

## 安装

从 zip 安装：

1. 下载 `scene_playback_speed-1.7.43+lkrmk.0.0.1.zip`。
2. Blender → **编辑 → 偏好设置 → 插件 → 从磁盘安装**。
3. 启用 **Scene Playback Speed**。
4. 打开 **Video Editing** 工作区。

Windows / macOS / Linux 均可（Blender 4.2+）。

自行构建扩展包：

```sh
blender --command extension build --source-dir . --output-dir ../build
```

---

## 用法

### 预览速度

滑块位于播放条的 Start / End 旁边——序列编辑器底部，或**时间轴头部**（顶部）。两处驱动同一个每场景设置，所以：

- 在时间轴上调速度，序列编辑器播放时同样生效；
- 反之亦然。

| 控件 | 作用 |
|---|---|
| **Speed** | 0.25× … 4×，四分之一步进 |
| **%** | 同一数值的百分比表示（25 % … 400 %） |
| **1×** | 回到实时（仅非 1× 时出现） |

照常按播放即可。1× 与 2× / 4× 走同一个播放器，所以画面和声音始终对齐。Blender 5.1+ 上变速时人声仍是正常音高。

场景里**没有任何序列条带**（纯 3D 动画）时，1× 交回 Blender 原生播放器，只有非 1× 才切到插件时钟。

### 停顿检测与剪切

1. 底部播放条 → **Pauses → Detect Pauses**。
2. 设置最小停顿长度（例如 10 秒）并确认。
3. 空闲轨道上出现红色条带，可拖动两端调整。
4. 选中红条（或把播放头停在其上）→ **Cut Pause**。
5. 空隙合上，后续条带整体左移。

**Mark Edited After Cut**（默认开启）会从时间轴起点画一条**绿色条**到剪切处，标记已处理区域。

| 菜单项 | 作用 |
|---|---|
| Detect Pauses | 扫描音频中的长静音 |
| Cut Pause | 删除选中 / 播放头处的停顿并合上空隙 |
| Cut All Pauses… | 对所有红标执行（会先确认） |
| Mark Edited to Playhead | 从起点画绿条到播放头 |
| Clear Edited Marks | 清除绿条 |
| Clear Pause Marks | 只清除红色标记 |

F3 搜索：**Cut Pause and Close Gap**、**Detect Pauses**。

---

## 提示

- **2×** 是最适合跟读的速度；3–4× 用于快速扫片，语音会糊。
- **Preview Range** 能把停顿检测限制在你关心的区间，长素材很有用。
- 2 小时的素材按 1 分钟分块扫描（有进度条），大约需要 **30 秒～2 分钟**，取决于 CPU 和编码。
- Cut Pause 合上空隙不依赖播放头位置。
- 如果菜单里找不到 **Cut Pause**，用 Detect Pauses 跑完后 **%** 滑块旁边的按钮。

---

## 开发与测试

代码结构：

| 文件 | 职责 |
|---|---|
| `__init__.py` | `bl_info` 与注册 / 注销入口 |
| `playback.py` | 播放时钟、变速控件 UI（序列编辑器播放条 + 时间轴头部）、接管判定、音频跟随 |
| `silence.py` | 静音段检测与剪切、Edited 标记 |
| `compat.py` | Blender 4.2 – 5.x 的 API 兼容层（`context.scene` 用于非序列编辑器上下文、条带起止帧、FPS 等） |

测试要点：变速与接管相关的回归测试需要在 Blender 的 GUI 会话里跑（依赖真实事件循环），后台模式验证不了播放接管。

---

## 许可与致谢

- 许可证：[GPL-3.0-or-later](LICENSE)。Blender 插件强制要求：可以分享和售卖，但**源码必须保持可获取**。
- 原始项目与原作者：**VSE Playback Speed** by **Andre**——本 fork 的全部基础功能来自上游；fork 后的改动与维护由 **PTALTS-LK** 完成，fork 名称为 **Scene Playback Speed**。
- 本 fork 的改动见上文「相对上游 1.7.43 的改动」。
