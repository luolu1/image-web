# 操作系统镜像托管平台

基于 FastAPI + PostgreSQL 的内网镜像上传/下载平台。支持管理员与普通用户两种角色，
镜像文件流式落盘，上传时自动计算 MD5 与 SHA-256，支持大文件**断点续传**。

## 快速开始

三种部署方式任选其一。脚本均可重复执行：已有的数据库、配置和数据都会保留。

### 方式一：一键安装（原生，推荐）

在 Debian/Ubuntu 或 RHEL/CentOS/Rocky/Alma 上以 root 执行，脚本会自动装好
**Python 3、PostgreSQL、venv、rsync、curl、tzdata** 等全部依赖，创建专用用户与数据库，
生成随机口令，安装 systemd 服务并等待健康检查通过：

```bash
git clone git@github.com:luolu1/image-web.git
cd image-web
sudo ./deploy/install.sh
```

自定义端口、目录和管理员口令：

```bash
sudo ./deploy/install.sh --port 8080 --dir /srv/image-web \
     --admin-email admin@corp.local --admin-password 'YourStrongPass123!'
```

也可用环境变量：`APP_DIR`、`PORT`、`DB_NAME`、`DB_USER`、`DB_PASSWORD`、
`ADMIN_EMAIL`、`ADMIN_PASSWORD`、`SERVICE_NAME`。

完成后访问 `http://<服务器IP>:8000`，管理员账号为 `admin@example.com`，
初始口令打印在结尾提示或 `/etc/image-web/image-web.env` 中（首次登录强制改密）。

### 方式二：Docker Compose 一键部署

脚本自动安装 Docker 与 Compose 插件，生成 `.env`（随机数据库口令与会话密钥），
构建镜像并拉起 web + PostgreSQL 两个容器：

```bash
git clone git@github.com:luolu1/image-web.git
cd image-web
sudo ./deploy/docker-install.sh              # 默认 8000 端口
sudo ./deploy/docker-install.sh --port 8080  # 自定义端口
```

若所在网络对 `docker.io` 不可达，可把应用基础镜像与数据库镜像指向内网可达的镜像源：

```bash
BASE_IMAGE=ce.imgcloud.qzz.io/library/python:3.13-slim \
DB_IMAGE=ce.imgcloud.qzz.io/library/postgres:16-alpine \
sudo ./deploy/docker-install.sh --port 8080
```

常用运维：

```bash
docker compose -p image-web ps                # 查看状态
docker compose -p image-web logs -f web       # 跟随日志
docker compose -p image-web down              # 停止（数据保留在项目目录 ./data 与 ./db-data）
docker compose -p image-web up -d --build     # 升级后重建
```

数据库与镜像文件分别保存在项目目录下的 `./db-data`（PostgreSQL）与 `./data`（上传文件、密钥），
均为普通本地目录，直接拷贝即可迁移备份；`down` 不会删除数据，只有手动删除这两个目录才会丢数据。

### 方式三：Docker 手动部署

不想用脚本时，手工三步即可（需要已装 Docker）：

```bash
# 1. 准备环境变量（口令与密钥请自行替换）
cat > .env <<'EOF'
POSTGRES_DB=imageweb
POSTGRES_USER=imageweb
POSTGRES_PASSWORD=change-me-please
IMAGE_WEB_SECRET_KEY=please-change-this-to-a-random-string
IMAGE_WEB_PORT=8000
IMAGE_WEB_ADMIN_EMAIL=admin@example.com
IMAGE_WEB_ADMIN_PASSWORD=ChangeMe123!
EOF

# 2. 构建并启动
docker compose -p image-web up -d --build

# 3. 确认健康
curl -fsS http://127.0.0.1:8000/healthz   # {"status":"ok","database":"up"}
```

只用 `docker` 而不装 Compose 时，可分别启动数据库与 web 容器，把
`IMAGE_WEB_DATABASE_URL` 指向数据库容器即可；建表由应用启动时自动完成。

### 更新到最新版本（一键）

更新只需一个脚本，它会自动判断当前是原生还是 Docker 部署，`git pull` 后原地升级，
数据、配置与虚拟环境都保留：

```bash
cd /opt/image-web
sudo ./deploy/update.sh
```

行为要点：

- **复用已有 `.venv`**：不会用系统里较旧的 Python 重建环境，只按 `requirements.txt` 增量更新依赖。
  只有在 `.venv` 缺失时才新建，且要求 Python 3.10 及以上（找不到会明确报错，不会悄悄降级）。
- **Docker 部署**：重新构建镜像并 `up -d` 滚动重启，`./data` 与 `./db-data` 不受影响。
- **健康检查与自动回滚**：更新后请求 `/healthz`，未就绪则回滚到更新前的提交并重启。
- 本地有未提交改动时会先 `git stash`，不会丢失。

可选参数：`--dir`（安装目录）、`--branch`（默认 `main`）、`--service`（systemd 服务名）、`--port`。
也可用环境变量 `APP_DIR`、`BRANCH`、`SERVICE_NAME`。

### 部署方式对比

| | 原生一键脚本 | Docker Compose 一键脚本 |
|---|---|---|
| 依赖 | 系统 Python 3 + 本机 PostgreSQL | 仅 Docker |
| 进程管理 | systemd（开机自启、崩溃重启） | Docker restart 策略 |
| 数据位置 | `APP_DIR/data` 与数据库目录 | 项目目录下的 `./data` 与 `./db-data` |
| 升级 | `sudo ./deploy/update.sh` | `sudo ./deploy/update.sh` |
| 适用 | 内网物理机/虚拟机 | 已容器化或需隔离环境 |

## 功能

- 角色：管理员 / 普通用户，普通用户含姓名、部门、邮箱
- 上传：浏览器分片上传（默认每片 8 MiB），**刷新页面或断网后可继续上次进度**，
  支持暂停 / 继续 / 取消，失败自动指数退避重试；未启用 JS 时回退整包上传
- 每个镜像记录：文件名、上传日期、文件大小、MD5（另存 SHA-256）、系统/版本/架构、备注、上传人、下载次数
- 主导航固定五项：概览 / 镜像库 / 上传镜像 / 管理后台 / 个人设置；「概览」汇总本人镜像数、
  容量、下载量与操作系统/部门分布图，登录后默认进入
- **数据隔离**：普通用户的镜像库、详情、下载、概览统计与筛选选项都只包含自己上传的镜像；
  访问他人镜像返回 404。管理员通过「管理后台 → 镜像管理」查看与治理全站镜像
- 镜像列表固定 11 列：镜像文件、系统、架构、大小、MD5、上传人、部门、描述、存储池、
  上传日期、下载
- 筛选为一行下拉菜单（改选即自动提交）：关键字（文件名 / MD5 / 系统 / 描述 / 上传人
  等多字段模糊匹配）、范围（管理员可选全部 / 只看我的），以及系统 / 架构 / 部门 / 存储池四组
  **下拉多选**（同组内取并集，组与组之间取交集，摘要显示已选项，「全部」清空该组）、
  排序（最新 / 最早 / 大小 / 下载最多 / 文件名）；有生效条件时可一键清除
- 详情页展示完整校验值，MD5 重复时给出提示（仅与本人镜像比对）
- 下载：附带原始文件名、`Content-Length`，并累加下载次数
- 管理后台：总量统计（镜像数 / 容量 / 下载量 / 用户 / 存储池 / 磁盘剩余）、四张
  服务端渲染的环形图（上传统计、下载统计、系统类型、存储池占用）、用户增删改停用、
  重置密码、全量镜像管理与删除
- 存储池：可查看镜像实际存放路径，后台新增 / 改名 / 启用停用 / 设为默认 / 删除（路径创建后不可修改），
  上传时可选目标池，文件按池落盘、按池解析下载与删除
- 界面：深色产品化设计系统（分层表面、设计令牌、内联 SVG 图标、状态徽章与完整空状态），
  页面头部含面包屑与主操作，表格固定列宽 + 粘性表头 + 单行截断，支持键盘焦点可见，
  长文件名与大数据量下布局保持一致，390px 移动端无横向溢出
- 安全：会话 Cookie 签名、CSRF 校验（含 API 的 `X-CSRF-Token` 头）、scrypt 密码哈希、
  登录失败限速、上传大小/磁盘余量限制、安全响应头（CSP / nosniff / frame-deny）、路径穿越防护

## 目录结构

```
image-web
├── app/
│   ├── main.py       # 路由、HTTP 处理与模板渲染
│   ├── serve.py      # 进程入口（配置 + 日志 + uvicorn）
│   ├── config.py     # 配置文件 / 环境变量
│   ├── db.py         # PostgreSQL 连接池与建表
│   ├── pools.py      # 存储池：校验、落盘路径解析、磁盘用量
│   ├── charts.py     # 服务端 SVG 环形图几何计算
│   ├── chunks.py     # 分片写入、续传状态、拼合与哈希
│   ├── auth.py       # 会话与权限
│   ├── security.py   # 密码哈希、CSRF、flash、字段清洗
│   └── uploads.py    # 整包 multipart 解析与落盘（无 JS 回退）
├── templates/        # Jinja2 页面
├── static/           # 样式与脚本（upload.js 负责分片续传）
├── deploy/
│   ├── install.sh              # 一键安装（原生部署，含全部依赖）
│   ├── update.sh               # 一键更新（自动识别部署方式、健康检查回滚）
│   ├── docker-install.sh       # 一键部署（Docker Compose）
│   ├── image-web.service       # systemd 单元
│   ├── image-web.env.example   # 配置模板
│   └── setup-db.sh             # PostgreSQL 幂等初始化
├── Dockerfile          # 应用镜像
├── docker-compose.yml  # web + PostgreSQL 编排
├── tests/
│   ├── e2e_check.py       # 接口端到端
│   ├── resume_check.py    # 断点续传专项
│   ├── limits_check.py    # 上传限制与边界
│   ├── browser_check.py   # 真实浏览器流程
│   ├── layout_check.py    # 布局结构与图表断言
│   ├── storage_check.py   # 存储池与仪表盘
│   └── ui_shots.py        # 页面截图导出
├── requirements.txt
└── run.sh
```

以下为不使用一键脚本时的手工步骤，便于理解安装过程或做定制。

## 附录 A：手工安装 PostgreSQL

```bash
sudo deploy/setup-db.sh
```

脚本幂等地创建角色 `imageweb`、数据库 `imageweb` 并授权，最后打印连接串。
默认口令 `imageweb_dev_pw`，**生产环境请修改**，并同步更新配置文件中的
`IMAGE_WEB_DATABASE_URL`。

建表由服务启动时自动完成（`CREATE TABLE IF NOT EXISTS`），无需手工执行 SQL。

## 附录 B：配置文件详解

服务读取 `/etc/image-web/image-web.env`（`KEY=VALUE`，一行一项，`#` 为注释）。
可用 `IMAGE_WEB_CONFIG` 指向其他路径。首次部署：

```bash
sudo mkdir -p /etc/image-web
sudo cp deploy/image-web.env.example /etc/image-web/image-web.env
sudo chmod 640 /etc/image-web/image-web.env
sudo editor /etc/image-web/image-web.env
```

**优先级：环境变量 > 配置文件 > 内置默认值。**

### 监听地址

```ini
IMAGE_WEB_HOST=0.0.0.0   # 0.0.0.0 = 所有网卡；127.0.0.1 = 仅本机
IMAGE_WEB_PORT=8000
```

修改后 `sudo systemctl restart image-web` 生效。

### 主要配置项

| 变量 | 默认值 | 说明 |
|---|---|---|
| `IMAGE_WEB_HOST` | `0.0.0.0` | 监听地址 |
| `IMAGE_WEB_PORT` | `8000` | 监听端口 |
| `IMAGE_WEB_WORKERS` | `1` | uvicorn worker 数（>1 时各自独立连接池） |
| `IMAGE_WEB_LOG_LEVEL` | `INFO` | DEBUG / INFO / WARNING / ERROR |
| `IMAGE_WEB_LOG_FILE` | 空 | 额外写入文件日志（10 MB × 5 轮转）；空则只进 journald |
| `IMAGE_WEB_DATABASE_URL` | `postgresql://imageweb:imageweb_dev_pw@127.0.0.1:5432/imageweb` | PostgreSQL 连接串 |
| `IMAGE_WEB_DB_POOL_MIN` / `MAX` | `1` / `10` | 连接池大小 |
| `IMAGE_WEB_DATA_DIR` | `<项目目录>/data` | 数据目录（上传文件、分片、密钥） |
| `IMAGE_WEB_MAX_UPLOAD_BYTES` | `21474836480`（20 GiB） | 单文件上限 |
| `IMAGE_WEB_MIN_FREE_BYTES` | `1073741824`（1 GiB） | 上传前要求的最小剩余空间 |
| `IMAGE_WEB_CHUNK_SIZE` | `8388608`（8 MiB） | 断点续传分片大小 |
| `IMAGE_WEB_UPLOAD_SESSION_TTL_HOURS` | `48` | 未完成上传会话保留时长 |
| `IMAGE_WEB_SECRET_KEY` | 自动生成并存入 `data/secret_key` | 会话签名密钥 |
| `IMAGE_WEB_SESSION_MAX_AGE` | `43200`（12 小时） | 会话有效期（秒） |
| `IMAGE_WEB_COOKIE_SECURE` | `false` | 仅 HTTPS 下发送 Cookie |
| `IMAGE_WEB_ALLOW_REGISTRATION` | `true` | 是否开放自助注册 |
| `IMAGE_WEB_DISPLAY_TZ` | `Asia/Shanghai` | 界面时间显示时区 |
| `IMAGE_WEB_PER_PAGE` | `20` | 列表每页条数 |
| `IMAGE_WEB_APP_NAME` / `APP_SUBTITLE` | 镜像托管平台 / 操作系统镜像上传与分发 | 站点标题 |

首次启动会自动创建管理员（仅当用户表为空）：

| 变量 | 默认值 |
|---|---|
| `IMAGE_WEB_ADMIN_EMAIL` | `admin@example.com` |
| `IMAGE_WEB_ADMIN_PASSWORD` | `ChangeMe123!` |
| `IMAGE_WEB_ADMIN_NAME` | `系统管理员` |
| `IMAGE_WEB_ADMIN_DEPARTMENT` | `信息中心` |

管理员首次登录会被强制改密，因此默认口令只在首次登录时使用，但仍建议部署前就改掉。

## 附录 C：systemd 手工托管

```bash
sudo cp deploy/image-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now image-web
sudo systemctl status image-web
```

单元要点：以 `imageweb` 用户运行、`ProtectSystem=full` 仅系统目录只读（数据目录与
自定义存储池可写）、`Restart=on-failure`、`KillSignal=SIGINT` 优雅退出。

> 存储池允许指向任意绝对路径，因此单元使用 `ProtectSystem=full`。若要收紧为
> `ProtectSystem=strict`，必须把每个存储池路径追加到 `ReadWritePaths`，否则建池时
> 写入探测会因只读文件系统（EROFS）失败。

常用操作：

```bash
sudo systemctl restart image-web     # 改配置后重启
sudo systemctl stop image-web
sudo systemctl disable image-web
```

### 日志

统一进 journald，`SyslogIdentifier=image-web`：

```bash
sudo journalctl -u image-web -f              # 实时跟随
sudo journalctl -u image-web -n 200          # 最近 200 行
sudo journalctl -u image-web --since today
sudo journalctl -u image-web -p warning      # 仅警告以上
```

启动时会打印一行配置来源，便于确认生效的配置文件与监听地址：

```
INFO [image_web] 配置来源：配置文件=/etc/image-web/image-web.env 监听=0.0.0.0:8000 workers=1
```

如需落盘文件日志，在配置中设置 `IMAGE_WEB_LOG_FILE=/var/log/image-web/app.log`
（目录需提前创建并授权给 `imageweb`），日志会按 10 MB × 5 轮转。

## 附录 D：存储池

镜像文件不必都堆在默认目录。后台「存储池设置」（`/admin/storage`）可以查看每个池的
实际存放路径、占用与所在磁盘剩余空间，并新增、改名、启用/停用、设为默认或删除。

- 首次启动会自动创建「默认存储池」，路径为 `IMAGE_WEB_DATA_DIR/uploads`，并接管历史镜像。
- 新建池要求**绝对路径**，不含 `..`，且不能是 `/`；目录不存在会自动 `mkdir -p`，
  随后写入探针验证可写性，失败会给出中文原因。
- 名称与路径均唯一；**存储路径创建后不可修改**（服务端忽略提交的路径，界面也不提供输入框），
  需要换位置时新建一个池并设为默认；有镜像的池不能删除；默认池不能删除或停用。
- 上传页可选择目标池（不选则用默认池）。分片仍写入 `data/chunks`，校验完成后才移动到
  目标池目录，跨设备时自动退化为复制 + 删除。
- 下载与删除按镜像所属池解析真实路径，历史记录（`pool_id` 为空）回退到默认池。

> systemd 单元默认使用 `ProtectSystem=full`，因此任意路径的池都可写。若收紧为
> `ProtectSystem=strict`，需把每个池路径加入 `ReadWritePaths` 并 `daemon-reload`，
> 否则建池会因只读文件系统失败。

## 附录 E：断点续传原理

前端把文件切成 `IMAGE_WEB_CHUNK_SIZE` 大小的分片，按下列协议与服务端交互：

| 方法 | 路径 | 作用 |
|---|---|---|
| `POST` | `/api/uploads/init` | 创建或复用上传会话，返回 `session_id`、分片数、已收到的分片 |
| `GET` | `/api/uploads/{sid}` | 查询已收到哪些分片（刷新页面后据此续传） |
| `PUT` | `/api/uploads/{sid}/chunk/{index}` | 上传单个分片 |
| `POST` | `/api/uploads/{sid}/complete` | 校验齐全后拼合并写入镜像记录 |
| `DELETE` | `/api/uploads/{sid}` | 取消并清理分片 |

- 所有写操作需带 `X-CSRF-Token` 头（取自上传页表单的 `csrf_token`）。
- 同一用户 + 文件名 + 总大小的 `uploading` 会话会被自动复用，因此刷新浏览器、断网、
  关闭标签页后重新选择同一文件即可从断点继续。
- 分片以 `.tmp` 写入后 `os.replace` 原子落盘，路径 `data/chunks/<session_id>/000000.part`。
- 拼合时流式读分片并同时计算 MD5 / SHA-256，**校验通过前不写入镜像记录**。
- 会话状态存于数据库 `upload_sessions` 表，超过 `UPLOAD_SESSION_TTL_HOURS` 的未完成会话
  在启动时清理。

## 附录 F：Docker 环境变量

`docker compose` 从项目根目录的 `.env` 读取以下变量（`deploy/docker-install.sh` 会自动生成）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `IMAGE_WEB_PORT` | `8000` | 宿主机映射端口 |
| `BASE_IMAGE` | `python:3.13-slim` | 应用镜像基础镜像；内网/受限网络可设为 `ce.imgcloud.qzz.io/library/python:3.13-slim` 等可达镜像源 |
| `DB_IMAGE` | `postgres:16-alpine` | 数据库镜像；内网/受限网络可设为 `ce.imgcloud.qzz.io/library/postgres:16-alpine` 等可达镜像源 |
| `POSTGRES_DB` / `POSTGRES_USER` | `imageweb` | 数据库名与角色 |
| `POSTGRES_PASSWORD` | 随机生成 | 数据库口令 |
| `IMAGE_WEB_SECRET_KEY` | 随机生成 | 会话签名密钥 |
| `IMAGE_WEB_ADMIN_EMAIL` | `admin@example.com` | 初始管理员邮箱 |
| `IMAGE_WEB_ADMIN_PASSWORD` | 随机生成 | 初始管理员口令（首次登录强制改密） |
| `IMAGE_WEB_MAX_UPLOAD_BYTES` | `21474836480` | 单文件上限 |
| `IMAGE_WEB_DISPLAY_TZ` | `Asia/Shanghai` | 界面时区 |
| `IMAGE_WEB_COOKIE_SECURE` | `false` | 启用 HTTPS 后设为 `true` |

容器内数据目录固定为 `/data`，已映射到项目目录下的 `./data`（应用数据）与
`./db-data`（PostgreSQL 数据），均为普通本地目录，直接拷贝即可迁移备份，
无需 `docker volume` 操作。

修改 `.env` 后执行 `docker compose -p image-web up -d` 使配置生效。

## 附录 G：反向代理（可选）

若前面挂 Nginx（此时建议 `IMAGE_WEB_HOST=127.0.0.1`）：

```nginx
server {
    listen 80;
    server_name images.corp.local;

    client_max_body_size 20g;
    proxy_request_buffering off;   # 关键：不要让 Nginx 缓冲整个请求
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

启用 HTTPS 后设置 `IMAGE_WEB_COOKIE_SECURE=true`。

## 附录 H：测试

```bash
.venv/bin/python tests/e2e_check.py       # 接口端到端与跨用户隔离：55 项
.venv/bin/python tests/resume_check.py    # 断点续传：40 项
.venv/bin/python tests/limits_check.py    # 上传限制与边界：16 项
.venv/bin/python tests/browser_check.py   # 真实浏览器全流程：20 项
.venv/bin/python tests/layout_check.py    # 布局结构、导航、11 列表头、下拉筛选多选与概览：127 项
.venv/bin/python tests/storage_check.py   # 存储池与仪表盘：43 项
.venv/bin/python tests/ui_shots.py        # 导出 16 张页面截图（桌面 + 移动端）
```

各脚本自行启动隔离实例与临时数据目录，并在独立的 PostgreSQL schema 中跑，互不影响，
也不会改动生产 `data/` 或 `public` schema。

## 附录 I：备份与恢复

```bash
# 数据库
pg_dump "$IMAGE_WEB_DATABASE_URL" -Fc -f "backup/imageweb-$(date +%F).dump"
# 文件（镜像与密钥）
rsync -a /opt/image-web/data/uploads/ backup/uploads/
```

数据库与 `data/uploads/` 必须同时备份，二者缺一会导致记录与文件不一致。
`data/chunks/` 是可丢弃的续传中间态，无需备份。
