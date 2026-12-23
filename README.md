# skydive-lite

> 让**任意 OpenAI 兼容的视觉模型**看屏幕、操作你的 Mac。开源，与 OpenAI 无关，非官方产品。
> 原理分析见 [docs/ANALYSIS.md](docs/ANALYSIS.md)，软件设计见 [docs/DESIGN.md](docs/DESIGN.md)，当前实现状态与实测结论见 [docs/STATUS.md](docs/STATUS.md)。

```
你：打开 Safari，搜索 cua-driver github，告诉我第一条结果的标题
  [1] open_app Safari
  [2] type #11 'cua-driver github' enter
  [3] wait 4000
  DONE: 第一条是「AI操控电脑的神器,这个开源框架火了_cua-driver-CSDN博客」   (5 步, 26 秒)
```

## 它怎么工作

每一步：截取**前台窗口**的画面，读取窗口里可操作的控件并编号（`#1 Button "保存"`），一起发给模型；模型回复动作（点 `#12`，或点截图上的坐标）；本机执行，再观察，循环到完成。

- **任何 OpenAI 兼容接口都能接**：`POST {base_url}/chat/completions`，图片用 `image_url` 传。云端（DeepSeek、通义千问、智谱 GLM、Kimi、豆包、硅基流动、OpenRouter……）和本地（Ollama、vLLM、LM Studio）都行。
- **自动探测模型能力**：第一次使用某个模型时，用随机生成的测试图问它约 7 个问题，判断：
  - 能不能看图；
  - 能不能调用工具；
  - **它习惯用哪种坐标**：像素、0–1000 归一化，或 0–1 归一化。不同模型的习惯不一样，同一个模型在工具调用和纯文本两种方式下也可能不一样；
  - 坐标有多准。

  结果缓存 7 天。
- **两种动作格式**：
  - 支持工具调用的模型，用原生 tool calling；
  - 不支持的，用一行一条的文本命令（`click #12`、`type "abc" enter`），也兼容 `click(100,200)`、`<tool_call>{…}</tool_call>` 等常见写法。
- **元素编号优先，坐标兜底**：模型只要会看图、能读懂编号，就能稳定操作，不要求它有精确的坐标定位能力。
- **快速执行**：鼠标、键盘、滚动、拖拽直接发送 macOS 系统输入事件（CoreGraphics），一次点击约 30 ms。如果终端没有"辅助功能"权限，会自动退回 cua-driver（一次点击约 1.5 秒）。
- **整屏纯视觉时两段式定位**：模型先在整张截图上给出大致位置，程序把附近区域放大，让模型再定位一次。
- **最小护栏**：遇到以下情况会停下，交给你处理：
  - 屏幕前面有 macOS 系统权限或认证弹窗；
  - 页面出现验证码或人机验证；
  - 页面涉及支付或填写卡号；
  - 任务中途屏幕锁定。

  程序也不会往密码框里输入内容。

## 安装

需要 macOS（Apple 芯片）、Python ≥ 3.11、[uv](https://docs.astral.sh/uv/)，以及 [cua-driver](https://github.com/trycua/cua)（负责截图、读控件、点击和输入）。

```bash
git clone https://github.com/you615074-png/skydive-lite && cd skydive-lite
export SKYDIVE_CUA_APP=/path/to/CuaDriver.app      # 默认 ~/.hermes/tools/cua-driver-0.21.0-darwin-arm64/CuaDriver.app
uv run skydive-lite check                           # 检查截图、控件读取、权限；不调用模型
```

第一次运行时，macOS 会要求给 **CuaDriver** 授予"辅助功能"和"屏幕录制"权限。授权对象是 CuaDriver，不是终端。

## 用法

```bash
# 列出内置服务商预设，✓ 表示已找到对应的 API Key
uv run skydive-lite providers

# 探测模型能力（约 7 次请求）
uv run skydive-lite probe --provider deepseek --model deepseek-flash

# 执行任务
uv run skydive-lite run "在计算器里计算 2468 减去 1357" --provider deepseek --model deepseek-flash \
    --extra '{"thinking":{"type":"disabled"}}'

# 接任意 OpenAI 兼容服务
uv run skydive-lite run "..." --base-url https://你的服务/v1 --model 模型名 --api-key-env MY_KEY

# 实时会话：持续接收指令，执行中可以随时插话、喊“停”，说“退出”结束
uv run skydive-lite live --provider deepseek --model deepseek-flash --extra '{"thinking":{"type":"disabled"}}'
#   --voice mic            用麦克风说话（在本机识别，音频不出本机）
#   --voice 文件.wav        用录好的音频代替麦克风（按实时速度播放，测试用）
#   --realtime-url wss://…  实验性：改用实时接口（OpenAI Realtime 协议），目前没有用真实服务验证过
```

### 实时会话（`live`）

- **指令来源**：麦克风语音（`--voice mic`）、终端打字，或测试脚本（`--script "0:打开计算器; 3:点 7"`）。语音全部在本机识别，录音需要 `brew install ffmpeg`：
  - macOS 26 起用系统自带的识别（系统设置 → 键盘 → 听写 里要有中文），停顿 0.2 秒就出文字。同音字按读音和屏幕上的按钮名对上（“店家号”→ 点加号）。
  - 装了 whisper.cpp（`brew install whisper-cpp` 加一个 ggml 模型文件）时，由它复核要交给云端的整句，以及带“上/下”的话。它更会认英文名。旧系统上只用它（`--stt whisper`）。
  - 话说到一半停一下没关系：停顿 0.6 秒以内算同一句，没说完之前不动手。“删除”“发送”这类收不回的，一定等满 0.6 秒。
- **三层分工，能在本机解决的不上云**：规则（1 毫秒内）→ 本地判断（按名字 0 毫秒，看图约 0.2 秒）→ 云端大模型（2–3 秒）。
- **简单指令不经过模型**：“点等号”“点 7”“按回车”“打开计算器”“输入：你好”这类指令，在当前控件列表里能唯一对上时直接执行。打字输入约 0.03–0.5 秒点下去；语音从话音落下算起约 0.3 秒；交给本地小模型的口语指令约 0.6 秒。复合或含糊的指令才交给模型。
- **口语化的单步指令在本机判断**：“切到秒表那一页”“5 右边的数字”“把背景去掉”。中文能找到英文按钮（“秒表”→ Stopwatch），对照表读自应用本身。没把握、要好几步，或者难以撤销的（删除、发送、付款……）交给云端模型。
- **真视频流**：窗口画面一变，程序约 0.04 秒内知道，指令一到就用现成的画面和控件。
- **后台点击**：按钮通过系统接口按下，不移动鼠标、不抢前台。应用不支持时退回鼠标点击。
- **插话与打断**：任务执行中说的新话会打断模型正在输出的回复，没执行的动作作废，模型看到新要求和最新画面后重新规划。简单指令会在任务中途直接执行，再告诉模型。“停”立即停下当前任务。
- **受保护应用**：Claude、终端、代码编辑器、ChatGPT/Codex 这类你用来驱动它的应用，永远不会被截图、点击或接收按键。
- **语音播报**：任务结束后用 macOS `say` 读出一句结果（`--no-speak` 关闭）。播报时只听“停”；要戴耳机，外放时你的声音会和播报混在一起，听不出来。

#### 本地小模型（可选）

负责“看图找按钮”的是 Holo-3.1-0.8B（Apache-2.0，约 1 GB）。不装也能用，只是看图那一步改由云端做。

```bash
brew install llama.cpp
uv run skydive-lite local --download     # 从 Hugging Face 下载两个权重文件并校验
```

占约 1.4 GB 内存，空闲 10 分钟自动释放；`--no-local` 关闭整个本地判断。

第一次运行会用系统自带的 `swiftc` 编译一个常驻小程序（约 20 秒，需要 `xcode-select --install`），它负责视频流和后台点击。采集窗口时 macOS 会在标题栏显示紫色的共享标记，这是正常现象；点“停止共享”后，程序就不再主动看屏幕。`--no-helper` 可以关掉它。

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
| `--refine auto\|on\|off` | 坐标点击前放大局部、再定位一次。`auto` 只在整屏模式下开启（每次点击多一次模型请求，约 1.6 秒） |
| `--no-native` | 不直接发系统输入事件，全部走 cua-driver（慢） |
| `--no-guard` | 关闭上面的自动停止（不建议） |
| `--extra JSON` | 合并进请求体的参数，例如关闭思考：`{"thinking":{"type":"disabled"}}`（DeepSeek）或 `{"enable_thinking":false}`（通义千问） |

每次运行都会在 `~/.local/state/skydive-lite/runs/` 下生成一个 JSONL 轨迹，记录每步的模型回复、动作、结果、耗时和 token 数。

### 配置文件（可选）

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

## 当前状态与限制

- **安全护栏只有最小版本**：
  - 遇到系统弹窗、验证码、支付页面、屏幕锁定会停下；
  - 不往密码框输入；
  - 步数上限；
  - 同一动作连续失败 3 次，或在同一画面上反复做同一组动作时，会停止；
  - Ctrl+C 中断。

  **还没有**：高危操作二次确认、急停热键、应用白名单。**请在旁边看着它跑，不要让它处理重要账号和文件。**
- 截图会发给你所选的模型服务商。在意隐私的话用本地模型。整屏模式（`--view screen`）会把屏幕上所有窗口都发出去。
- 速度：每回合约 2–2.5 秒，基本都是模型响应时间。执行动作约 0.03 秒；截图加读控件约 0.1 秒，动作之后会先等画面静止 0.3 秒，免得看到换到一半的页面。工具调用是流式执行的：模型还在输出后面的动作时，前面的已经开始执行。
- 实时会话里，多步任务用的仍是回合制的云端模型，看到的是画面稳定后的截图；持续看画面的只有本地小模型，它只会判断点哪里，不会规划。真正的音视频实时模型（`--realtime-url`）的适配器写好了，但还没用真实服务验证。语音识别目前只用合成语音测过（测试机没有麦克风），真人口音、远场和嘈杂环境都没测。
- 本地小模型的准确率和测法见 [docs/STATUS.md](docs/STATUS.md) 第 8 节，设计和下一步见 [docs/REALTIME_LOCAL.md](docs/REALTIME_LOCAL.md)。
- 原来的单文件原型放在 [`legacy/`](legacy/)。

## 开发

```bash
uv run --with pytest python -m pytest -q      # 132 个单元/组件测试，不需要真实桌面和模型
uvx ruff check src tests bench
python bench/run_local.py --help                # 考本地小模型的题库；截图是你自己的窗口，不要提交
python bench/run_voice.py --help                # 语音题库：合成语音按正常语速喂给真实的语音输入，不点击任何东西
python bench/run_voice_live.py --help           # 语音全流程：对着后台的计算器说话，量“话音落下 → 按下”
python bench/run_tasks.py --help                # 12 个多步任务，用真实云端模型跑，按结果状态判分；在后台窗口里进行
```

## 许可证

MIT
