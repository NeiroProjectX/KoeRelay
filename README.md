<div align="center">
  <img src="koerelay/api/static/brand-witch.jpg" width="84" alt="KoeRelay" style="border-radius:18px;" />
  <h1>KoeRelay</h1>
  <p>
    连接 Telegram 私人频道与 <a href="https://github.com/NeiroProjectX/Neiro">Neiro</a> 的流媒体网关与后台服务。
  </p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.12-BE4041?logo=python&logoColor=white&labelColor=1F1F23" alt="Python 3.12">
    <img src="https://img.shields.io/badge/FastAPI-HTTP_206-BE4041?logo=fastapi&logoColor=white&labelColor=1F1F23" alt="FastAPI">
    <img src="https://img.shields.io/badge/Telethon-MTProto-26A5E4?logo=telegram&logoColor=white&labelColor=1F1F23" alt="Telethon">
    <img src="https://img.shields.io/badge/Docker-Non--Root-1F1F23?logo=docker&logoColor=white" alt="Docker">
  </p>
</div>

---

## 核心功能

- **按需流式读取**：通过 HTTP 206 分块转发频道内的音频、视频与字幕，服务端不下载完整媒体文件。
- **主号同步 + Bot 分流**：使用主账号监听频道历史与删帖变更，多个 Bot 分担并发拉流请求。
- **归档与投稿整理**：支持通过投稿 Bot 转发入库、自动提取 RJ 番号并关联 DLsite 信息与封面。
- **多端管理后台**：内置网页控制台与 Telegram Mini App，可用于曲库检索、目录编辑、在线试听及节点状态查看。

---

## 部署

### 1. 准备工作

- 在 [my.telegram.org](https://my.telegram.org) 获取 `api_id` 与 `api_hash`。
- 创建一个 Telegram 私人频道，记录 `chat_id`（`-100...` 开头）。
- 在 `@BotFather` 创建 1~5 个拉流 Bot（如需投稿功能再建 1 个投稿 Bot），**全部拉入上述频道并设为管理员**。

### 2. 初始化配置

```bash
git clone https://github.com/NeiroProjectX/KoeRelay.git
cd KoeRelay
cp config.example.yaml config.yaml

# 生成 jwt_secret
openssl rand -hex 32

# 生成管理员密码哈希
docker compose run --rm -it koerelay python -c "import getpass; from koerelay.api.auth import hash_password; print(hash_password(getpass.getpass('Password: ')))"
```

把生成的密钥、密码哈希和 Telegram 凭据填入 `config.yaml`。

### 3. 登录与启动

> 容器以 UID `1000` 运行，首次启动需保证目录权限一致。

```bash
mkdir -p ./data/sessions ./data/covers ./data/stream_cache
chown 1000:1000 config.yaml && chmod 600 config.yaml
chown -R 1000:1000 ./data && chmod 700 ./data/sessions

docker compose run --rm -it koerelay python scripts/login_session.py
docker compose up -d --build
```

启动后在 Neiro 客户端填入服务地址与账号密码即可连接；浏览器打开 `/` 可登录网页后台，在 `@BotFather` 将 `/tg-admin` 配为 Mini App 菜单入口。

---

<details>
<summary>反向代理示例 · 支持格式与常用命令</summary>

### Nginx 反向代理

```nginx
server {
    listen 443 ssl http2;
    server_name media.example.com;

    location /api/media/ {
        proxy_pass http://127.0.0.1:8888;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 3600s;
        gzip off;
    }

    location / {
        proxy_pass http://127.0.0.1:8888;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### 媒体与常用命令

- **支持格式**：音频（`mp3` `flac` `wav` `m4a` `aac` `alac` `aiff`）、视频（`mp4` `m4v` `mov`）、字幕与文本（`lrc` `vtt` `srt` `ass` `txt` `pdf`）、封面图。
- **投稿 Bot**：`/start` `/admin` `/sync_channel` `/backup` `/publish_work`
- **本地测试**：`pip install -r requirements-dev.txt && pytest -v`

</details>

---

<p align="center">
  <sub>仅用于个人私有媒体归档 · 请遵守所在地区法律法规与平台服务条款</sub><br>
  <sub><code>KoeRelay</code> 名称与视觉资产保留版权</sub>
</p>

<p align="center">
  <sub>Copyright © 2026 Aizawa</sub>
</p>
