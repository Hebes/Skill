# reply-tts 插件

监听 OpenCode 的 `session.text.ended`（文本段结束）和 `session.execution.succeeded`（回复结束），把回复里 `「…」` 中的台词投递给本地便携版 TTS 服务（POST /v1/say），由已打开的朗读网页合成并播放。文本段一结束就即时投递，不必等工具链和整轮执行跑完；回复结束时只补发尚未读过的台词，不重复朗读。

## 启用

在 `C:\Users\16073\.config\opencode\opencode.json` 的 `plugins` 里登记本目录（已在全局配置中添加）：

```jsonc
{
  "plugins": [
    {
      "package": "C:/Users/16073/Desktop/AI技能/Skill/opencode-desktop/便携版TTS/AI插件",
      "options": {
        "endpoint": "http://127.0.0.1:8765/v1/say",
        "voice": "zh-CN-XiaoyiNeural",
        "speed": 1.0
      }
    }
  ]
}
```

## 使用

1. 由插件自动启动服务并自动打开朗读网页（也可手动双击 `便携版TTS\启动.bat`）。
2. 等页脚显示「插件通道：已连接」，点一下页面上的按钮解锁自动播放。
3. 助手回复里的台词用 `「」` 括起时，网页会自动用曉伊朗读这些台词；动作描写等放在括号里不读。
4. 如需手动测试投递：

```powershell
$body = @{ text = '插件通道测试。'; voice = 'zh-CN-XiaoyiNeural'; speed = 1.0 } | ConvertTo-Json -Compress
Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8765/v1/say' -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

## 说明

- 文本段一结束就把该段内已闭合的「…」即时投递，不等工具调用和整轮执行；同一条用户消息里的多个步骤共用同一个 `group`，按顺序续播不互相打断；回复结束时只补发未读的台词，不重复朗读。
- 网页没打开或未连接时，投递返回 `delivered: 0`，台词直接丢弃，不会积压。
- 浏览器自动播放拦截时，网页会停在「已就绪，点击继续」，点「继续」即可出声。
- 仅处理顶层会话，子智能体会话跳过；同一事件/消息被多份插件实例收到时只处理一次，占位文件保留 72 小时后自动清理。
- 台词超过 2400 字会按换行/标点自动分段投递，并带 `group`/`part` 字段让网页按顺序播完；单段投递失败会自动重试最多 3 次。
- 网页端首段切短（≤80 字）并并行预加载后两段，缩短第一次出声的等待；同一组后续分段排队播放，新回复会打断旧回复。
- 插件通道断线后网页会按 1.5s → 2.4s → …（最长 10s）自动重连，并在断线时释放主页面锁（让其他已连接页面接手）；服务重启恢复后无需刷新页面即可继续朗读。
- 服务端口被占用自动换端口时，插件会读取 `便携版TTS\port.txt` 自动切换到实际端口；台词分段上限从 `/health` 的 `max_text_length` 读取（留 100 字余量）。
