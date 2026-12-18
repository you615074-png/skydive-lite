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

- **只做了"能用"**。按计划，安全护栏还没做：没有高危操作确认，也没有急停热键。现有的保护只有这些：
  - 步数上限；
  - 同一动作连续失败 3 次就停止；
  - Ctrl+C 中断；
  - 密码框的内容不会发给模型。

  **请在旁边看着它跑，不要让它处理重要账号和文件。**
- 截图会发给你所选的模型服务商。在意隐私的话用本地模型。
- 速度：每步约 2–5 秒，主要花在模型响应和 cua-driver 的点击等待上（单次点击 0.3–1.8 秒）。
- 原来的单文件原型放在 [`legacy/`](legacy/)。

## 开发

```bash
uv run --with pytest python -m pytest -q      # 66 个单元/组件测试，不需要真实桌面和模型
uvx ruff check src tests
```

## 许可证

MIT
