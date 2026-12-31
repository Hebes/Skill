# 便携版 TTS（edge-tts 免费版）

一个可以整个文件夹拷走、到别的 Windows 64 位电脑上直接双击使用的本地朗读服务：

- 后端：Python 3.12 嵌入式版（`runtime\python`）+ `edge-tts`（`runtime\site`），不依赖系统 Python。
- 接口：`POST /v1/audio/speech`，请求格式与原小说网页的 `tts.js` 一致，方便直接复用或二次接入。
- 前端：自带朗读页面，支持分句分段、后台预加载、失败重试、暂停/继续/停止、进度显示。

## 目录结构

```
便携版TTS\
  runtime\
    python\           Python 3.12.10 嵌入式运行时（不要删、不要改结构）
    site\             edge_tts 与依赖（aiohttp / certifi / tabulate / typing_extensions 等）
  app\
    server.py         本地 HTTP 服务（只用标准库 + edge_tts）
    static\           朗读页面：index.html / tts.js / style.css
  config.json         配置（端口、代理、常用音频缓存等）
  启动.bat            双击启动（自动打开浏览器）
  port.txt            服务实际监听端口（启动时自动写入，供插件读取；正常退出时删除）
  常用音频\            常用短句 MP3 缓存（文件名含音色/语速/哈希，可直接播放）
  README.md
```

## 使用方法

1. 双击 `启动.bat`，窗口显示“便携版 TTS 已启动”后会自动打开 `http://127.0.0.1:8765/`。
2. 把文本粘贴进输入框（上限 3000 字），选音色、语速，点「开始朗读」。
3. 朗读时窗口不能关；关闭窗口或按 `Ctrl+C` 即停止服务。

> 如果浏览器没有自动打开，手动访问窗口里显示的地址即可。

## config.json

```json
{
  "host": "127.0.0.1",
  "port": 8765,
  "proxy": "",
  "max_text_length": 3000,
  "open_browser": true,
  "cache_dir": "常用音频",
  "cache_max_chars": 100
}
```

- `port`：端口被占用时会自动往后试最多 20 个端口，实际端口写入 `port.txt`。
- `proxy`：
  - 留空 `""`：自动使用环境变量 `HTTPS_PROXY`，再其次使用 Windows 系统代理（Clash 等开启“系统代理”即可）；都没有则直连。
  - 填地址如 `"http://127.0.0.1:7897"`：固定使用该代理。
  - 填 `"direct"`：强制直连，不走任何代理。
  - 每次请求都会重新读取，改了配置不用重启服务。
- `max_text_length`：单次请求最大字数，默认 3000。
- `cache_dir`：常用短句 MP3 缓存目录（相对路径以 `便携版TTS\` 为基准），默认 `"常用音频"`；填 `""` 关闭缓存。
- `cache_max_chars`：参与缓存的台词最大字数，默认 100，填 `0` 关闭缓存。
  - 不超过上限的台词合成成功后会存成 `常用音频\<音色>__<语速>__<音高>__<哈希>__<台词>.mp3`，下次同参数请求直接读文件返回，不再联网合成。
  - 服务启动时会在后台预热几条常用短句（已存在的跳过，离线时自动跳过不影响服务）。
  - 目录里的 MP3 可直接播放；也可手动增删，删掉后下次用到会重新生成。

命令行参数：`启动.bat --port 9000 --no-browser` 可覆盖端口/不自动开浏览器。

## 接口说明

- `POST /v1/audio/speech`（必须带 `Content-Type: application/json`，返回 `audio/mpeg`）
  ```json
  { "input": "要朗读的文本", "voice": "zh-CN-YunxiNeural", "speed": 1.0, "style": "general", "pitch": "0" }
  ```
  - `input`：必须是字符串，不能为空，长度不超过 `max_text_length`。
  - `speed`：0.5 ~ 2.0（超出会被限制到该范围，非法值按 1.0 处理）。
  - `style`：兼容原网页字段，但免费 edge-tts 通道**不支持风格切换**，会被忽略。
  - `pitch`：支持数字（如 `0` → `+0Hz`）或 `"5Hz"` / `"-5Hz"` 这种写法（大小写不敏感，范围 ±100Hz）。
  - 单次合成失败会自动重试 1 次；成功时返回头 `X-TTS-Voice`、`X-TTS-Rate`、`X-TTS-Style: ignored-by-edge-tts`。
  - 命中常用短句缓存时直接返回缓存的 MP3，并带响应头 `X-TTS-Cache: hit`。
  - 仅接受本机来源请求：`Host` 和 `Origin` 不是 `127.0.0.1` / `localhost` / `::1` 时返回 403。
- `GET /v1/voices`：返回 23 个音色（默认 `zh-CN-YunxiNeural` 雲希·男聲·清朗）。
- `POST /v1/say`（插件投递口，只接收文本）：
  ```json
  { "text": "要朗读的台词", "voice": "zh-CN-XiaoyiNeural", "speed": 1.0 }
  ```
  - 文本只放进内存队列并推给已打开的网页，由网页调用 `/v1/audio/speech` 合成播放；不超过 `cache_max_chars` 字的短句会缓存为 MP3 到 `常用音频\`，之后直接复用。
  - 可选字段 `group`（字符串）与 `part`（从 0 开始的整数）：同一条回复被拆成多段时带上它们，网页会把同组的分段顺序播完，新的一组会打断旧的一组。
  - 返回 `202 {"ok": true, "delivered": 1}`；网页未连接时 `delivered` 为 0，台词直接丢弃不积压。
- `GET /v1/say/events`：SSE 事件流，朗读页面通过它接收插件投递。
- `GET /health`：健康检查（含 `say_subscribers` 已连接网页数）。
- 错误统一返回 JSON：`{"error": "说明"}`，常见状态码 400 / 403 / 413 / 415 / 500 / 502 / 503 / 504。
- 合成请求最多同时处理 4 个，超出排队最多等 30 秒。

## 说明与限制

- **便携 ≠ 离线**：文件夹拷到任意 Windows 64 位电脑（Win10/11 推荐）都能启动，但合成语音时需要联网访问微软朗读服务。
- 免费 edge-tts 走微软 Edge 朗读通道，非官方接口，可能因微软改动失效；音色列表固定为原网页那 23 个。
- 文件夹整体移动即可，别单独拆走 `runtime` 或 `app`；路径里保留中文没问题。
- 如果目标电脑需代理：在 `config.json` 填 `"proxy": "http://127.0.0.1:7897"`（按实际端口改），或开启系统代理。
- 第三方的 `edge-tts` 源码位于 `runtime\site\edge_tts\`，来自开源项目 https://github.com/rany2/edge-tts （LGPL-3.0 / MIT）。
- 配套 OpenCode 插件位于 `AI插件\`（`index.ts`），说明见该目录的 `README.md`；网页需要保持打开并先点过一次页面按钮以解锁浏览器自动播放。
