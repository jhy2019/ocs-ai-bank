# Linux 服务器部署

两种方式，任选其一：

| 方式 | 适合 | 特点 |
| --- | --- | --- |
| systemd 一键脚本 | 有 root 的普通 VPS / 云服务器 | 最轻量，直接跑在宿主机，日志走 journald |
| Docker Compose | 已经用 Docker 的机器 | 环境隔离，升级/迁移方便 |

两者都只需要 `ocs_ai_bank.py` 这一个程序文件，管理页已经内置。

---

## 0. 前置条件

- Linux，带 systemd（Debian / Ubuntu / CentOS / Rocky 等）或 Docker
- Python 3.10+（脚本会检查；Debian/Ubuntu 还需 `python3-venv`）
- 能访问外网（首次 `pip install`）
- 可选：一个域名，用来配 HTTPS

内存 512MB、1 核就够；题库存在 SQLite 里，数据量不大。

---

## 1. 方式一：systemd 一键脚本（推荐）

### 从 GitHub 一条命令安装

```bash
curl -fsSL https://raw.githubusercontent.com/jhy2019/ocs-ai-bank/main/install.sh | sudo bash -s -- \
  --public-url https://bank.example.com
```

脚本会下载仓库压缩包到临时目录，再调用 `deploy/linux/install.sh`；`--port`、`--host`、`--dir` 等参数原样透传。

国内访问不了 GitHub 时，可以用 jsDelivr 镜像启动（下载失败会自动回退到镜像）：

```bash
curl -fsSL https://cdn.jsdelivr.net/gh/jhy2019/ocs-ai-bank@main/install.sh | sudo bash -s -- \
  --public-url https://bank.example.com
```

也可以指定镜像地址或本地包：

```bash
curl -fsSL https://raw.githubusercontent.com/jhy2019/ocs-ai-bank/main/install.sh | sudo bash -s -- \
  --tarball https://你的镜像/ocs-ai-bank-main.tar.gz \
  --public-url https://bank.example.com
```

### 本地安装（已有项目目录）

把整个项目传到服务器（`scp`、`git clone` 都行），然后：

```bash
cd /path/to/ocs-ai-bank
sudo bash deploy/linux/install.sh
```

常用参数：

```bash
sudo bash deploy/linux/install.sh \
  --public-url https://bank.example.com \
  --port 8000
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--dir` | `/opt/ocs-ai-bank` | 安装目录 |
| `--user` | `ocsbank` | 运行服务的系统用户 |
| `--host` | `0.0.0.0` | 监听地址；配 Nginx 时改 `127.0.0.1` |
| `--port` | `8000` | 端口 |
| `--public-url` | 空 | 对外地址，写进 `.env`，用于生成 OCS 配置 |

脚本会做这些事：

1. 检查 Python 版本，创建系统用户 `ocsbank`
2. 把 `ocs_ai_bank.py` 复制到 `/opt/ocs-ai-bank`
3. 建虚拟环境并安装 `fastapi / uvicorn / httpx`
4. 首次生成 `/opt/ocs-ai-bank/.env`，**自动生成随机 TOKEN**
5. 安装并启动 `ocs-ai-bank.service`

结束时终端会打印管理页地址和 TOKEN。

### 直接用 IP 访问

放行端口：

```bash
# Ubuntu / Debian
sudo ufw allow 8000/tcp
# CentOS / Rocky
sudo firewall-cmd --add-port=8000/tcp --permanent && sudo firewall-cmd --reload
```

然后打开 `http://服务器IP:8000/admin`。

### 配 Nginx + HTTPS（推荐公网使用）

```bash
sudo apt install -y nginx certbot python3-certbot-nginx

sudo cp deploy/linux/nginx.conf /etc/nginx/conf.d/ocs-ai-bank.conf
sudo sed -i 's/bank.example.com/你的域名/g' /etc/nginx/conf.d/ocs-ai-bank.conf
sudo nginx -t && sudo systemctl reload nginx

# 自动申请证书并改写成 443
sudo certbot --nginx -d 你的域名
```

然后把后端改成只监听本机，并设置对外地址：

```bash
sudo sed -i 's/--host 0.0.0.0/--host 127.0.0.1/' /etc/systemd/system/ocs-ai-bank.service
sudo sed -i 's|^PUBLIC_URL=.*|PUBLIC_URL=https://你的域名|' /opt/ocs-ai-bank/.env
sudo systemctl daemon-reload
sudo systemctl restart ocs-ai-bank
```

配好之后，管理页是 `https://你的域名/admin`，并回到页面「接入 OCS」重新复制配置（URL 会变成域名）。

---

## 2. 方式二：Docker Compose

```bash
cd deploy/docker
cp .env.example .env
sed -i "s/请替换成随机字符串/$(openssl rand -hex 16)/" .env
# 如用域名，再改 .env 里的 PUBLIC_URL 和 BIND_ADDR
docker compose up -d --build
docker compose logs -f
```

默认只绑定 `127.0.0.1:8000`（给本机 Nginx 反代）；要直接对外，把 `.env` 里 `BIND_ADDR` 改成 `0.0.0.0`。

- 数据目录：`deploy/docker/data/`，里面是 `bank.db` 和页面保存的 `.env`
- 升级：`git pull && docker compose up -d --build`
- 健康检查已内置（`/health`）

---

## 3. 配置 AI

打开管理页 →「AI 设置」→ 填接口地址、API Key、模型 →「保存并生效」。

也可以直接编辑配置文件：

- systemd 版：`/opt/ocs-ai-bank/.env`
- Docker 版：`deploy/docker/data/.env`

改完后在页面上点「重新读取 .env」，或重启服务。公网服务器建议把思考模式设为 `off`、`AI_MAX_TOKENS` 设为 `256`，省 token。

---

## 4. 接入 OCS

1. 管理页 →「接入 OCS」→「复制配置」。
2. OCS 悬浮窗 → 通用 → ⚙️ 全局设置 → 题库配置 → 粘贴 → 应用。
3. 在 OCS 脚本头部加域名白名单（否则请求会被拦）：

```js
// @connect bank.example.com
```

或者安装官方「全域名通用版本」，或把配置里的 `type` 改成 `fetch`（服务已开 CORS，`/ocs/config?mode=fetch`）。

TOKEN 通过 `X-Token` 请求头传递，不会出现在 URL 和 Nginx 访问日志里。

---

## 5. 安全清单

- **一定保留 TOKEN**（脚本自动生成）；不要把带 TOKEN 的配置截图外发。
- 公网只放行 80/443；`8000` 只给本机 Nginx，不要在防火墙里开放。
- 管理页是静态页面，但所有接口都要 TOKEN，泄露页面不等于泄露数据。
- 定期备份 `data/bank.db`。
- 服务器时间要准（HTTPS 证书校验依赖时间）。
- 如果只是自己用，尽量用「IP + 随机端口 + TOKEN」，不要挂公开域名。

---

## 6. 运维

```bash
# 状态 / 日志
systemctl status ocs-ai-bank
journalctl -u ocs-ai-bank -f

# 重启 / 停止
sudo systemctl restart ocs-ai-bank
sudo systemctl stop ocs-ai-bank

# 更新程序（复制新的 ocs_ai_bank.py 到 /opt/ocs-ai-bank 后）
sudo systemctl restart ocs-ai-bank

# 备份数据库（在线备份，不中断服务）
sqlite3 /opt/ocs-ai-bank/data/bank.db ".backup '/root/bank-$(date +%F).db'"

# 卸载
sudo systemctl disable --now ocs-ai-bank
sudo rm /etc/systemd/system/ocs-ai-bank.service
sudo systemctl daemon-reload
sudo rm -rf /opt/ocs-ai-bank
sudo userdel ocsbank
```

Docker 版对应命令：

```bash
docker compose logs -f
docker compose restart
docker compose down
```

---

## 7. 常见问题

| 现象 | 处理 |
| --- | --- |
| `install.sh` 提示缺少 venv | `apt install -y python3-venv` |
| 服务启动失败 | `journalctl -u ocs-ai-bank -n 100 --no-pager` 看报错 |
| 浏览器打不开管理页 | 防火墙/安全组没放行端口；或服务只监听了 127.0.0.1 |
| Nginx 502 | 后端没起来，或 `proxy_pass` 端口不对 |
| Nginx 413 | 图片题请求体太大，调大 `client_max_body_size`（默认 25m） |
| Nginx 504 | AI 太慢，调大 `proxy_read_timeout`，或把思考模式设为 `off` |
| OCS 请求被拦 | 域名没加到 `@connect`，见第 4 节 |
| `AI 鉴权失败（401）` | API Key 没填或填错，到「AI 设置」重填 |
| 页面能开但接口 401 | 管理页右上角「令牌」里填上 TOKEN |

---

## 8. 可调的环境变量

除 `.env.example` 里的常规项，还有两个部署相关的：

| 变量 | 说明 |
| --- | --- |
| `OCS_BANK_ENV` | `.env` 文件路径；默认脚本同目录，Docker 里是 `/app/data/.env` |
| `PUBLIC_URL` | 对外地址，反代/域名部署时必填，否则生成的 OCS 配置是内网地址 |
