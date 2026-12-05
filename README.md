# OCS AI 题库（Python 后端）

给 [OCS 网课助手](https://docs.ocsjs.com/) 用的**自建题库服务**：本地题库优先命中，没命中再交给大模型作答，AI 答案自动写回题库，下次同一道题直接秒回。

接口按 OCS 的 [`AnswererWrapper`](https://docs.ocsjs.com/docs/other/api#AnswererWrapper) 规范实现，所以 OCS 那边只需要粘贴一段题库配置 JSON，不用改脚本。

和上级目录 `../OCS-AI题库配置` 的区别：

| | 纯前端 AI 配置（旧方案） | 本服务（新方案） |
| --- | --- | --- |
| API Key 位置 | 明文存在浏览器题库配置里 | 只在本机 `.env`，不进浏览器 |
| 题库 | 无，每次都问模型 | SQLite 本地题库，命中即返回 |
| 重复题目 | 每次都花 token | 首次 AI 回答后自动入库，之后免费 |
| 答案清洗 | 每个 handler 各写一遍 | 后端统一按题型规范化 |
| 数据 | 无日志 | 每次调用都有日志，可查「为什么没答上」 |
| 图片题 | 支持（视觉模型） | 支持（base64 透传给视觉模型） |

---

## 1. 工作流程

```
OCS 题库配置
   │  POST /ocs/search  {title, options, type, images}
   ▼
┌──────────────────────────────────────────────┐
│ 归一化题干 / 选项（去【单选题】、全角、题号…）  │
│        │                                      │
│        ├─ 精确命中 norm 键 ───────────────┐    │
│        ├─ 模糊匹配（bigram+编辑距离）─────┤    │
│        │        命中 → 直接返回答案       │    │
│        └─ 未命中 → 调 OpenAI 兼容接口     │    │
│                    │                      │    │
│                    ├─ 解析 + 按题型规范化  │    │
│                    └─ 自动写回题库（可选）  │    │
└──────────────────────────────────────────────┘
   │
   ▼
{code:1, answer:"A", results:[...]}  →  OCS handler 转成 [[题干, 答案]]
```

---

## 2. 目录结构

```
ocs-ai-bank/
├─ app/
│  ├─ main.py        FastAPI 入口 + 路由 + 内置管理页
│  ├─ config.py      .env / 环境变量
│  ├─ text.py        题干归一化、相似度、答案规范化
│  ├─ db.py          SQLite（题库 + 日志）
│  ├─ matcher.py     内存索引（精确 + 模糊匹配）
│  ├─ ai.py          OpenAI 兼容客户端 + 提示词 + 解析容错
│  ├─ service.py     搜题编排：题库 → AI → 入库
│  ├─ ocs.py         OCS 请求解析 / 响应 / 配置生成
│  └─ importer.py    题库导入（文本 / JSON）
├─ web/admin.html    管理页（原生 JS，无构建）
├─ ocs_ai_bank.py    单文件版（后端 + 管理页打包，可单独拷走）
├─ 启动.bat          双击运行单文件版
├─ build_single.py   由 app/ + web/ 重新生成单文件
├─ build/            单文件版的文件头、命令尾模板
├─ run.py            启动入口（包结构版）
├─ deploy/
│  ├─ README.md      Linux 部署说明（systemd / Docker / Nginx / 备份）
│  ├─ linux/         install.sh、systemd unit、Nginx 示例
│  └─ docker/        Dockerfile、docker-compose.yml
├─ requirements.txt
├─ .env.example
└─ ocs-config.json   静态示例（不含 TOKEN；实际用 /ocs/config 生成）
```

---

## 3. 快速开始

要求 Python 3.10+。

```powershell
cd E:\1\ai\ocs-ai-bank

python -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt

copy .env.example .env
# 打开 .env，至少填 AI_API_KEY（用本地 Ollama 则改 AI_BASE_URL 和 AI_MODEL）

python run.py
```

启动后打开 <http://127.0.0.1:8000/admin>。

> 不想手动改 `.env`：启动后在管理页 →「AI 设置」里填接口地址、Key、模型，点「保存并生效」即可，改动会写回 `.env` 并立即生效，不用重启；直接改 `.env` 的话，回到该页点「重新读取 .env」也行。

也可以直接用 uvicorn：

```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> 没有 AI Key 也能跑：本地题库 + 人工导入照常工作，只是未命中时不会兜底。

---

## 3.1 单文件版（只有一个 .py）

不想带整个目录的话，用 `ocs_ai_bank.py`：后端和管理页都在一个文件里，拷到任何地方都能跑。

```powershell
python ocs_ai_bank.py                # 默认 http://127.0.0.1:8000/admin
python ocs_ai_bank.py --port 9000    # 换端口
python ocs_ai_bank.py --no-browser   # 不自动打开浏览器
```

Windows 上直接双击 `启动.bat` 也行。

- 第一次运行会自动 `pip install fastapi uvicorn httpx`，需要联网；之后就不用管了。
- 启动后自动打开管理页；`.env` 和 `data/bank.db` 生成在脚本同目录，和包结构版共用。
- 单文件运行时优先读同目录的 `web/admin.html`，没有就用内置的那份，所以单独拷走也能正常显示页面。
- 改了 `app/` 或 `web/admin.html` 后，执行 `python build_single.py` 重新生成单文件（模板在 `build/`）。

---

## 3.2 Linux 服务器部署

从 GitHub 一条命令安装（推荐）：

```bash
curl -fsSL https://raw.githubusercontent.com/jhy2019/ocs-ai-bank/main/install.sh | sudo bash -s -- \
  --public-url https://你的域名
```

国内访问不了 `raw.githubusercontent.com` 时，用 jsDelivr 镜像：

```bash
curl -fsSL https://cdn.jsdelivr.net/gh/jhy2019/ocs-ai-bank@main/install.sh | sudo bash -s -- \
  --public-url https://你的域名
```

已经在服务器上放好项目目录时：

```bash
cd /path/to/ocs-ai-bank
sudo bash deploy/linux/install.sh --public-url https://你的域名
```

脚本会创建 `ocsbank` 用户、安装依赖、生成随机 TOKEN、注册 systemd 服务并启动。也可以改用 Docker：

```bash
cd deploy/docker
cp .env.example .env
docker compose up -d --build
```

HTTPS（Nginx + certbot）、防火墙、日志、备份、更新和常见问题，见 [deploy/README.md](deploy/README.md)。

---

## 4. 配置 `.env`

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | 监听地址。局域网设备要用就改 `0.0.0.0` |
| `PUBLIC_URL` | 空 | 生成 OCS 配置时用的地址，留空自动取请求地址 |
| `TOKEN` | 空 | 访问令牌。设置后接口要带 `X-Token`（也兼容 `?token=`），管理页会自动带上 |
| `DB_PATH` | `data/bank.db` | SQLite 路径 |
| `OCS_BANK_ENV` | 空 | 覆盖 `.env` 路径（Docker 部署用 `/app/data/.env`） |
| `MATCH_THRESHOLD` | `0.87` | 本地命中阈值，越大越严格 |
| `CANDIDATE_THRESHOLD` | `0.55` | 候选最低分 |
| `MAX_CANDIDATES` | `3` | 每次最多返回几个候选给 OCS |
| `AUTO_SAVE_AI` | `true` | AI 答案自动入库 |
| `AI_ENABLED` | `auto` | `auto` / `true` / `false` |
| `AI_BASE_URL` | `https://api.deepseek.com` | OpenAI 兼容接口根地址 |
| `AI_API_KEY` | 空 | Key；本地 Ollama 可留空 |
| `AI_MODEL` | `deepseek-chat` | 模型名 |
| `AI_TIMEOUT` | `30` | 单次超时（秒） |
| `AI_CONCURRENCY` | `4` | 并发上限，防 429 |
| `AI_RETRIES` | `1` | 超时 / 5xx / 429 重试次数 |
| `AI_JSON_MODE` | `false` | 接口支持 `response_format=json_object` 再开 |
| `AI_THINKING` | `auto` | 思考控制：`auto` / `off` / `low` / `medium` / `high` |
| `AI_EXTRA_BODY` | 空 | 额外请求参数（JSON），原样合并进请求体 |
| `AI_VISION` | `false` | 图片题是否把 base64 发给模型 |

常见 AI 接口：

| 服务 | `AI_BASE_URL` | `AI_MODEL` |
| --- | --- | --- |
| DeepSeek | `https://api.deepseek.com` | `deepseek-chat` |
| 百炼（国内） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` / `qwen-vl-max` |
| 百炼（国际） | `https://dashscope-intl.aliyuncs.com/compatible-mode/v1` | 同上 |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 硅基流动 | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-72B-Instruct` |
| 智谱 | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` |
| Ollama | `http://127.0.0.1:11434/v1` | `qwen2.5:7b` |

图片题必须用视觉模型（`qwen-vl-max`、`gpt-4o` 等），纯文本模型把 `AI_VISION` 设成 `false`。

**省 token 的几招：**

1. `AI_THINKING=off`：关闭思考。对 Qwen3（百炼）、OpenRouter、GPT-5 等有效；DeepSeek 的 `deepseek-chat` 本身不思考，`deepseek-reasoner` 没有关闭开关（想省钱就换 `deepseek-chat`）。
2. `AI_MAX_TOKENS=256`：答案只有一个 JSON，256 足够，上限越低越省。
3. 管理页「AI 设置」里也能改这两项，保存即生效，不用重启。
4. 命中本地题库完全不花钱；`AUTO_SAVE_AI=true` 会把 AI 答案自动入库，重复的题不再调用。
5. 接口不认识思考参数时会返回 400，程序会自动去掉这些参数重试一次，并在本次运行中记住不再发送，不会把答题卡死。

---

## 5. 接入 OCS

1. 打开管理页 → **接入 OCS** 标签 → 点「复制配置」。
2. OCS 悬浮窗 → **通用** → **⚙️ 全局设置** → **题库配置** → 粘贴 → 应用。
3. 刷新网课页面，用 **通用 → 🌐 在线搜题** 测试。

生成的配置长这样（`/ocs/config` 自动生成；设了 TOKEN 时会写进 `X-Token` 请求头）：

```json
[
  {
    "name": "AI题库-本地服务",
    "homepage": "http://127.0.0.1:8000/admin",
    "url": "http://127.0.0.1:8000/ocs/search",
    "method": "post",
    "type": "GM_xmlhttpRequest",
    "contentType": "json",
    "responseType": "json",
    "headers": { "Content-Type": "application/json" },
    "data": {
      "title": "${title}",
      "options": "${options}",
      "type": "${type}",
      "images": { "handler": "return (env) => env.images || [];" }
    },
    "handler": "return (res) => { ... }"
  }
]
```

> 设了 `TOKEN` 时，`headers` 会自动多一个 `"X-Token": "..."`，URL 里不带令牌，避免进访问日志。

关于 `@connect`：

- `127.0.0.1` / `localhost` 在 OCS 5.4 脚本的 `@connect` 白名单里，本机直接可用。
- 公网/域名部署时，把域名加到脚本头部，例如 `// @connect bank.example.com`。
- 换端口不影响；换**局域网 IP** 则要在脚本头部加 `// @connect 192.168.x.x`，或装官方「全域名通用版本」，或把配置里的 `type` 改成 `fetch`（本服务已开 CORS，`/ocs/config?mode=fetch` 可直接拿到该版本）。

`handler` 做的事：把 `{code, answer, results}` 转成 OCS 认识的 `[题干, 答案, {ai:true}]` 或二维数组；`code=0` 时如果后端给了提示信息就展示，没给就静默跳过。

---

## 6. 导入题库

管理页「导入题库」支持三种格式，自动识别：

**① 每行一条（最常见）**

```
1+2 等于几？----B
中华人民共和国的首都是？----北京
水在标准大气压下的沸点是多少？----100℃
```

第三列可以放选项（Tab 或 `----` 分隔），选项用换行不方便时可改用 JSON：

```
下列哪个是质数？----C----A. 4
B. 6
C. 7
D. 9
```

**② JSON 数组**

```json
[
  { "question": "下列哪个是质数？", "answer": "C", "options": "A. 4\nB. 6\nC. 7\nD. 9", "type": "single" },
  { "question": "地球是圆的。", "answer": "对", "type": "judgement" }
]
```

**③ JSON 二维数组**

```json
[["1+2 等于几？", "B"], ["中国的首都？", "北京"]]
```

`type` 可填 `single` / `multiple` / `judgement` / `completion`，也可以不填，后端按选项自动判断。

重复题目按「归一化题干 + 选项签名」判重，已存在则更新答案；手工 / 导入的答案不会被 AI 答案覆盖。

---

## 7. 匹配与答案规则

**归一化**（只用于匹配，不改原题）：

- 全角转半角、去掉空格标点；
- 去掉 `【单选题】`、`（5分）`、题号 `1.`；
- 去掉 HTML 标签、base64 图片、`[图片1]` 标记；
- 英文统一小写。

**打分**：

```
题干相似度 = 0.55 × bigram Dice + 0.45 × 编辑距离相似度
最终得分  = 0.72 × 题干相似度 + 0.28 × 选项相似度（两边都有选项时）
```

只有题干没有选项的条目（例如用「题目----答案」导入的）按题干单独打分。**导入时带上选项能显著减少「题干相同、选项不同」的误匹配**。题干是包含关系（短句 ≥6 字且出现在长句里）时给 0.78~0.98 保底分。

**答案规范化**（保证 OCS 能匹配上）：

| 题型 | 输出 | 例子 |
| --- | --- | --- |
| 单选 | 选项字母 | `A` |
| 多选 | 字母用 `#` 连接（OCS 默认分隔符） | `A#C` |
| 判断 | 选项原文；没有选项时 `对` / `错` | `正确` / `对` |
| 填空 | 原文，多空 `|` 分隔 | `北京|上海` |
| 其他 | 原文 | — |

AI 如果回了选项原文（如「北京」）、`A. 北京`、`A, C`、`答案：A`、代码块 JSON 等，都会被清洗成上面的格式。

**图片题**：图片不进题库文本匹配，而是以 `题干 + 图片指纹` 作为缓存键；同图同题第二次直接命中，不会重复花钱。未开启 `AI_VISION` 时，图片题的 AI 答案不会写入题库，避免缓存「没看到图」的猜测。

---

## 8. 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST/GET | `/ocs/search` | OCS 适配接口（题库配置用这个） |
| GET | `/ocs/config` | 生成 OCS 配置 JSON，`?mode=fetch` 用 fetch 版 |
| POST/GET | `/api/search` | 调试搜题，返回候选、分数、AI 原始输出 |
| GET | `/api/stats` | 统计 |
| GET | `/api/questions` | 分页列表，`?page=1&page_size=20&q=关键字` |
| POST | `/api/questions` | 新增/更新单题 |
| POST | `/api/questions/import` | 导入（body 为文本或 `{text}` / `{items}`） |
| GET | `/api/questions/export` | 导出全部 |
| DELETE | `/api/questions/{id}` | 删除 |
| POST | `/api/questions/purge-ai` | 清空 AI 生成的题 |
| GET | `/api/logs?limit=100` | 最近调用日志 |
| POST | `/api/logs/clear` | 清空日志 |
| POST | `/api/ai/ping` | 测试 AI 连通性 |
| GET | `/api/settings/ai` | 读取 AI 配置（Key 只返回掩码） |
| POST | `/api/settings/ai` | 保存 AI 配置到 `.env` 并立即生效 |
| POST | `/api/settings/reload` | 重新读取 `.env` 里的 AI 配置 |
| GET | `/health` | 健康检查 |

设置 `TOKEN` 后，除 `/health`、`/admin` 外都要带 `X-Token: <token>` 或 `?token=<token>`。

---

## 9. 常见问题

| 现象 | 处理 |
| --- | --- |
| 网页里改了配置、刷新没反应 | 浏览器刷新不会重读 `.env`：到「AI 设置」点「保存并生效」或「重新读取 .env」；直接改 `.env` 则必须重启 `python run.py` |
| 双击 `启动.bat` 一闪而过 | 说明启动报错了：打开命令行，`cd` 到目录后执行 `python ocs_ai_bank.py` 看具体报错 |
| 单文件版提示缺少模块 | 第一次运行需要联网自动装依赖；没网就手动执行 `pip install fastapi uvicorn httpx` |
| AI 太慢 / 太贵 | 「AI 设置」里把思考模式改成 `off`，最大输出 tokens 调到 `256`；或换更便宜的模型 |
| 开了关闭思考但没效果 | 该接口不支持思考参数（如 DeepSeek），会自动退回默认；换支持 `enable_thinking` / `reasoning_effort` 的接口，或用 `AI_EXTRA_BODY` 传自定义参数 |
| OCS 显示「题库请求超时」 | 模型太慢，调大 OCS 搜题上限（默认 120s）或换更快的模型 |
| OCS 一直转圈 / 请求被拦 | 域名不在 `@connect` 白名单，见第 5 节 |
| `AI 鉴权失败（401）` | `AI_API_KEY` 没填或填错 |
| `AI 接口不存在（404）` | `AI_BASE_URL` 少了 `/v1` 或多了 `/chat/completions`；`AI_MODEL` 写错 |
| `AI 触发限流（429）` | 调小 `AI_CONCURRENCY`，或把 OCS 答题线程降到 1 |
| AI 返回内容为空 | 模型名不对，或接口不是 OpenAI 兼容格式 |
| 总答错同一道题 | 该题已在题库里但答案是错的（AI 不会覆盖已有答案）；在管理页搜出来删掉再搜一次 |
| 图片题报错 | 纯文本模型不支持图片，`AI_VISION=false` 或换视觉模型 |
| 局域网设备用不了 | `HOST=0.0.0.0`、`PUBLIC_URL` 填本机 IP，并处理 `@connect` |
| 端口被占用 | 改 `PORT`，同时重新生成 OCS 配置 |
| 想清空 AI 错误答案 | 题库管理 → 清空 AI 缓存 |

---

## 10. 安全与免责

- `.env` 里有 API Key，别提交、别外发；`.gitignore` 已排除。
- 默认只监听 `127.0.0.1`。要暴露到局域网/公网，请设置 `TOKEN`，并注意这台机器上的题库和日志会被访问到。
- AI 生成答案不保证 100% 正确，重要考试/作业请自己核对。
- 本项目只做题目匹配与转发，不上传账号信息；图片仅在开启图片解析时发给 AI。
