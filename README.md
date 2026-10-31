# ao3-reader-mcp

一个最小的 [MCP](https://modelcontextprotocol.io) 服务：**读一篇 AO3（Archive of Our Own）同人文的正文。**

一件工具，不多做。给作品链接或作品号，拿回标题、作者和正文（长文自动分段，一次约 12,000 字，带续读提示）。

```
ao3_read(work="https://archiveofourown.org/works/4701869", part=1)
```

---

## 为什么只有一件工具

搜 AO3 的活儿（按标签、CP、圈子筛）各家做法差异很大，而且很容易做成「帮你挑文」的推荐器 ——
那已经不是「读」了。这里只做最硬的一件事：**给定一篇，把正文拿到模型手里**。
要搜就给链接，或者自己另外接一个搜索工具。

## 安装

```bash
git clone <this-repo> && cd ao3-reader-mcp
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

`curl_cffi` 是可选但强烈建议的：AO3 前面是 Cloudflare，普通 HTTP 客户端的 TLS 指纹
在云端出口上常被挡（实测 525/522）。装了就自动用它，没装会退回 `requests`。

## 跑

```bash
python server.py                # stdio
python server.py --http 8765    # Streamable HTTP，端点 http://127.0.0.1:8765/mcp
```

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
import server as ao3_mcp

app = FastAPI(lifespan=ao3_mcp.http_app().lifespan)
app.mount("/ao3", ao3_mcp.http_app())
# 端点：/ao3/mcp
```

## 它怎么读

- 一次抓整篇（`view_full_work=true`），正文按自然段切成约 12,000 字一段；`part=2` 接着读。
- 正文解析只用标准库 `html.parser`，不引 BeautifulSoup：
  正文判定是「`div.userstuff` 且祖先里有 `div#chapters`」，**不是**「`div.chapter > div.userstuff`」——
  单章作品没有 `div.chapter` 那一层，按「必须有 chapter」写会解析出 0 字，
  而 0 字会被当成「这篇没正文」，于是明明能读却说读不到。
- 作者的话（`div.notes` / `div.end`）和 AO3 的 `Chapter Text` 标记都会被剔掉。
- 同一篇文的正文在进程内缓存 10 分钟：读完第 1 段接着要第 2 段不必再抓一次。

## 会失败的那些情况（照实说，不猜）

| 情况 | 表现 |
|---|---|
| AO3 限流（HTTP 418/429） | `读不到：AO3 这会儿把请求挡了（HTTP 418…）` |
| 出口被 Cloudflare 卡（52x） | 同上，消息里带状态码 |
| 作品号不存在 | `读不到：AO3 上没有这个作品号（404）` |
| 链接不是作品页 | `读不到：认不出这个作品…` |
| 页面结构变了 / 要登录 | `读不到：页面抓到了但正文是空的…` |

抓取超时 15 秒 —— 多数 MCP 客户端在 20 秒左右放弃，服务端等得比客户端还久，
调用方只会看到一句没有信息量的「超时」。

> AO3 是志愿者在维护的站点。这个服务一次调用只抓一个页面，没有并发、没有轮询。
> 如果你要批量抓，请自己加限速（仓库里没有批量抓取功能）。

## 测试

```bash
pip install pytest
pytest -q
```

测试全是离线的：解析器跑的是 AO3 真实 DOM 结构的两种页面（多章 / 单章），
工具调用走 fastmcp 的内存传输，不出网。

## 部署到 Render

仓库根的 `render.yaml` 就是部署描述（免费档 web service）：

```bash
# 面板里 New > Blueprint，选这个仓库；或者用已有的 web service：
#   Build:  pip install -r requirements.txt
#   Start:  python server.py --http $PORT
```

见到 `$PORT` 就会 bind `0.0.0.0`（否则 Render 外面连不进来）。免费档 15 分钟没请求会睡，
下一次调用多等 30~50 秒冷启动 —— 客户端超时设短了会误判成「服务挂了」。

## 许可

私有仓库，保留所有权利（见 LICENSE）。不含任何第三方项目的代码。
