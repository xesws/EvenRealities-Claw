# deploy/ — 生产部署面

Linux 可用 systemd 管理 Gateway 和 Docker Agent。macOS 开发机可用 `./demo/start.sh --lens`。

## 里面有什么

| 文件 | 干什么 |
|---|---|
| `lens-gateway.service` | 网关（HTTP + WebSocket + ASR + 排版）的 systemd **用户** unit |
| `lens-agent.service` | 管理 Lens Agent 与 Memory Service 的 Docker Compose 栈，供 Lens provider 使用 |
| `Caddyfile.example` | TLS 前端模板（`{$LENS_DOMAIN}` 占位）。不是能直接用的配置 |

配套的三个脚本在 `../scripts/`：

| 脚本 | 干什么 |
|---|---|
| `install-service.sh` | 装网关 unit 并起来 |
| `install-agent-service.sh` | 装 agent unit。preflight 验证 venv、Docker Compose 和 `.env` 中的 LLM key |
| `install-tls.sh` | 装 Caddy、写 Caddyfile、把网关收回 `127.0.0.1`、打开 `trust_forwarded_for` |

后两个脚本支持 `--check`：只跑 preflight，不碰 systemd，也不改任何文件。

## 装机顺序

```bash
# 0. 宿主机 Gateway 的 venv
python3 -m venv gateway/.venv
gateway/.venv/bin/pip install -r gateway/requirements.txt

# 1. 网关
bash scripts/install-service.sh

# 2. agent —— 只有 provider=lens 才要。凭证从仓库根 .env 读
bash scripts/install-agent-service.sh

# 3. TLS —— 需要域名，见下
LENS_DOMAIN=lens.example.com bash scripts/install-tls.sh
```

## Personal Agent

在仓库根目录运行 `python3 scripts/lens-personal.py up` 可单独启动 Agent 和 Memory Service。
两者各有一个 Docker 容器，Agent 端口默认只发布在 `127.0.0.1:18790`。需要设置
`LENS_LLM_API_KEY` 或 `OPENAI_API_KEY`。独立启动时可通过 `--migrate-gateway ~/.lens-gateway`
把现有 Gateway 配置和设备配对复制到新目录，再用 `LENS_STATE_DIR=~/dev/.lens-personal/gateway`
启动 Gateway。systemd 部署可把该状态路径及 `LENS_LOG_DIR=~/dev/.lens-personal/logs/gateway`
的绝对路径写进 Gateway unit 的 drop-in。Gateway 配置中的 `agent.provider` 设为 `lens`。

- `~/dev/.lens-personal/` 保存会话、索引、记忆、清单、提醒、设备配对和轮转日志。
- Agent 只读挂载 `~/dev`。在该目录的 `.lens-personal/workspace.json` 中填入
  `{"write": ["项目目录名"]}` 并重启栈，即可开放该项目写入。该目录和已知项目凭据文件
  会被遮蔽。Docker 内的 Mac 剪贴板已停用。
- 会话与记忆数据库使用各自的密钥。macOS 密钥保存在 Keychain，Linux 密钥保存在
  `~/.config/lens-personal/`。启动时只给相应容器挂载运行期凭据文件，`down` 清理这些文件。
  记忆服务每五分钟向已配置的模型端点发送筛选后的会话文本，抽取结果保存在本地加密数据库。
- 在仓库根目录运行 `gateway/.venv/bin/python demo/chat.py --manage list` 查看会话，
  或进入交互模式使用 `/new`、`/show ID`、`/resume ID`、`/search 关键词`。
  要切换指定眼镜的当前会话，附加 `--session lens:<device_id>`。
- `python3 scripts/lens-personal.py down` 停止容器。会话和日志继续保存在常驻目录。

## 服务运行

**用户服务默认只在你登录期间活着。** 没有 `sudo loginctl enable-linger <你的用户名>`，
服务器重启后两个服务都不会自己回来 —— 而这正是这套 unit 存在的理由。
`install-agent-service.sh` 会尝试替你打开它。

**网关不会拉起 agent。** `config.json` 里的 `ws://127.0.0.1:18790` 只是个要去连的地址，
`lens_gateway/` 里没有任何 `subprocess`。所以两者是**两个独立的服务**，
unit 之间也刻意只有 `After=` 排序、没有 `Requires=` —— 任何一个单独重启都不该带走另一个。
`provider=lens` 却没装 agent 的表现是：网关一切正常，只有说话没反应。

**`.env` 里的 `MODEL_NAME` 不被 agent 读取。** agent 认的是 `LENS_LLM_MODEL`
（`gateway/lens_agent/llm/deepseek.py`）。不设就静默落到代码里的默认模型，没有任何报错。
装完之后 `curl http://127.0.0.1:18790/healthz` 会自报实际用的是哪个模型 —— 以那个为准。

## 没有域名的时候

**先别装 TLS。** 明文 `ws://` 只在你自己信得过的网络里用（比如一台只有你能访问的
内网机器、或者临时演示）—— 配对码和 refresh token 都在那条连接上明文走。

真要对外，`install-tls.sh` 在没有 `LENS_DOMAIN` 时会打印三条路（买域名 ✅ /
Caddy `tls internal` + 手机装根证书 ⚠️ / sslip.io 旁路 ⚠️）以及各自的代价。
结论是买个便宜域名，另外两条花的时间都比那点钱贵。
