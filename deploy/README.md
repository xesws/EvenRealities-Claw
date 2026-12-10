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
- Agent 只读挂载 `~/dev`。创建 `~/dev/lens-workspace/` 后，在
  `~/dev/.lens-personal/workspace.json` 中填入 `{"write": ["lens-workspace"], "cwd": "lens-workspace"}`
  并重启栈，即可将它设为专用可写工作目录。`cwd` 可省略。状态目录和已知项目凭据文件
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

## 后台 Codex 任务

运行 `scripts/lens-personal.py up` 时，如果本机 Codex 已登录（文件凭据）或设置了
`LENS_CODEX_API_KEY`，启动器会启用后台队列，同时启动宿主机调度进程和模型代理。
Codex 使用本机配置的模型，可通过 `LENS_CODEX_MODEL` 指定。订阅登录使用宿主机当前的访问令牌，
调度器会同步本机登录的更新。长期无人值守也可使用专用 API key。

主 Agent 通过 `dispatch` 选择 `codex_submit`。最多并行三个 Docker 任务，每个最多
1 个 CPU、768 MiB 内存和 30 分钟。每个任务只有自己的临时工作区，通过 Unix socket 调用模型。
新项目直接从空目录开始。使用现有项目时，`project` 取 `workspace.json` 中已授权的顶层目录名。
调度器复制普通文件，跳过凭据、隐藏文件和链接。原项目的修改以工作区快照 ZIP 交付。

眼镜页脚的 `[3]T1-RUN` 表示三项正在运行，T1 是该组最近一次提交的轮次。
`Q`、`OK`、`ERR` 分别表示排队、完成待查看、失败待查看。手机「后台任务」可查看详情、下载 ZIP。
完成和失败的任务打开后移出页脚计数。交付文件位于
`~/dev/.lens-personal/job-deliveries/<任务 ID>/delivery.zip`。
周边服务更新时需要重启 Gateway 并用启动器更新后端。

## 对话技能和附近地点（0.1.3）

Personal 模式每轮扫描 `~/dev/.lens-personal/agent/skills/<name>/SKILL.md`。
文件开头的 YAML 需要 `name`（与目录名相同）和 `description`，正文写操作步骤。
可对 Agent 说「把刚才的方法存成技能」，也可直接编辑文件。下一条消息会使用新的目录快照。
内置 `create-skill` 指导创建流程；通过对话可以列出、读取、修改、删除自己的技能。

地图查询使用 Google Places API (New)。启动器从环境读取 `LENS_GOOGLE_PLACES_KEY`，
或读取 `LENS_GOOGLE_PLACES_KEY_FILE` 指定的文件（默认查找该个人配置的私有密钥目录），作为文件密钥挂载给 Agent。
仅有 Places key 时，眼镜和手机均显示查询结果，手机可点开具体地点的 Google Maps 链接。
用户要求确认当前位置的城市时，Agent 用同一个服务端 key 调用 Google Geocoding API。
需要在 Google Cloud 项目启用 Geocoding API，并在 key 的 API 限制中允许它。城市反查失败时，设备定位和按坐标查询仍然可用。
需要在插件内显示可缩放、多标记底图时，Gateway 从环境读取 `LENS_GOOGLE_MAPS_BROWSER_KEY`，
供手机内嵌地图加载 Maps JavaScript API；将浏览器 key 限制到网关 HTTPS 来源及该 API。
`LENS_GOOGLE_MAP_ID` 可设置自己的地图 ID。两个 API 需要已启用计费的 Google Cloud 项目。
在插件目录用 `LENS_PLUGIN_GATEWAY_ORIGIN=https://你的网关 npm run pack` 将实际网关加入
包的网络白名单。上传后安装新版插件，首次查附近地点时授权一次定位。手动提供街区或地标
也可查询。浏览器端仅接收受来源限制的浏览器 key。个人 skill 可独立使用。

## 实时导航预览（0.1.4）

新版插件支持 Lens 步行与骑行导航。在 Gateway 的 `config.json` 中设置
`"navigation_preview": true` 可为已配对的新版 Beta 插件启用导航。开发模拟器沿用
原有的无配对文字入口，可重放导航轨迹。后端沿用 `LENS_GOOGLE_PLACES_KEY`，
同一把 key 须获准调用 Routes API、Map Tiles API 和 Places API。底图不通时
仍可显示转弯文字，设备定位失效时暂停推进。正式交付以你的 iPhone 和 G2
锁屏实走为验收条件。
