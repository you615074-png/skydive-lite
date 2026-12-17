# skydive-lite 技术分析：OpenAI Skydive 的实现方式与开源复刻方案

> 状态：分析稿，尚未写新代码。日期：2026-12-17。
> 方法：只用公开资料，加上本机 ChatGPT.app **对外可见的元数据**（Info.plist、签名 entitlements、动态链接的系统框架、资源文件名）。**没有**反汇编，没有 dump 字符串，没有抓包，也没有调用私有接口。这样做是为了遵守 OpenAI 服务条款里禁止反向工程的约定，也避免账号风险。下文凡是推断都会标出来。

---

## 1. 官方 Skydive 的结构（证据 + 推断）

### 1.1 本机可见的证据

检查对象：`ChatGPT.app` 26.1212.41730，内含 `Contents/Resources/Skydive.app`。

| 证据 | 内容 | 说明什么 |
|---|---|---|
| 独立 App | `Skydive.app`，bundle id `com.openai.sky.dive`，版本 26.1214.1002552，**`LSMinimumSystemVersion = 26.0`**，只有 arm64 | 不是 ChatGPT 主程序里的一个面板，而是单独打包的原生 Swift App。至少要 macOS 26 和 Apple 芯片 |
| `Hyperdrive.app` | 和 Skydive.app 是同一个 bundle id、同一个版本 | 内部代号或灰度用的别名，内容相同 |
| 沙箱 | ChatGPT 主程序**有** `app-sandbox`；Skydive.app **没有** | 沙箱 App 拿不到辅助功能权限，也无法向其他 App 注入事件。所以 OpenAI 把 Skydive 单独拆出来、不进沙箱 |
| 权限说明 | `NSScreenCaptureUsageDescription`、`NSMicrophoneUsageDescription` | 只需要屏幕录制、麦克风，再加上辅助功能（辅助功能没有 plist key，由系统 TCC 授权） |
| 链接的系统框架 | **ScreenCaptureKit**、**VideoToolbox**、CoreMedia、CoreVideo、IOSurface | 屏幕采集走 SCStream，用硬件编码（H.264/HEVC），说明**发的是真正的视频流，不是一张张 PNG** |
| 打包的第三方框架 | **`LiveKitWebRTC.framework`**（12 MB） | 传输层是 WebRTC（LiveKit 的分支），和外界说法一致。音视频双向低延迟，可以随时打断 |
| 链接的系统框架 | ApplicationServices、Carbon、CoreGraphics | AXUIElement 读控件树；CGEvent 注入鼠标和键盘；Carbon 做全局热键（⌃Space） |
| 链接的系统框架 | Metal、MetalKit、MetalPerformanceShaders；资源 `SubmittedInk.metallib`、`Shaders/BlossomSurface.metal`；许可文件 `LICENSES/Inkwash.txt`（MIT） | 屏幕上的"墨迹"标注和指示动画是 Metal 画的全屏透明覆盖层 |
| 资源文件 | `CUACursor.tiff`、`LauncherCursor.png` | 有一个**虚拟光标**，用来显示 AI 正在操作哪里，和用户自己的鼠标分开 |
| 资源文件 | `VoiceSounds/start.caf`、`end.caf`、`DeadAir.m4a` | 开始和结束收音的提示音；`DeadAir` 推测用于静音保活或测试 |
| 链接的系统框架 | AVFAudio、AudioToolbox、CoreAudio | 麦克风采集，可能做了回声消除和 VAD |
| 链接的系统框架 | LocalAuthentication | 推断：高风险操作可能用 Touch ID 二次确认 |
| 链接的系统框架 | ScriptingBridge；entitlement 含 `automation.apple-events` | 部分动作直接走 AppleScript / Apple Events（比如打开 App、控制 Finder），不全靠点击 |
| 链接的系统框架 | WebKit、SwiftUI | 设置界面、引导页 |
| 链接的系统框架 | ServiceManagement；`Library/LaunchAgents/SkydiveHelper.plist` | 用 `SMAppService` 注册一个常驻的 LaunchAgent |
| 常驻 Helper | `SkydiveHelper.app`，`LSUIElement`，**有沙箱**，`RunAtLoad` + `KeepAlive`，暴露 Mach 服务 `com.openai.sky.dive.agent`，只链接 AppKit、Carbon、CoreGraphics | 推断：一个很小的常驻进程，负责全局热键和唤醒主 App，用 XPC 通信。真正干活的是不进沙箱的 Skydive.app |

### 1.2 公开资料里的事实

来源都在文末。

- 模型基于 **GPT-6.1 Terra**，是一个"连续流式"的变体，在云端推理。
- 从"截图 → 想 → 动作"的回合制，改成**持续视频流 + 音频 token 直接输入**。模型可以在用户话没说完时就开始动手。
- 官方数据：看到屏幕变化到点击，Default 档快 17 倍，Fastest 档快 26 倍；OSWorld 2.1 单个任务从约 11 分钟降到约 2 分钟。
- 速度档（Deliberate / Balanced / Fast）只改鼠标和键盘的动作速度，不改模型。
- 安全：探测器和推理模型并行审查动作；发送消息、永久删除这类操作前暂停几秒等用户确认；连按两次 Esc 急停；用户动鼠标或键盘会让它暂停。
- 不保留音视频。安全检查触发时会保留对话文本、屏幕内容的文字摘要和操作记录。

### 1.3 还原出的整体架构（推断）

```
┌───────────── 本机 Skydive.app（Swift，不进沙箱）─────────────┐
│ SCStream 屏幕 ─► VideoToolbox 硬编 ─┐                         │
│ 麦克风 ─► AEC / VAD ────────────────┼─► LiveKit WebRTC ═══════╪══► OpenAI 实时会话
│                                    │   (音视频轨 + DataChannel) │      GPT-6.1 Terra 流式模型
│ DataChannel ◄─ 动作 JSON / 文本 ◄───┘                         │      + 并行的安全检查
│   │                                                          │
│   ├─► 执行器：CGEvent（鼠标/键盘）| AX（控件）| AppleEvents（App）│
│   ├─► Metal 覆盖层：虚拟光标、墨迹标注、确认气泡                    │
│   └─► 本地护栏：高危操作确认、Esc×2 急停、用户接管时暂停           │
└──────────────────────────────────────────────────────────────┘
        ▲ XPC
SkydiveHelper（沙箱，常驻 LaunchAgent）：⌃Space 全局热键，唤醒主 App
```

**它为什么快**，归结起来有四点：

1. **不再一问一答**。屏幕和语音是持续流，模型一直在"看"，省掉了每一步上传截图、等首 token 的开销。
2. **视频编码**。帧和帧之间只传变化的部分，比每步一张 JPEG 小两个数量级。
3. **动作流式输出**。动作作为 DataChannel 上的事件一条条下发，执行器拿到一条就执行一条，不用等整轮推理结束。
4. **专门训练的模型**。模型本身就是为"边看边动"训练的。这一点**开源方案复制不了**，只能靠工程手段逼近。

---

## 2. 开源生态调研（GitHub，2026-12-17）

> ⚠️ 风险提示：Skydive 发布后 3 天内冒出了一大批"Skydive 开源替代品"，其中有些星数增长明显不正常：
> - `walidboulanouar/freefall`：12-15 创建，已经 2.2 万星，README 里有赞助广告。
> - `Anil-matcha/open-skydive`：2023 年建的旧仓库，换了名字重新包装。
>
> 而且它们都推荐 `curl | sh` 安装、跳过 macOS 公证。这些工具需要**屏幕录制 + 辅助功能**权限，装了就等于把整台电脑交给它。**只读源码借鉴思路，不要安装它们的二进制。**

### 2.1 值得参考的项目

| 项目 | 语言 | 可以借鉴的点 |
|---|---|---|
| **trycua/cua**（cua-driver） | Rust/Swift | 现有代码已经在用。macOS 驱动成熟：截图、点击、AX、后台投递，还有权限模式 |
| **vercel-labs/agent-desktop** | Rust | **完全用无障碍树、不靠截图**：给每个控件分配一个 ref，按 ref 操作，不抢鼠标焦点。适合给没有坐标定位能力的模型用 |
| **microsoft/OmniParser** | Python | 纯视觉的屏幕解析：检测可交互控件并编号（Set-of-Marks） |
| **bytedance/UI-TARS-desktop** | TS | 完整的桌面 agent 产品形态，加上专门的 GUI 模型 UI-TARS |
| **simular-ai/Agent-S** | Python | 规划和定位分开，用两个模型（planner + grounder） |
| **openai/openai-cua-sample-app** | TS/Py | OpenAI 官方 computer-use 工具协议的样例 |
| **anthropics/claude-quickstarts**（computer-use-demo） | Python | 另一套主流 computer-use 工具协议 |
| `Anil-matcha/open-skydive`（只读） | Python | **"一行一条命令、写完一行立即执行"的流式文本协议**；画面变化才发帧并降采样；dry-run、Drive、Background、Guide 四种模式 |
| `saadkamal/opensky`（只读） | JS | 本地先匹配控件，**命中就不再发截图**；高危操作要求明确 Allow；"show numbers"给控件编号后让模型选 |
| `milind-soni/tiptour-macos`（只读） | Swift | 本地 Whisper + YOLO + Apple OCR 预处理，只把结构化结果发给模型；也是基于 cua-driver |
| `icodehq/icode-dive`（只读） | Go | 一个实时模型（Qwen-Omni-Realtime 或 Gemini Live）端到端处理；目标附近的确认气泡 |
| `lymvista/DeskDive`（只读） | Rust | 本地操作做到毫秒级；HUD 不出现在采集画面里；有 MCP 接口 |
| **livekit/agents**、**pipecat-ai/pipecat** | Py | 实时语音和视频 agent 框架，自带 WebRTC、VAD、打断处理 |
| google-gemini/live-api-web-console | TS | Gemini Live 持续推视频帧的参考实现 |

### 2.2 社区已经形成的共识

几乎所有替代品都走了同一个方向，也正好对应我们要做的事：

- **能接任意模型**，包括 OpenAI 兼容接口、Ollama、vLLM。
- 用 **⌃Space** 唤起。
- 在 **AX 树、OCR、编号**和**像素坐标**之间做混合定位。
- 用户动鼠标就暂停，连按两次 Esc 急停。
- 不可逆操作前必须确认。
- 提供 MCP 接口，让 Claude Code、Codex 等 agent 也能调用。

---

## 3. 现有 skydive-lite 代码的诊断

`skydive_lite.py` 大约 290 行，标准的"截图 → 工具调用 → 执行"回合制，自身没有第三方依赖。

**已经做对的：**
- 执行层复用了 cua-driver，并用 `open -a` 启动 daemon，保住了 TCC 授权身份。这个做法很聪明。
- 锁屏检测。
- 统计缓存命中率和费用。

**离"任意模型 + 接近 Skydive"还差的：**

1. **绑死了一家厂商**：endpoint、模型名、`thinking` 字段都写死成 DeepSeek 的 Anthropic 兼容接口，还要求 `DEEPSEEK_API_KEY`。
2. **用的是 Anthropic 协议**，不是 OpenAI 的 `/v1/chat/completions` 格式。大多数"兼容接口"说的都是后者。
3. **定位只能靠像素坐标**，这对模型要求很高。很多模型能看懂图，但给不准坐标，在这里就用不了。
4. **截图没有降采样**，也没有处理 Retina 坐标换算；画面没变也照样上传。
5. **上下文无限增长**：每一步追加一张截图，从不裁剪，成本和延迟都会越跑越高。
6. **安全**：daemon 带着 `unrestricted` 和 `--dangerously-bypass-approvals` 启动，没有任何本地确认和急停。
7. **连发 user 消息**：自动补的截图紧跟在 `tool_result` 后面，形成两条连续的 user 消息。部分接口会拒绝这种格式。
8. 没有语音、没有覆盖层、没有流式动作。

---

## 4. 复刻方案：分层的"任意模型"架构

### 4.1 核心思路：按模型能力分级

让**最差的模型也能跑**，**更好的模型自动用上更快的路径**。

| 级别 | 模型最低要求 | 交互方式 | 典型模型 |
|---|---|---|---|
| **L0 文本** | 只需要文本（**不需要视觉**） | 本地把 AX 树和 OCR 结果序列化成编号列表，模型回"点 #12" | 任意 OpenAI 兼容的文本模型，包括本地小模型 |
| **L1 视觉 + 编号** | 能看图 | 截图上画编号框（Set-of-Marks），模型选编号；坐标由本地换算 | 大多数多模态模型 |
| **L2 视觉 + 坐标** | 能看图，且能给出准确坐标 | 模型直接给像素坐标（现在的做法） | UI-TARS、Qwen-VL、OpenAI 和 Anthropic 的 CUA 模型等 |
| **L3 实时流** | Realtime/Live 类接口：持续接收音频和画面，边听边说边调工具 | 持续推帧 + 语音，动作以事件形式流式下发，最接近 Skydive | OpenAI Realtime、Gemini Live、Qwen-Omni-Realtime（**各家对视频的支持程度要按当前文档核对**） |

**"能接入的最低门槛"定为 L0/L1**：一个 OpenAI 兼容的 `/v1/chat/completions` 接口就够了；不支持 tool calling 也行，有文本协议兜底。启动时做一次**能力探测**：

- 发一张小图看它能不能识别，判断是否支持视觉；
- 发一个 tools 请求看格式对不对，判断是否支持 tool calling；
- 让它点一个已知位置，看坐标误差，判断定位能力。

结果缓存到本地 profile，之后自动选级别。

### 4.2 模块划分

```
skydive-lite/
├─ core/
│  ├─ providers/      # 适配层：openai_compat（主力）、anthropic、realtime（OpenAI/Gemini/Qwen）
│  │                  #   统一接口：capabilities()、step(obs) -> actions、stream()
│  ├─ protocol/       # 动作 schema：click/type/key/scroll/drag/open/point/say/done
│  │                  #   三种编码：tool calling / JSON / 一行一条的文本命令（流式解析，一行执行一行）
│  ├─ perception/     # 观察：截图（降采样、变化检测）、AX 树、OCR、Set-of-Marks 标注
│  ├─ executor/       # 执行：cua-driver（现有）| agent-desktop（AX ref）| 纯 CGEvent 兜底
│  ├─ safety/         # 护栏：动作分级、高危确认、Esc×2 急停、用户接管时暂停、密码框屏蔽、审计日志
│  └─ loop.py         # 调度：上下文窗口裁剪、重试、计时与计费
├─ app/               # 第二阶段：Swift 菜单栏 App（热键、覆盖层、语音）
└─ cli.py             # 第一阶段入口：skydive-lite run / check / probe / replay
```

### 4.3 关键技术点

1. **观察要省**：
   - 截图降到长边约 1280，用 JPEG。
   - 用哈希判断画面有没有变化，没变就不发图，只发一句"画面无变化"。
   - 历史里只保留最近 N 张图，更早的换成文字摘要。
   - 能用 AX 文本描述的就不发图。
2. **坐标统一**：模型永远在"它看到的那张图"的坐标系里说话，本地负责缩放和 Retina 换算，再加上多显示器的偏移。
3. **流式动作**：用一行一条的文本协议时，边收流边解析，第一行完整就立刻执行，在 L0–L2 上也能拿到一部分"边想边做"的收益。
4. **安全默认偏保守**（开源项目尤其要这样）：
   - 默认 dry-run 或逐步确认，`--live` 要显式打开。
   - 发送、删除、付款、提交表单、输入凭据这类操作强制确认。
   - 连按两次 Esc 全局急停；检测到用户动鼠标或键盘就暂停。
   - 不读也不上传密码框内容。
   - 本地 JSONL 审计日志，记录每一步看到了什么、做了什么。
   - 去掉 `--dangerously-bypass-approvals`。
5. **隐私**：README 写清楚每个服务商会收到什么；支持纯本地模型（Ollama、vLLM）。

### 4.4 路线图

> 以下为初版草图，已被 [DESIGN.md](DESIGN.md) §9 的分阶段计划（含每步验证与 DoD）取代。

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0** | 重构成 provider 抽象 + OpenAI 兼容适配，加能力探测、降采样、上下文裁剪、安全护栏；CLI | 同一个任务（例如计算器）能用 DeepSeek、OpenAI、Qwen-VL、本地 Ollama VL 中至少 3 个跑通 |
| **P1** | 接入 AX 树和 Set-of-Marks（L0/L1），文本协议流式执行 | 不支持坐标的模型也能完成计算器、Finder、Safari 搜索这类任务 |
| **P2** | Realtime 适配（OpenAI Realtime / Gemini Live），持续推帧 + 语音输入 | 能边说边做，可以打断 |
| **P3** | Swift 菜单栏 App：⌃Space、虚拟光标、标注覆盖层、确认气泡；MCP server | 不用终端也能日常使用 |

### 4.5 和官方的差距（实话实说）

- **延迟**：L1/L2 每步 1–5 秒；L3 理想情况下亚秒级，但通用模型做"边看边动"的能力不如专门训练的 Terra 变体。
- **准确率**：取决于所选模型的定位能力；AX 和编号能大幅弥补，但遇到 Canvas、游戏、自绘 UI 只能靠视觉。
- **成本**：按 API 用量计费；持续推视频流的 L3 成本明显高于回合制。

---

## 5. 合规边界（本项目遵守）

- 不反编译、不提取、不调用 OpenAI 客户端的私有接口和协议；不借用 ChatGPT 或 Codex 登录凭据去调私有后端。
- 不使用 OpenAI 的商标图形；README 里写明"与 OpenAI 无关"。
- 只用各家**公开 API** 和用户自己的 Key。

## 参考来源

- OpenAI Developer Community：Meet Skydive — https://community.openai.com/t/meet-skydive-use-your-computer-at-the-speed-of-thought/1431315
- OpenAI Developers on X — https://x.com/OpenAIDevs/status/2132559140262416852
- Latent Space — https://latent.space/p/ainews-template-substack-style-6ccd999f58f86e89/
- Enjoy：ChatGPT's Skydive — https://enjoy.dev/blog/chatgpt-skydive/
- DEV Community — https://dev.to/hassann/openai-skydive-what-it-is-and-how-to-use-it-2a49
- daily.dev — https://daily.dev/posts/openai-s-skydive-a-fast-computer-use-agent-tested-early-luzhy90tg
- 本机 `/Applications/ChatGPT.app` 26.1212.41730 的 Info.plist、`codesign -d --entitlements`、`otool -L`、资源目录列表
