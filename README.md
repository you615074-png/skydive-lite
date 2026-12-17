# skydive-lite

> 开源、可接任意 OpenAI 兼容模型的“看屏幕 + 操作电脑”agent（开发中）。与 OpenAI 无关，非官方产品。
> 实现原理与复刻方案见 [docs/ANALYSIS.md](docs/ANALYSIS.md)，软件设计（需求/ADR/接口/验证计划）见 [docs/DESIGN.md](docs/DESIGN.md)。下面是当前 v0 原型（DeepSeek 专用）的说明。

用 **DeepSeek-V4.1-Flash-1214**（`deepseek-flash`）驱动本机 macOS 桌面的极简 computer-use demo：截图 → 模型给点击/输入/滚动的工具调用 → 本机 cua-driver 执行 → 再截图，循环到完成。约 250 行 Python，无第三方依赖（系统自带 python3 即可）。

## 用法

```bash
# 环境自检（daemon / 截图 / 是否锁屏），不花 token
python3 ~/Desktop/skydive-lite/skydive_lite.py --check

# 跑任务
python3 ~/Desktop/skydive-lite/skydive_lite.py "打开计算器，计算 1234 乘以 5678" --steps 12

# 关掉思考模式压单步延迟
python3 ~/Desktop/skydive-lite/skydive_lite.py "..." --no-think
```

## 依赖与前提

- `DEEPSEEK_API_KEY`：环境变量或 `~/.hermes/.env`。
- cua-driver 0.21.0 的 `CuaDriver.app`（默认 `~/.hermes/tools/cua-driver-0.21.0-darwin-arm64/CuaDriver.app`，可用 `SKYDIVE_CUA_APP` 指向别处）。脚本用 `open -a CuaDriver.app` 起私有 daemon，保住 `com.trycua.driver` 的辅助功能/屏幕录制授权。
- **屏幕必须解锁**。锁屏时脚本会直接退出（上一版曾把锁屏当桌面往密码框敲字）。
- 脚本以 `permission-mode unrestricted` 跑 daemon：模型点什么都直接执行，没有逐动作确认。不盯着的时候别跑大任务。

## 成本与延迟（实测）

- 12 步任务：约 70 秒，每步 2.4–5.5 s（开思考），11 万 input token 里约 85% 命中缓存。
- 费用约 ¥0.02–0.05 一次任务（空闲价：未命中 ¥1/M、命中 ¥0.02/M、输出 ¥4/M；北京时间工作日 9–12、14–18 为高峰，翻倍）。
- 对比 OpenAI Skydive：它靠视频流输入 + 实时语音 + 悬浮层，速度差一个量级；这里胜在几乎免费、完全可改。

## 临时文件

运行时只在本目录下建 `.run/`（socket + 截图），结束即删。成功或失败都会清掉。
