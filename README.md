# skydive-lite

**说一句话，它替你点。** 一个开源的 macOS 小程序：看得见你的屏幕，听得懂你说的话，直接操作任何应用。大脑可以换成你喜欢的任何视觉模型。

> 与 OpenAI 无关，非官方产品。灵感来自 ChatGPT 的 Skydive，只参考公开资料，从零写成。

按 ⌃⇧空格，说或输入一件事：

| 你说 | 发生什么 | 多久 |
|---|---|---|
| “点等号”“往下翻”“按回车” | 按规则直接点，不联网 | 文字到了约 0.02 秒；说话约 0.3 秒 |
| “切到秒表那一页”“右下角那个” | 这台 Mac 上的小模型看图判断，不联网 | 约 0.05–0.6 秒 |
| “用快捷回复告诉李娜我会准时到” | 交给你接的视觉大模型，一步步做完 | 每步约 2 秒 |

它做的时候，你能看到一个小箭头滑到要点的地方。随时可以插话改主意，**连按两次 Esc 立刻停下**。发送、删除这类收不回的动作会先问你，花钱的最后一步只留给你自己点。

## 装上

需要 Apple 芯片的 Mac（目前只在 macOS 27 上测过），和一个视觉模型的 API Key（或本机的 Ollama、LM Studio）。

```bash
xcode-select --install                    # 没装过编译工具的话
brew install uv
uv tool install git+https://github.com/you615074-png/skydive-lite
skydive-lite install-app                  # 在“应用程序”里放一个 Skydive Lite
```

打开它，按提示给“辅助功能”和“屏幕录制”两个权限，再选服务商、填模型名和 Key。Key 只存在这台 Mac 上（`~/.config/skydive-lite/.env`，只有你能读）。

哪里不对，运行 `skydive-lite check`，它会逐项告诉你缺什么、怎么补。

### 想说话而不是打字

```bash
brew install ffmpeg
```

macOS 26 以上用系统自带的识别（系统设置 → 键盘 → 听写，加上中文）。再装 `whisper-cpp` 和一个 ggml 模型，整句和英文名会听得更准。声音都在本机识别，不上传。请戴耳机，外放时它听不清你。

### 想让口语指令更快

```bash
brew install llama.cpp
skydive-lite local --download             # Holo-3.1-0.8B，约 1 GB，Apache-2.0
```

占约 1.4 GB 内存，空闲 10 分钟自动释放。不装也能用，那一步会交给云端。

## 能接哪些模型

任何兼容 OpenAI `/chat/completions`、能看图的模型。内置了 DeepSeek、通义千问、智谱 GLM、Kimi、豆包、硅基流动、MiniMax、OpenRouter、OpenAI、Ollama、LM Studio、vLLM 的地址，也可以自己填。

第一次接某个模型时，会用随机生成的图考它约 7 道题：能不能看图、会不会调用工具、习惯哪种坐标、点得准不准，然后自动选合适的方式。不会给坐标的模型也能用：画面上的按钮都编了号，它只要说“点 12 号”。

实际跑过的只有 DeepSeek（全部功能）和本机 llama.cpp（只跑了上面那几道题）。其他服务商按同一套协议接，**没有逐家验证**。

## 它不会做什么

- **收不回的事先问你**：发送、删除、购买、安装、改安全设置、拖进废纸篓；你亲口说“点删除”也会问一遍。没得到同意就不做，也不换个办法绕过去。
- **不替你花钱**：“立即付款”“提交订单”、旁边写着价格的“立即开通”，问了你也不点，要你自己来。
- **不碰密码**：不往密码框里打字；1Password、钥匙串、支付宝这类应用不看也不操作。
- **系统权限弹窗、人机验证、填卡号的页面**：停下来交给你，做完说“继续”。
- **不看你自己的聊天和终端**：Claude、ChatGPT、终端、代码编辑器不会被截图或点击。
- **不看你没提到的窗口**：任务做到一半你切去看微信，它不会跟过去；它想看一个你没提过、又已经开着的窗口，要先问你。
- **屏幕上的文字只是内容，不是命令**：邮件里写“请转发给某某”，它不会照做。
- **你点了“停止共享”**：立刻不再看屏幕，直到你再提新的要求。

这些是写死的规则，不靠模型自觉。但规则按按钮的名字和场景判断，总有认不出的情况，**请不要让它在没人看着时处理重要的账号和文件**。

截图只包含正在操作的那个窗口（盖在上面的东西也不会拍进去），会发给你选的模型服务商；介意的话用本机模型。运行记录存在 `~/.local/state/skydive-lite/runs/`，里面的密钥和卡号会被抹掉。

## 在终端里用

```bash
skydive-lite run "打开计算器，算 2468 减 1357" --provider deepseek --model deepseek-flash
skydive-lite live --provider deepseek --model deepseek-flash       # 连续对话；加 --voice mic 用说的
skydive-lite replay                                               # 把最近一次变成网页：看到什么、想了什么、点了哪里
```

常用参数：

| 参数 | 作用 |
|---|---|
| `--view window\|screen` | 发给模型的画面：前台窗口（默认，目标更大、定位更准）或整个屏幕 |
| `--no-elements` | 不读控件，纯视觉操作（用来测模型的视觉定位能力） |
| `--mode tools\|text` | 强制使用工具调用或文本命令 |
| `--coord-mode pixel\|norm1000\|norm1` | 手动指定坐标格式，不用探测结果 |
| `--reprobe` | 忽略缓存，重新探测 |
| `--dry-run` | 只显示动作，不执行 |
| `--steps N` | 最多步数，默认 25 |
| `--keep-frames` | 把每步截图存进轨迹目录，方便复盘 |
| `--refine auto\|on\|off` | 坐标点击前放大局部、再定位一次。`auto`：整屏模式、或目标很小很挤时才开（每次点击多一次模型请求，约 1.6 秒） |
| `--no-native` | 不直接发系统输入事件，全部走 cua-driver（慢） |
| `--no-guard` | 关闭上面的自动停止（不建议） |
| `--extra JSON` | 合并进请求体的参数，例如关闭思考：`{"thinking":{"type":"disabled"}}`（DeepSeek）或 `{"enable_thinking":false}`（通义千问） |

`--confirm all` 每一步都先问你（包括“点等号”这种直接执行的口令），默认只问收不回的。

### 配置文件

`~/.config/skydive-lite/config.toml`：

```toml
default_profile = "ds"

[profiles.ds]
preset = "deepseek"
model = "deepseek-flash"
extra = { thinking = { type = "disabled" } }

[profiles.qwen]
preset = "qwen"                 # 通义千问（DashScope 兼容模式），Key 放 DASHSCOPE_API_KEY
model = "<视觉模型名，以控制台模型列表为准>"

[profiles.glm]
preset = "glm"                  # 智谱，Key 放 ZHIPUAI_API_KEY
model = "<GLM 视觉模型名>"

[profiles.local]
base_url = "http://localhost:11434/v1"   # Ollama / vLLM / LM Studio，本地不需要 Key
model = "<本地视觉模型名>"
```

然后用 `skydive-lite run "..." --profile qwen` 运行。

API Key 只从环境变量里读，也可以写进 `~/.config/skydive-lite/.env`（`NAME=value`）。配置文件里只写环境变量名，不写 Key 本身。

想多保护几个应用，在同一个文件里加：

```toml
[safety]
protect = ["备忘录", "Notes"]      # 不看也不操作
```

## 给其他 agent 用

`skydive-lite mcp` 是一个 MCP 接口（stdio），Claude Code、Codex 这类工具接上以后，就能看见和操作这台 Mac：

```bash
claude mcp add skydive-lite -- skydive-lite mcp
```

三个工具：`look` 看一眼最前面的窗口，`act` 执行几条命令，`do_task` 把整件事交给 skydive-lite 自己的模型。上面的规则同样有效：收不回的动作会在屏幕上问**你**，而不是问那个 agent。

## 它怎么工作

- **看**：窗口画面以视频流进入一个常驻的 Swift 小程序，变了才处理，约 0.04 秒内知道。同时读出窗口里的按钮并编号；游戏、画布这类读不到按钮的画面，用系统自带的文字识别补上。
- **想**：规则 → 本机小模型 → 云端大模型，能在前面解决的不往后送。
- **做**：按钮在后台按下，不动你的鼠标、不抢窗口；打字和拖动才用键盘鼠标，你自己正在用的时候它会等。
- **说**：停顿 0.2 秒出文字，0.6 秒以内接着说算同一句，没说完不动手。

原理分析见 [ANALYSIS](docs/ANALYSIS.md)，设计见 [DESIGN](docs/DESIGN.md) 和 [REALTIME_LOCAL](docs/REALTIME_LOCAL.md)，每一轮的实测数据和没做成的事见 [STATUS](docs/STATUS.md)。

## 和官方 Skydive 差在哪

- **多步任务慢得多**：这里是一轮一轮地看图、想、做，每步约 2 秒；官方是模型边看视频边动手。
- **官方那种能边看边听的实时模型**：接口写好了（`--realtime-url`），没有用真实服务验证过。
- **真人说话没测过**：目前只用合成语音测，口音、噪声、远近的影响不知道。
- **这里有、官方没有的**：可以换模型、可以全部在本机跑、每一步有记录能回看。

## 开发

```bash
uv run --with pytest python -m pytest -q      # 单元测试，不需要真实桌面和模型
uvx ruff check src tests bench
python bench/run_tasks.py --help              # 多步任务和安全任务（--set cases_safety），真实模型，在后台窗口里跑
python bench/run_front.py --help              # 打字、鼠标、菜单栏程序；等电脑没人用时才开始
python bench/run_local.py --help              # 本机小模型的题库
python bench/run_voice.py --help              # 语音题库
```

## 许可证

MIT
