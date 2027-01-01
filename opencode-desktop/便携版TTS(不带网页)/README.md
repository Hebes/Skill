# 便携版 TTS（精简版，不带网页）

一个可以整个文件夹拷走的本地朗读服务：插件把台词发给本地服务，服务端用 edge-tts 合成后用 Windows MCI 直接播放，**不需要网页，也不需要 `.bat`**。

- 后端：Python 3.12 嵌入式版（`runtime\python`）+ `edge-tts`（`runtime\site`），不依赖系统 Python。
- 播放：服务端 `LocalPlayer`（winmm MCI）直接播放 mp3，同组台词排队顺序播放，新回复打断旧回复。
- 启动：插件首次朗读时用 `runtime\python\pythonw.exe` 直接拉起 `app\server.py`（无黑框）。

## 目录结构

```
便携版TTS(不带网页)\
  runtime\          Python 3.12 嵌入式运行时 + edge-tts 依赖（不要删、不要改结构）
  app\server.py     本地 HTTP 服务（只用标准库 + edge_tts）
  AI插件\index.ts   OpenCode 插件（监听回复、提取「…」台词并投递）
  config.json       配置（端口、代理、音频缓存等）
  常用音频\         常用短句 MP3 缓存（可自行复制/增删）
  README.md
```

## config.json

```json
{
  "host": "127.0.0.1",
  "port": 8766,
  "proxy": "",
  "max_text_length": 3000,
  "cache_dir": "常用音频",
  "cache_max_chars": 100
}
```

- `port`：固定端口，默认 `8766`；被占用时服务启动失败（不会自动换端口），改这里即可。
- `proxy`：
  - 留空 `""`：自动使用环境变量 `HTTPS_PROXY`，其次 Windows 系统代理；都没有则直连。
  - 填地址如 `"http://127.0.0.1:7897"`：固定使用该代理。
  - 填 `"direct"`：强制直连。
  - 每次请求都会重新读取，改了不用重启服务。
- `max_text_length`：单次请求最大字数，默认 3000。
- `cache_dir`：常用短句 MP3 缓存目录（相对路径以本目录为基准），默认 `"常用音频"`；填 `""` 关闭缓存。
- `cache_max_chars`：参与缓存的台词最大字数，默认 100，填 `0` 关闭缓存。
  - 不超过上限的台词合成成功后会存成 `常用音频\<音色>__<语速>__<音高>__<哈希>__<台词>.mp3`，下次同参数直接读文件返回，不再联网合成。
  - 服务启动时后台预热几条常用短句（已存在的跳过，离线时自动跳过不影响服务）。

## 插件启用

在 `C:\Users\16073\.config\opencode\opencode.json` 的 `plugins` 里登记：

```jsonc
{
  "plugins": [
    {
      "package": "C:/Users/16073/Desktop/AI技能/Skill/opencode-desktop/便携版TTS(不带网页)/AI插件",
      "options": {
        "endpoint": "http://127.0.0.1:8766/v1/say",
        "voice": "zh-CN-XiaoyiNeural",
        "speed": 1.0
      }
    }
  ]
}
```

可选 options：`python`（默认 `runtime\python\pythonw.exe`）、`script`（默认 `app\server.py`）、`timeoutMs`、`debugLog`（调试日志路径）。

使用方式：助手回复里用 `「」` 括起的台词会被提取并朗读，动作描写等放在括号里不读。首次朗读时插件自动拉起服务，平时不用手动启动。

## 接口说明

- `POST /v1/say`（插件投递口）：
  ```json
  { "text": "要朗读的台词", "voice": "zh-CN-XiaoyiNeural", "speed": 1.0, "group": "可选分组", "part": 0 }
  ```
  - 校验后查缓存/合成，交给本地播放器播放；短句落盘到 `常用音频\`。
  - 返回 `202 {"ok": true, "delivered": 1, "local": true}`；合成失败返回 `delivered: 0`。
  - 同一 `group|part|text|voice|speed` 120 秒内重复投递会被忽略（防重试重复播放）。
- `POST /v1/audio/speech`（必须带 `Content-Type: application/json`，返回 `audio/mpeg`）
  ```json
  { "input": "要朗读的文本", "voice": "zh-CN-YunxiNeural", "speed": 1.0, "style": "general", "pitch": "0" }
  ```
  - `speed`：0.5 ~ 2.0；`style` 兼容字段但会被忽略；`pitch` 支持 `0` / `"5Hz"` 写法（±100Hz）。
  - 单次合成失败自动重试 1 次；成功带响应头 `X-TTS-Voice`、`X-TTS-Rate`、`X-TTS-Style: ignored-by-edge-tts`，命中缓存带 `X-TTS-Cache: hit`。
  - 仅接受本机来源请求，非本机 `Host`/`Origin` 返回 403。
- `GET /v1/voices`：返回 23 个音色（默认 `zh-CN-YunxiNeural`）。
- `GET /health`：`{"ok": true, "max_text_length": 3000}`。
- 错误统一返回 JSON：`{"error": "说明"}`，常见状态码 400 / 403 / 413 / 415 / 500 / 502 / 503 / 504。
- 合成请求最多同时处理 4 个，超出排队最多等 30 秒。

## 说明与限制

- **便携 ≠ 离线**：文件夹拷到任意 Windows 64 位电脑（Win10/11 推荐）都能启动，但合成语音时需要联网访问微软朗读服务。
- 免费 edge-tts 走微软 Edge 朗读通道，非官方接口，可能因微软改动失效；音色列表固定为 23 个。
- 文件夹整体移动即可，别单独拆走 `runtime` 或 `app`；路径里保留中文没问题。
- 需要代理时在 `config.json` 填 `"proxy": "http://127.0.0.1:7897"`，或开启系统代理。
- 第三方的 `edge-tts` 源码位于 `runtime\site\edge_tts\`，来自 https://github.com/rany2/edge-tts （LGPL-3.0 / MIT）。
- 原版（带网页）位于 `..\便携版TTS\`，两者端口不同（原版 8765，本版 8766），互不影响。
