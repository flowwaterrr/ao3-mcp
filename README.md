# ao3-reader-mcp

一个 [MCP](https://modelcontextprotocol.io) 服务：**在 AO3（Archive of Our Own）上搜同人、看标签、读正文。**

四件工具，一个出网口。不推荐、不排序「哪篇适合你」——把 AO3 有的东西如实取回来，
判断留给模型和读者。

| 工具 | 干什么 |
|---|---|
| `search_works` | 按关键词 / 标题 / 作者 / 圈子 / CP / 角色 / 标签 / 分级 / 完结 / 字数 / 排序搜，每页 20 条 |
| `find_tags` | 把模糊说法对到 AO3 的规范标签名（`tag` / `fandom` / `relationship` / `character`） |
| `get_work` | 看一篇的标签与数据（字数、章节、kudos、收藏、浏览、简介） |
| `get_work_text` | 读正文；长文按约 12,000 字切段，`part=2` 接着读 |

```
search_works(tags="Time Travel", fandom="Harry Potter - J. K. Rowling", complete_only=True, sort_by="kudos")
get_work(work_id="4701869")
get_work_text(work_id="4701869", part=1)
```

## 一条请求都不浪费

所有网络请求收在 `ao3.get()` 一处，同一个页面 10 分钟内只抓一次（进程内缓存）。
所以「搜到 → 看简介 → 读正文」这一串，对 AO3 只产生一次作品页请求 ——
既不给志愿者站点添麻烦，也不容易触发限流。

正文解析只用标准库 `html.parser`，不引 BeautifulSoup；正文判定是
「`div.userstuff` 且祖先里有 `div#chapters`」，**不是**「`div.chapter > div.userstuff`」——
单章作品没有 `div.chapter` 那一层，按「必须有 chapter」写会解析出 0 字，
而 0 字会被当成「这篇没正文」，于是明明能读却说读不到。作者的话（`div.notes` / `div.end`）
和 AO3 的 `Chapter Text` 标记都会被剔掉。

## 安装与运行

```bash
git clone <this-repo> && cd ao3-reader-mcp
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python server.py                # stdio（客户端自己拉起来）
python server.py --http 8765    # Streamable HTTP，端点 http://127.0.0.1:8765/mcp
PORT=10000 python server.py     # 云端注入端口时自动 bind 0.0.0.0
```

`curl_cffi` 是可选但强烈建议的：AO3 前面是 Cloudflare，普通 HTTP 客户端的 TLS 指纹
在机房出口上常被挡。装了就自动用，没装退回 `requests`。

接进客户端（stdio）：

```json
{
  "mcpServers": {
    "ao3": {
      "command": "python",
      "args": ["/absolute/path/to/ao3-reader-mcp/server.py"]
    }
  }
}
```

接进已有服务（同一个进程里挂载，没有额外部署、没有冷启动）：

```python
from fastapi import FastAPI
import server as ao3_reader

app = FastAPI(lifespan=ao3_reader.http_app().lifespan)
app.mount("/ao3", ao3_reader.http_app())
# 端点：/ao3/mcp
```

## 会失败的那些情况（照实说，不猜）

| 情况 | 表现 |
|---|---|
| AO3 限流（429/503，带 `Retry-After`） | `…要求等 120 秒（约 2 分钟）再试…`；这段时间内不再出网，换一篇也不出网 |
| AO3 限流（没给 `Retry-After`） | `…多半是限流或维护…只能隔几分钟再试…` |
| Cloudflare 挑战 / 出口被卡（403/418） | 同上，消息里带状态码 |
| 作品号 / 页面不存在 | `…没有这个页面（404）` |
| 链接不是作品页 | `…认不出这个作品…` |
| 页面结构变了 / 要登录 | `…页面抓到了但正文是空的…` |
| 搜索没有结果 | 提示放宽一两个条件，不编造结果 |

两次出网之间至少隔 `AO3_MIN_INTERVAL` 秒（默认 6）。AO3 源码里的阈值是 300 秒 300 次，
但社区实测要降到每 5.5 秒一个请求才跑得住 —— 不摊开，攒出来的就是 429。

抓取超时 15 秒 —— 多数 MCP 客户端在 20 秒左右放弃，服务端等得比客户端还久，
调用方只会看到一句没有信息量的「超时」。

> AO3 是志愿者在维护的站点。这个服务一次调用只抓一个页面，没有并发、没有轮询、没有批量抓取。
> 要批量请自己加限速。

## 部署到 Render

仓库根的 `render.yaml` 就是部署描述（免费档 web service）：面板里 New > Blueprint 选这个仓库，
或者用已有 web service：

```
Build:  pip install -r requirements.txt
Start:  python server.py --http $PORT
```

见到 `$PORT` 就会 bind `0.0.0.0`（否则 Render 外面连不进来）。免费档 15 分钟没请求会睡，
下一次调用多等 30~50 秒冷启动 —— 客户端超时设短了会误判成「服务挂了」。

## 免费档别睡，缓存才留得住

免费档 15 分钟没请求就休眠，进程一死，内存缓存全清（重新部署也一样清）。所以
「缓存」在这个部署形态下只有两种活法：

**一、让进程一直醒着。** 外部定时器每 10 分钟打一次 `/health`，实例就不进入休眠：

```bash
curl -s https://<你的服务>.onrender.com/health
# {"ok":true,"cached_pages":0,"cache_ttl_seconds":600,"uptime_seconds":4}
```

任何定时器都行（cron-job.org、UptimeRobot、GitHub Actions 的 `schedule`）。本仓库自带一个：
`.github/workflows/keepalive.yml`，每 10 分钟 GET 一次 `/health`；服务地址默认是
`ao3-reader-mcp.onrender.com`，换了就在仓库变量里设 `AO3_SERVICE_URL`。

免费档额度是 750 实例小时/月，24/7 约 730 小时 —— 够养一台，别开第二台。

**二、把缓存留久一点。** 默认 10 分钟、16 页就够「搜 → 看简介 → 读正文」这一串用。
要跨小时积累，就调两个环境变量：

| 变量 | 默认 | 常驻时建议 |
|---|---|---|
| `AO3_CACHE_TTL` | `600`（10 分钟） | `604800`（7 天） |
| `AO3_CACHE_PAGES` | `16` | `500` |

**说清楚它不是什么：** 缓存只保住「已经成功读过的页面」。AO3 在限流或者开着人机验证的时候，
缓存里没有的东西一样读不到 —— 它省的是重复请求，不是绕过封锁。落盘也不行：免费档的文件系统
随实例重置，要持久盘得升到付费档。

## 机房/云部署读不到 AO3：三条路，按成本排

AO3 没有公开 API，所有开源方案都是抓 HTML，差别只在「从哪个出口抓」。下面的判断来自
2026-11 实测：本机浏览器指纹 200，Render 机房 Timeout，GitHub Actions 机房 429。

**一、在自己电脑上跑（免费，最稳）**

服务端用 `curl_cffi` 加 Safari TLS 指纹（`ao3.py` 里写死了 `impersonate="safari"`），
chrome 指纹会被 Cloudflare 回 403 challenge。本机出口正常时直接能读，不用代理、不用登录。
同一出口每两次请求至少隔 6 秒（`AO3_MIN_INTERVAL`），AO3 给了 `Retry-After` 就按秒数等。

```
python server.py                # stdio，本地客户端
python server.py --http 8765    # HTTP，同一局域网
```

开源同类项目（ArturLys/ao3-mcp、FanFicFare）走的是同一条路：本机跑、指纹伪装、限速、
本地缓存。FanFicFare 另外支持让本机浏览器打开页面后从浏览器缓存读，Cloudflare 过了验证才抓——
这两种都要求浏览器在**你自己的机器上**，云主机上不成立。

**二、住宅代理（付费，机房唯一能稳定读的办法）**

机房 IP 会被当成机器人挡，跟指纹无关 —— 同一个 Safari 指纹在本机 200、在机房 429。
换成住宅出口就能过。本服务读 `AO3_PROXY`，填完整 URL（含账号密码）：

```
AO3_PROXY=http://user:pass@proxy-host:port
```

Render 里加同名环境变量；本地跑就 `export AO3_PROXY=...`。代理必须是住宅 IP 或移动出口，
机房代理无效。注意：正文会经过代理商，别拿它读不想外泄的内容。

**三、镜像站（免费，但机房多半跳回官方）**

第三方镜像（ao3-mirror.cc、aoya.moe、go3-cn.online 等）是反向代理，本机浏览器能用。
本服务可以把 BASE 指过去：

```
AO3_BASE=https://镜像域名
```

机房出口实测多数镜像会 307 跳回官方站然后撞 525，所以这条只对本地跑有效。镜像是第三方，
不要在上面登录 AO3 账号；它也可能滞后或改内容。官方恢复直连后把 `AO3_BASE` 删掉即可。

**缓存不是绕过上面任何一条的办法。** 它只保住已经读成功的页面：进程重启就清，AO3 不放行时
缓存里没有的东西一样读不到。它的作用是省重复请求，不是突破封锁。

## 把它接进你的 AI 客户端

**AI 客户端也在本机**（Claude Desktop / Cursor / Codex 等）→ stdio 管道，最省事，不联网、不用密码：

```json
{
  "mcpServers": {
    "ao3": {
      "command": "/绝对路径/.venv/bin/python",
      "args": ["/绝对路径/server.py"]
    }
  }
}
```

**AI 在云端**（Muse 这类只能访问公网 HTTPS 的）→ 本机起 HTTP，再用隧道开成公网地址：

```bash
AO3_TOKEN=你自己生成的随机串 python server.py --http 8765
cloudflared tunnel --url http://localhost:8765
```

把 `https://xxx.trycloudflare.com/mcp` 交给 AI 建 custom connector，Transport 选 Streamable HTTP，
认证头填 `Authorization: Bearer <同一个随机串>`。设了 `AO3_TOKEN` 才会校验：没带或带错一律 401，
`/health` 免密码放行（给定时器保温用）。不设 `AO3_TOKEN` 时不校验——本机回环口和已有部署不受影响。

隧道地址是公开的，所以密码必须设。stdio 是本机进程间通信，没有这个暴露面。

## 测试

```bash
pip install pytest
pytest -q
```

全部离线，一个字节都不打真的 AO3，分三层：

| 文件 | 拿什么验 |
|---|---|
| `tests/test_server.py` | 按 AO3 结构手写的页面：解析、参数拼装、切段 |
| `tests/test_mock_ao3.py` | 本机假 AO3：真实 HTTP → 解析 → 切段 → 工具返回整条链路，并证明缓存让第二次读不出网 |
| `tests/test_real_pages.py` | `tests/fixtures/` 里两个**真页面存档**（20 条结果的搜索页 + 一部 5 万字的作品页） |

真页面那一层不是凑数：第一版解析器在真页面上整块标签是空的（外层 `dl` 的 class 是
`work meta group` 而不是 `tags`；标签值是 `<dd class="rating tags">` 里一串 `<a class="tag">`），
手写夹具完全没暴露这个问题。存档来自 Wayback（2026-10 AO3 整站下线期间抓的），
AO3 回来后抓一份新的丢进 `tests/fixtures/` 就有了新的回归基线。

为什么不用真站点测：AO3 按出口 IP 限流，测试环境把 IP 打上去，封一次可能很久不解。

## 许可

MIT。不含任何第三方项目的代码；解析规则全部按 AO3 公开页面结构自己实现。
