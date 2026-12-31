# Skill

这里存放可直接拿来用的 AI 技能与配套工具。

## 目录结构

```
Skill\
└─ opencode-desktop\
   └─ 便携版TTS\          本地朗读（TTS）工具，详见下方说明
```

## opencode-desktop

存放 OpenCode 桌面端相关的技能/工具。

### 便携版TTS

一个可以整个文件夹拷走的 Windows 本地朗读服务，把文字合成语音（MP3）并播放。

- **干什么用**：网页粘贴文本朗读；或配合 OpenCode 插件，自动朗读助手回复里 `「…」` 中的台词。
- **怎么用**：双击 `启动.bat`，浏览器打开 `http://127.0.0.1:8765/` 即可；首次使用先在页面上点一下按钮解锁浏览器自动播放。
- **原理**：内置 Python 运行 `app\server.py`，通过 `edge-tts`（微软免费朗读通道，需联网）合成语音；常用短句缓存为 MP3 放在 `常用音频\`。
- **主要目录**：
  - `app\`：服务端 `server.py` 与朗读页面 `static\`
  - `AI插件\`：OpenCode 插件 `index.ts`，把回复中的 `「…」` 投递给本服务朗读
  - `runtime\`：便携 Python 与依赖，不要删改
  - `config.json`：端口、代理、缓存等配置；`启动.bat`：一键启动

更详细的接口与实现说明见 [opencode-desktop/便携版TTS/README.md](opencode-desktop/便携版TTS/README.md) 和 [项目详细文档.md](项目详细文档.md)。
