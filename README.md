# bili-dl-bot

一个跨平台（Windows/macOS/Linux）的 B 站视频下载机器人，支持三种消息平台并可通过配置切换：
- Telegram Bot（轮询模式）
- 钉钉企业内部应用（Stream 模式）
- 飞书自建应用（长连接模式）

## 1. 功能概览

- 自动检测运行系统（Windows/macOS/Linux）
- 从消息中提取 bilibili.com / b23.tv 链接
- FIFO 队列下载（同一时间仅 1 个任务）
- 单链接失败自动重试最多 3 次
- 仅允许指定用户触发下载
- 已下载视频去重（基于 BV/AV）
- 优雅退出（Ctrl+C / SIGTERM）
- RotatingFileHandler 日志轮转（10MB x 5）

## 2. 安装依赖

### 2.1 安装 Python 依赖

```bash
pip install -r requirements.txt
```

如果你准备使用终端二维码登录 B 站，请确保上述依赖完整安装；`bilibili-api-python` 会用于登录并保存凭证。

### 2.2 安装 yt-dlp 与 ffmpeg

#### Windows（PowerShell）

```powershell
winget install yt-dlp.yt-dlp
winget install Gyan.FFmpeg
```

如果你使用 Chocolatey：

```powershell
choco install yt-dlp ffmpeg -y
```

#### macOS

```bash
brew install yt-dlp ffmpeg
```

#### Linux（Debian/Ubuntu）

```bash
sudo apt update
sudo apt install -y ffmpeg
sudo curl -L https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp \
  -o /usr/local/bin/yt-dlp
sudo chmod a+rx /usr/local/bin/yt-dlp
```

## 3. Telegram 配置步骤

1. 使用 `@BotFather` 创建机器人，获取 `token`。
2. 使用 `@userinfobot` 获取你的 `user_id`。
3. 复制配置文件：

```bash
cp config.ini.example config.ini
```

4. 在 `config.ini` 中填写：

```ini
[common]
platform = telegram
poll_interval = 1800
download_path = ./downloads
bilibili_credential_file = ./bilibili_credentials.json
cookie_file =
cookies_from_browser =
queue_maxlen = 1000

[telegram]
token = 你的_bot_token
allowed_user_id = 你的_telegram_user_id
```

## 4. 钉钉配置步骤（Stream 模式）

1. 在钉钉开放平台创建企业内部应用。
2. 获取应用的 `AppKey` 与 `AppSecret`。
3. 获取允许触发机器人的用户 `userId`。
4. 复制配置文件：

```bash
cp config.ini.example config.ini
```

5. 在 `config.ini` 中填写：

```ini
[common]
platform = dingtalk
poll_interval = 1800
download_path = ./downloads
bilibili_credential_file = ./bilibili_credentials.json
cookie_file =
cookies_from_browser =
queue_maxlen = 1000

[dingtalk]
app_key = 你的_app_key
app_secret = 你的_app_secret
allowed_user_id = 你的_user_id
```

## 5. 飞书配置步骤（长连接模式）

1. 在飞书开放平台创建自建应用并开通机器人消息权限。
2. 获取 `app_id` 与 `app_secret`。
3. 获取允许触发机器人的用户 `open_id`。
4. 在 `config.ini` 中填写：

```ini
[common]
platform = feishu
poll_interval = 1800
download_path = ./downloads
bilibili_credential_file = ./bilibili_credentials.json
cookie_file =
cookies_from_browser =
queue_maxlen = 1000

[feishu]
app_id = 你的_app_id
app_secret = 你的_app_secret
allowed_open_id = 你的_open_id
```

## 6. 配置说明

- 切换平台：修改 `platform = telegram` / `dingtalk` / `feishu`
- 轮询间隔：`poll_interval`（秒）
- 下载目录：`download_path`
- B 站登录凭证：执行 `python main.py bilibili-login` 后会自动保存到 `bilibili_credential_file`
- 自动运行时 Cookie：脚本会根据保存的凭证自动生成 `bilibili_runtime_cookies.txt` 供 yt-dlp 使用
- 安全控制：
  - Telegram 使用 `allowed_user_id`
  - 钉钉使用 `allowed_user_id`
  - 飞书使用 `allowed_open_id`

## 7. 运行方式

### 7.1 前台运行

```bash
python main.py
```

### 7.1.1 B 站终端二维码登录

首次使用建议先执行：

```bash
python main.py bilibili-login
```

脚本会在终端打印二维码，使用哔哩哔哩 App 扫码并确认后，会自动：
- 保存登录凭证到 `bilibili_credentials.json`
- 生成 `bilibili_runtime_cookies.txt`
- 后续正常运行 `python main.py` 时自动复用这些凭证

### 7.2 Linux 后台运行（systemd --user）

1. 把 `bili-dl-bot.service` 放到：`~/.config/systemd/user/`
2. 重新加载并启用：

```bash
systemctl --user daemon-reload
systemctl --user enable --now bili-dl-bot.service
```

3. 查看状态：

```bash
systemctl --user status bili-dl-bot.service
```

### 7.3 Windows 后台运行（NSSM）

1. 安装 NSSM。
2. 注册服务：

```powershell
nssm install bili-dl-bot "C:\Path\To\python.exe" "C:\Path\To\bili-dl-bot\main.py"
nssm set bili-dl-bot AppDirectory "C:\Path\To\bili-dl-bot"
nssm start bili-dl-bot
```

### 7.4 Windows 任务计划程序

- 新建任务，触发器可设置为“登录后”或“开机后”。
- 操作：启动程序 `python.exe`
- 参数：`main.py`
- 起始于：项目目录

### 7.5 使用 screen / tmux

```bash
tmux new -s bili-bot
python main.py
# Ctrl+B 再按 D 可脱离会话
```

## 8. 日志查看

```bash
tail -f bili-bot.log
```

Windows PowerShell 可用：

```powershell
Get-Content .\bili-bot.log -Wait
```

## 9. 优雅停止

- 前台：按 `Ctrl+C`
- 后台：发送 `SIGTERM` 或停止服务
- 程序会停止接收新任务，并等待当前下载最多 60 秒后退出
- 退出日志会出现：`Shutdown complete`

## 10. 历史记录与重复下载

- 历史文件：`downloaded_history.json`
- 成功下载后会立即写入 BV/AV 与保存路径
- 若再次发送已下载视频，机器人会提示历史路径并跳过下载
- 若需重新下载：删除历史文件中的对应条目，或直接删除整个 `downloaded_history.json`

## 11. 文件命名规则

- 默认使用视频标题
- 非法字符 `\ / : * ? " < > |` 会替换为 `_`
- 同名文件自动追加 `_1`、`_2` 避免覆盖
- 标题为空或非法时，回退使用 BV/AV 作为文件名

## 12. 常见问题

1. token 无效 / 接口鉴权失败
- 检查 `config.ini` 中对应平台的凭证字段是否完整
- 检查应用权限是否允许机器人收发消息

2. 下载失败
- 网络不稳定会自动重试 3 次
- 若重试后仍失败，检查日志中 `Download failed` 明细

3. B 站报 HTTP 412: Precondition Failed
- 这是 B 站风控问题，不是机器人消息平台的问题
- 推荐直接执行 `python main.py bilibili-login`
- 使用哔哩哔哩 App 扫码并确认，脚本会自动保存登录凭证
- 登录成功后重启机器人再试

4. 报错：Could not copy Chrome cookie database
- 这是 yt-dlp 在 Windows 上读取 Chromium 内核浏览器 Cookie 的已知问题
- 不要继续依赖 `cookies_from_browser = edge/chrome`
- 直接改用 `python main.py bilibili-login` 进行终端二维码登录
- 脚本会自动生成运行时 Cookie 文件，无需手工导出浏览器 Cookies

5. ffmpeg 缺失
- 启动日志会提示 ffmpeg 不在 PATH
- 安装后重启机器人

6. 钉钉或飞书收不到消息
- 检查应用事件订阅/机器人权限是否已开启
- 确认白名单用户 ID（`allowed_user_id` 或 `allowed_open_id`）正确

## 13. 项目文件

- `main.py`：主程序（Telegram + 钉钉 Stream + 飞书长连接 + 队列下载）
- `config.ini.example`：配置模板
- `requirements.txt`：Python 依赖
- `bili-dl-bot.service`：systemd 示例
- `README.md`：使用文档
- `.gitignore`：忽略规则
- `LICENSE`：MIT 许可证
