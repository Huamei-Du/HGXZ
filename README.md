# 🍊 HGXZ - 黄果下载

自动下载黄果短剧视频到指定目录，带 WebUI 管理界面。

支持增量同步、失败重试、已有视频扫描识别，SQLite 记录下载状态。生成 Emby / Jellyfin 兼容的目录结构与 NFO 元数据。

---

## 功能特点

- **自动发现与下载** — 遍历分类页面，自动发现新专辑并下载全部剧集
- **HLS 逐段下载** — 独立短连接分段下载+自动重试，避免 CDN 长连接断流；支持 AES-128 流解密
- **浏览器级指纹伪装** — 请求走真实 Chrome 的 TLS 指纹 + HTTP/2 + 完整浏览器请求头 + 全站 Cookie 会话，不再被 CDN 按“非浏览器流量”拦截（详见下方「请求伪装说明」）
- **增量同步** — 已下载完成的自动跳过，失败集进入冷却期后定时重试
- **Emby 兼容** — 自动创建 `tvshow.nfo`、`episodedetails.nfo` 和 `poster.jpg`，智能跳过无变化重写
- **多域名故障切换** — 主站异常时自动无缝切换备用域名，恢复后自动切回
- **WebUI 管理** — 仪表盘统计、分类进度、专辑列表（含封面）、剧集明细、实时日志（WebSocket 流式推送）、运行参数查看
- **Unraid 专属支持** — 提供现成的 Unraid Docker 图形化安装模板

---

## 请求伪装说明（本修改版新增）

原版抓分片时用的是 `urllib` + 两个头（`User-Agent: Mozilla/5.0`、`Referer`），在 CDN/WAF 看来处处是破绽，常见表现是分片请求 403、下到一半断流、播放地址返回空。

现在全部 HTTP 请求（分类页、详情页、接口、m3u8、TS 分片、封面）统一走 `HGXZ/browser.py` 的浏览器会话：

| 层次 | 原版 | 现在 |
|------|------|------|
| TLS 指纹（JA3/JA4） | Python OpenSSL 默认指纹 | 真实 Chrome 指纹（curl_cffi impersonate） |
| HTTP 协议 | HTTP/1.1 | HTTP/2 |
| User-Agent | `Mozilla/5.0`（爬虫经典签名） | 完整 Chrome UA，与 `sec-ch-ua` 版本严格一致 |
| 请求头 | 仅 UA + Referer | `Accept` / `Accept-Language` / `sec-ch-ua*` / `sec-fetch-*` / `Accept-Encoding` 全套，按 Chrome 实际顺序发送 |
| 分片请求的 `Referer` | 站点根路径 | 播放页地址（和 hls.js 行为一致） |
| Cookie | 每个请求独立、无状态 | 全站共享 Cookie 罐，站点与 CDN 连续会话 |
| 被拦处理 | 直接失败 | 丢弃会话 → 重开首页/播放页取 Cookie → 重试 |

有个反直觉的点：**分片请求不能带 `Sec-Fetch-User: ?1` / `Upgrade-Insecure-Requests` 这类只有导航请求才有的头**——多带比少带更容易被识别，所以底层默认头被关掉、改由程序完整组装。

`curl_cffi` 缺失时会自动降级为“请求头完备 + 带 Cookie 罐”的 urllib 模式（能过只看请求头的风控，过不了 TLS 指纹检测），日志里有明确提示。

验证指纹（本地执行即可）：

```bash
python -c "
from HGXZ.browser import BrowserSession
import json
s = BrowserSession()
d = json.loads(s.fetch('https://tls.peet.ws/api/all', referer='https://tls.peet.ws/', kind='document'))
print(d['http_version'], d['tls']['ja4'])"
```

输出形如 `h2 t13d1516h2_8daaf6152771_d8a2da3f94cd`，即 Chrome 的 JA4 指纹。

---

## 新站接口说明（1.3.0 起）

2026-12 站点整体换成新站 **`huangguo.com`**（Next.js 前台 + JSON 接口），旧站
`huangguoai.com` 已下线/被 CloudFront 按地区拦截（大陆出口返回 403
`Request blocked`）。旧版的分类页 HTML 解析和 `edge.py` 加密通道对 新站
完全失效，1.3.0 已按新站重写：

| 环节 | 新站做法 |
|------|----------|
| 分类 | 分类就是标签，`site.categories[].path` 写成 `/tags/<slug>`（如 `/tags/aimj`），也接受直接写 slug 或 24 位标签 id。站点会改 slug（如 AI漫剧 `aimanjud` → `aimj`）；旧 slug 失效时，1.4.0 起会按配置里的 `name` 在标签列表里自动匹配并打警告日志 |
| 接口域 | 在单独的 CloudFront 主机上（`site.api_base`，默认 `https://dqsibjrdsxx5r.cloudfront.net`），前缀 `/api/app/officialWebsite` |
| 列表 | `GET /tag/<slug>` 拿标签 id → `GET /video/list?type=4&id=<tagId>&pageNumber=N&pageSize=20`，按 `hasNext` 自动翻页 |
| 详情 | `GET /video/<24位id 或 seoSlug>`，标题、简介、标签、集数、封面都在 JSON 里 |
| 响应加密 | 接口 `data` 是 base64 密文（`hash: true`），按站点前端同一套方案解密：静态串 + 12 字节盐 → 分层 SHA-256 派生 AES-256 key/iv → AES-CBC/PKCS7（`HGXZ/site.py` 的 `decrypt_payload`） |
| 播放 | `{api_base}/officialWebsite/video/<videoId>/m3u8/<episode.url>`，无需登录，也不带 Referer 也能取；清单是标准 AES-128 HLS，`#EXT-X-KEY` 指向 `api_base` 下的 `/api/app/vid/sec`，分片在独立 CDN 上，走原有的分片下载+解密链路 |
| 封面 | `https://zzzznnn.lkkwip.cn/` + 详情里的 `cover` 相对路径（`site.image_base`） |
| 作品 ID | **24 位十六进制字符串**（如 `6b26357f8fb0f23b1207a3ca`），不再是数字 |

几个和新站相关的注意点：

- **接口返回的是单集视频，下载器按剧名重新归组（1.3.1）**：新站没有“一部剧一个
  专辑”的接口，每条视频就是某一集，标题形如「剧名 第X集 简介…」「剧名 EPX …」
  「剧名 第一集 …」。程序会从标题拆出剧名与集号，把同一部剧的多条视频合并进
  同一个目录（`剧名 [huangguo-s<12位hash>]` → `Season 01/剧名.S01E04.mp4`）：
  - 集号认 `EPn`、`第n集`（含中文数字）、`上/中/下集`、`更新至n集`，也认
    「前三集/第一集」这类写法；没标集号的条目按发布顺序补空号；
  - 同一集号重复上传只保留最新的一条（如「第四集 高清版」），预告片在有正片时
    不占集号；
  - 剧名取集号标记之前的标题前缀，前缀太长（简介混在前面）或只写了「首集」时
    取标题第一段作剧名。
- **旧目录自动接管 + 1.3.0 单集目录自动合并**：首次同步时会按剧名接管旧站
  （数字 ID）留下的 `剧名 [huangguo-旧ID]` 目录并改挂到剧集 ID；1.3.0 短暂
  按「整条标题 [huangguo-视频ID]」建的 8 个单集目录，会在同步到对应剧集时把
  视频文件移进新剧集目录（重命名为 `S01EXX`），并清掉旧元数据壳和旧状态行，
  不用重新下载，也不会在 Emby 里留两份。状态库若还是旧数字主键表，启动时自动
  迁成 TEXT。
- **官网只开放部分集数**：详情 `episodes` 数组里一般只有一集（其余要 App），
  下载器只下每条视频官网开放的那一集，不会去试未开放集、也不会每轮记失败；
  `totalEpisode` 是 App 内总集数，不代表官网能下到。同一部剧不同集的视频分别
  发布，程序按上面规则合并，所以能下到官网放出的那些集（如「胡太太」系列 4 集）。
  官网对多数剧**只上架一集**（常常是最新一集），这些剧下载器也只能拿到这一集，
  目录里只有 `S01E08.mp4` 之类是站点本身没放其它集，不是漏下。1.5.0 起会把
  分散在不同分类标签下的同剧集合并（见下），并再用站点搜索接口补一遍分类里
  没有列出的旧集。
- **标题去 SEO 尾巴**：新站标题带「黄果短剧免费在线观看」「线上看」之类后缀，
  做目录/文件名前会自动清掉。
- **旧媒体库自动复用**：首次用新 ID 同步时，会按净标题在媒体库里找旧站建的
  `剧名 [huangguo-旧ID]` 目录，命中就接管并改挂到新 ID（状态库同步迁移），
  不会在 Emby 里躺两份。状态库若还是旧的数字主键表，启动时会自动整表迁成
  TEXT 主键，不用手动删库。
- **按新分类重建本地媒体库（1.4.0）**：改了分类（比如从旧站两个库改成
  `AI漫剧` / `黄果短剧`）之后，点 WebUI 顶部 **🗂 重建分类**，或执行
  `python -m HGXZ.cli --config /config/config.json --reorganize`，会把媒体
  根下所有 `[huangguo-*]` 剧集目录按当前分类重新归纳：
  - 先按配置顺序拉全部分类；**任一分分类拉取失败就整体中止**，不会把剧集挪错；
  - 用 剧集 ID / 视频 ID / 剧名 匹配当前站点的剧集，把目录移进该分类
    `library` 指定的媒体库目录；
  - 同一部剧的多个旧目录（旧站数字 ID 目录、1.3.0 单集目录、新目录）合并成
    一个，视频统一改名 `剧名.S01EXX`，旧目录清空后删除，状态库按实际文件重建；
  - 匹配不到当前任何分类的目录（站点已下架的老剧等）**保持原位不动**，日志
    里以 `reorganize: N 个目录不在当前配置的分类里` 列出；
  - 加 `--dry-run`（或 WebUI 的 `/api/reorganize?dry_run=true`）只打印计划，
    不移动文件也不改状态库。重复执行是幂等的；目标已存在同名集文件时保留两份、
    不覆盖，并在日志里警告。
- **容器里跑子命令不再被误当 daemon（1.4.1）**：镜像带 `ENV DAEMON=true`，
  1.4.0 及之前 `docker exec HGXZ python -m HGXZ.cli --reorganize`（或
  `docker run … --reorganize --dry-run`）会被这个默认值拖进 daemon 模式，等于
  又起一个常驻实例并触发整轮同步；1.4.1 起只要命令行给出 `--reorganize` /
  `--scan-existing` / `--rebuild-covers` / `--only-id` 等子命令就按子命令执行，
  只有不带任何动作参数时才由 `DAEMON=true` 进入常驻模式。
- **跨分类合并同剧 + 搜索补集（1.5.0）**：之前每个分类各自归组再按剧集 ID
  去重，同一部剧的集分散在不同标签下时会整组丢掉后面的集（例如「媳妇帮我追
  老师」EP7 只在黄果原创、EP8 只在黄果短剧，结果目录里只剩 E08）。1.5.0 起
  先按配置顺序把全部分类的视频按视频 ID 去重，再统一按剧名归组（整部剧归入
  组内视频所属分类中最靠前的那个）；分组后再对每部剧用站点搜索接口
  （`/search?keyword=剧名`）查一遍，把不在任何已配置分类里但还能搜到的同剧
  旧集补进来（只收剧名 hash 完全相同的条目）。搜索补集默认开启，可在 config
  里写 `"site": { "search_fill": false }` 关闭。
- **地区限制**：新旧域名的前台都在 CloudFront 后面，大陆出口（包括走国内代理
  节点）返回 403 `Request blocked`。需要在代理上选**海外节点**（韩国/日本/
  新加坡/美国等），或在能直连海外的时间段跑。
- 新站 `edge.py` 已不参与任何流程（旧站协议，保留文件仅作参考）。

---

## 目录与路径规划

| 用途 | 容器内路径 | Unraid 宿主机路径 | 说明 |
|------|------------|-------------------|------|
| **配置文件** | `/config` | `/mnt/user/appdata/HGXZ/config` | 存放 `config.json` |
| **状态库** | `/data` | `/mnt/user/appdata/HGXZ/data` | 存放 SQLite 状态数据库 `state.sqlite3` |
| **运行日志** | `/logs` | `/mnt/user/appdata/HGXZ/logs` | 存放每日轮转日志 `hgxz.log` |
| **视频媒体库** | `/media` | `/mnt/user/QTZL/黄果` | 下载好的短剧视频与 NFO 元数据 |

---

## 一、Docker 镜像信息

- **镜像地址**：`ghcr.io/huamei-du/hgxz:latest`
- **平台架构**：`linux/amd64`
- **镜像可见性**：**公开（public）**，无需登录即可直接拉取：

  ```bash
  docker pull ghcr.io/huamei-du/hgxz:latest
  ```

---

## 二、Unraid 图形化配置部署指南

### 第一步：准备配置文件目录

在 Unraid 终端中执行以下命令，快速创建目录并将模板配置文件就位：

```bash
mkdir -p /mnt/user/appdata/HGXZ/config /mnt/user/appdata/HGXZ/data /mnt/user/appdata/HGXZ/logs /mnt/user/QTZL/黄果
```

将项目中的 `config.example.json` 复制到 `/mnt/user/appdata/HGXZ/config/config.json`：

```bash
curl -sSL https://raw.githubusercontent.com/Huamei-Du/HGXZ/main/config.example.json -o /mnt/user/appdata/HGXZ/config/config.json
```

> 也可以通过 SMB 共享或 Unraid 文件管理器直接在 `/mnt/user/appdata/HGXZ/config/` 下创建并编辑 `config.json`。

---

### 第二步：添加 Unraid 容器模板

1. 在 Unraid 终端中，将本项目的模板文件下载到 Unraid 用户模板目录：
   ```bash
   curl -sSL https://raw.githubusercontent.com/Huamei-Du/HGXZ/main/unraid/hgxz.xml -o /boot/config/plugins/dockerMan/templates-user/my-hgxz.xml
   ```
2. 进入 Unraid 网页端 **【Docker】** → 点击底部的 **【添加容器】（Add Container）**。
3. 在 **【模板】（Template）** 下拉菜单中选择 **`HGXZ`**（系统会自动填充所有配置项）。
4. 确认各项参数设置无误：

| 设置项 | 字段名 | 填写内容 | 说明 |
|--------|--------|----------|------|
| **名称** | Name | `HGXZ` | 容器名称 |
| **存储库** | Repository | `ghcr.io/huamei-du/hgxz:latest` | 镜像地址（公开，无需登录） |
| **WebUI 端口** | Port: 8099 | `8099` | Web 界面访问端口，可按需修改 |
| **配置文件目录** | Path: /config | `/mnt/user/appdata/HGXZ/config` | 存放 config.json |
| **状态库目录** | Path: /data | `/mnt/user/appdata/HGXZ/data` | SQLite 数据库文件 |
| **日志目录** | Path: /logs | `/mnt/user/appdata/HGXZ/logs` | 运行日志 |
| **媒体目录** | Path: /media | `/mnt/user/QTZL/黄果` | 视频下载保存目录 |
| **时区** | Variable: TZ | `Asia/Shanghai` | 确保定时时间准确 |
| **每日同步时间** | Variable: SCHEDULE | `03:30` | 每天自动同步时间（HH:MM 格式，默认凌晨 03:30） |
| **文件权限掩码** | Variable: UMASK | `000` | 赋予生成文件完全读写权限，避免 Unraid SMB 权限问题 |
| **运行参数** | Post Arguments | `--daemon` | 常驻后台运行 |

> 🌐 **关于网络代理配置（必读）：**
> 新站前台和接口都在 CloudFront 后面，**大陆出口会被拦截（403 Request blocked）**，必须通过**海外节点**代理访问，点击界面下方的 **【显示更多设置...】（Show more settings...）**：
> - `HTTP_PROXY` / `HTTPS_PROXY`：填入你的局域网 HTTP 代理地址（例如 `http://192.168.2.6:10086`，注意填真实局域网 IP，不可填 `127.0.0.1`），并确认代理的出口节点是韩国/日本/新加坡/美国等海外地区。
> - `NO_PROXY`：保持默认的 `127.0.0.1,localhost`。**切勿**将 `huangguo.com` 及 `dqsibjrdsxx5r.cloudfront.net` 加入直连白名单，否则会导致接口超时/403。

5. 确认无误后，点击最下方的 **【应用】（Apply）** 按钮。Unraid 将自动拉取镜像并启动容器。

---

### 第三步：访问与验证

1. 启动完成后，在 **【Docker】** 页面找到 `HGXZ` 容器，点击图标选择 **【查看日志】（Logs）**，确认看到 WebUI 启动日志。
2. 点击容器图标选择 **【WebUI】**，或直接在浏览器访问：
   ```
   http://[你的Unraid主机IP]:8099
   ```
3. 进入界面后即可查看仪表盘、专辑列表与实时同步日志。

---

## 三、Docker CLI 命令行运行（备用）

如果不使用 Unraid 模板，也可以直接在终端运行以下命令：

```bash
docker run -d --name HGXZ \
  --restart unless-stopped \
  -p 8099:8099 \
  -v /mnt/user/appdata/HGXZ/config:/config \
  -v /mnt/user/appdata/HGXZ/data:/data \
  -v /mnt/user/appdata/HGXZ/logs:/logs \
  -v /mnt/user/QTZL/黄果:/media \
  -e TZ=Asia/Shanghai \
  -e SCHEDULE=03:30 \
  -e UMASK=000 \
  -e HTTP_PROXY=http://192.168.2.6:10086 \
  -e HTTPS_PROXY=http://192.168.2.6:10086 \
  -e NO_PROXY=127.0.0.1,localhost \
  ghcr.io/huamei-du/hgxz:latest
```

---

## 三之二、Docker Compose 部署（fnOS / 群晖 / 通用）

飞牛 fnOS、群晖等没有 Unraid 模板的机器，用 Compose 最省事——以后换镜像只要
`docker compose pull && docker compose up -d`，不会踩 `latest` 缓存。

```yaml
services:
  hgxz:
    image: ghcr.io/huamei-du/hgxz:latest
    container_name: HGXZ
    restart: unless-stopped
    init: true                # 让 tini 回收 ffmpeg 子进程，避免僵尸进程堆积
    ports:
      - "8099:8099"
    volumes:
      - /vol1/1000/docker/HGXZ/config:/config    # 必须是宿主机真实目录，里面放 config.json
      - /vol1/1000/docker/HGXZ/data:/data
      - /vol1/1000/docker/HGXZ/logs:/logs
      - /vol2/1000/黄果视频:/media
    environment:
      - TZ=Asia/Shanghai
      - SCHEDULE=03:30        # 每天同步时间
      - UMASK=000
      - HTTP_PROXY=http://192.168.31.128:7890
      - HTTPS_PROXY=http://192.168.31.128:7890
      - NO_PROXY=localhost,127.0.0.1
    command: ["--daemon"]
    logging:
      driver: json-file
      options:
        max-size: "10m"       # 不限制的话 docker logs 会一路吃满系统盘
        max-file: "3"
    healthcheck:
      test: ["CMD", "python", "-c", "import socket;socket.create_connection(('127.0.0.1',8099),3).close()"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 60s
```

几个容易踩的点：

- **`command` 必须写成列表**。写成 `command: --daemon   # 注释` 时 YAML 会把
  `--daemon` 和 `#` 后面的内容一起当字符串，多切出一个参数，容器启动即退出。
  YAML 注释必须单独占一行且以 `#` 开头。
- **`/config` 里要真的有 `config.json`**。只挂空目录会启动失败，程序现在会直接
  提示「配置文件不存在」并附上处理方法，不再甩一段 traceback。
- **`NO_PROXY` 别省**。不设的话连 `127.0.0.1` 都会走代理，本地回环请求绕一圈回来
  反而容易出错。
- 环境变量里的 `HTTP_PROXY` / `HTTPS_PROXY` 会由 curl_cffi 自动采用，启动日志会
  打印最终生效的线路（见下），配了没生效一眼就能看出来。

启动后前几行日志长这样，可以用来自查：

```
INFO HGXZ 1.1.0 (build 022ef45 @ 2026-11-13T02:12:19Z)      ← 版本 + 构建 commit
INFO HTTP 传输层: curl_cffi/chrome142（Chrome TLS 指纹 + HTTP/2）
INFO 出站代理: http://192.168.31.128:7890（来自环境变量，直连 localhost,127.0.0.1）
INFO WebUI starting on port 8099
```

`build` 后面的短 SHA 和仓库 `git log` 对得上，就能确定容器跑的是哪一次构建。
若无 `HTTP 传输层` 一行，说明 `curl_cffi` 没装进镜像，伪装不会生效。

---

## 四、WebUI 界面说明

| 页面 | 内容 |
|------|------|
| **仪表盘** | 专辑总数/总集数、已下载集数与占用容量、完整专辑数、失败集数；分类进度条；最近完成的专辑 |
| **专辑列表** | 封面缩略图、标题、分类、完成度进度条（绿色完成 / 红色失败）、状态标签；支持按分类/状态筛选与关键字搜索 |
| **剧集明细** | 点击专辑进入：封面大图、已下载容量、最近下载时间、待下载与失败集数、存储路径；逐集状态列表；单独同步 / 重置失败按钮 |
| **同步日志** | WebSocket 实时推送，支持按级别与关键字过滤、自动滚动开关、清屏 |
| **运行参数** | 只读展示当前生效的配置（主站、备用域名、媒体目录、重试次数、超时等） |

顶部按钮：

- **🔄 立即同步** — 全量遍历所有分类并下载新增剧集
- **📂 扫描已有** — 扫描媒体目录，把已存在的视频注册进状态库（不会重复下载）
- **🗂 重建分类** — 按当前 config 的分类重新归纳已下载的剧集目录：移进对应
  分类文件夹、合并同一部剧的重复/旧目录、按实际文件重建状态库（先弹确认框）

> 同步进行中时按钮自动禁用，定时任务与手动同步互斥，不会并发下载同一集。

---

## 五、命令行用法（容器内 / 本地）

daemon 模式由 `--daemon` 显式开启，其余子命令直接运行：

```bash
# 常驻模式（Docker 默认）：立即同步一次，之后每天定时同步，同时开启 WebUI
python -m HGXZ.cli --config /config/config.json --daemon

# 单次同步
python -m HGXZ.cli --config /config/config.json

# 只同步指定专辑（忽略冷却期，强制重试；ID 为新站 24 位十六进制）
python -m HGXZ.cli --config /config/config.json --only-id 6b26357f8fb0f23b1207a3ca

# 只写元数据（NFO/封面），不下载视频
python -m HGXZ.cli --config /config/config.json --metadata-only

# 扫描媒体目录，把已有视频注册进状态库
python -m HGXZ.cli --config /config/config.json --scan-existing

# 重建缺失或损坏的封面
python -m HGXZ.cli --config /config/config.json --rebuild-covers

# 按当前 config 的分类重新归纳本地媒体库（先加 --dry-run 可只看计划）
python -m HGXZ.cli --config /config/config.json --reorganize --dry-run
python -m HGXZ.cli --config /config/config.json --reorganize

# 限制范围，便于调试
python -m HGXZ.cli --config /config/config.json --max-albums 3 --max-episodes 2
```

在已运行的容器内执行子命令（镜像是常驻模式，需要覆盖入口参数）：

```bash
docker exec HGXZ python -m HGXZ.cli --config /config/config.json --scan-existing
```

---

## 六、配置文件详细说明

配置文件路径：`/mnt/user/appdata/HGXZ/config/config.json`（完整模板见仓库根目录 `config.example.json`）

```json
{
  "site": {
    "base_url": "https://huangguo.com",
    "backup_urls": [
      "https://hgdhy27.com",
      "https://d1ityo9pim54p2.cloudfront.net",
      "https://d3cxi0p7hy5a88.cloudfront.net",
      "https://d2lmn5najuzynh.cloudfront.net"
    ],
    "api_base": "https://dqsibjrdsxx5r.cloudfront.net",
    "image_base": "https://zzzznnn.lkkwip.cn",
    "request_interval": 2,
    "timeout": 30,
    "browser": { "profile": "chrome" },
    "categories": [
      { "name": "AI漫剧", "path": "/tags/aimj", "library": "AI漫剧" },
      { "name": "黄果短剧", "path": "/tags/hgdj", "library": "黄果短剧" },
      { "name": "黄果原创", "path": "/tags/huangguo", "library": "黄果原创" },
      { "name": "果果女神", "path": "/tags/guoguonvshen", "library": "果果女神" }
    ]
  },
  "download": {
    "root": "/media",
    "retries": 3,
    "minimum_duration": 3,
    "recheck_days": 7,
    "failure_cooldown_hours": 24,
    "episode_timeout": 1800
  },
  "state": { "database": "/data/state.sqlite3" },
  "log": { "directory": "/logs" }
}
```

| 参数项 | 说明 | 默认推荐值 |
|--------|------|------------|
| `site.base_url` | 主站根域名（用于播放页 Referer） | `https://huangguo.com` |
| `site.backup_urls` | 备用前台域名列表 | 见模板 |
| `site.api_base` | 新站接口/清单/密钥所在的接口域 | `https://dqsibjrdsxx5r.cloudfront.net` |
| `site.image_base` | 封面图片 CDN 前缀 | `https://zzzznnn.lkkwip.cn` |
| `site.request_interval` | 请求间隔延迟（秒），防止被站点风控 | `2` |
| `site.timeout` | 单次请求超时（秒） | `30` |
| `site.browser.profile` | 伪装用的浏览器指纹：`chrome` / `chrome142` / `chrome136` / `chrome131`（与站点过不去时可换一个试试） | `chrome` |
| `site.browser.proxy` | 可选，单独给抓取会话指定代理（如 `http://192.168.1.2:7890`）；留空则沿用 `HTTP_PROXY`/`HTTPS_PROXY` 环境变量 | 空 |
| `site.search_fill` | 发现阶段是否用站点搜索接口给每部剧再补一遍分类标签里没列出的旧集（每部剧 1 次搜索请求，278 部剧约多花 4~9 分钟，换来少数旧集不丢）；不写则默认开启 | `true` |
| `site.categories` | 抓取的标签分类与对应生成的 Emby 媒体库目录名；`path` 写 `/tags/<slug>`（也接受 slug 或 24 位标签 id）。站内常见标签：`/tags/aimj`（AI漫剧）、`/tags/hgdj`（黄果短剧）、`/tags/huangguo`（黄果原创）、`/tags/guoguonvshen`（果果女神）。同一个剧可能带多个标签，按配置里的先后顺序先到先得。`library` 是 `<download.root>` 下的子目录名，改完可用「重建分类」把旧目录归过去 | — |
| `download.root` | 视频下载根目录（对应容器内 `/media`） | `/media` |
| `download.retries` | 单集重试次数 | `3` |
| `download.minimum_duration` | 视频最短有效时长（秒），过滤无效视频（建议 3 秒以兼容短花絮） | `3` |
| `download.recheck_days` | 已完结专辑再次核查的间隔天数 | `7` |
| `download.failure_cooldown_hours` | 失败集的冷却等待时间（小时），避免重复无效请求 | `24` |
| `download.episode_timeout` | 单集下载总超时时间（秒） | `1800` |
| `state.database` | SQLite 数据库文件路径 | `/data/state.sqlite3` |
| `log.directory` | 日志存放路径（对应容器内 `/logs`） | `/logs` |

---

## 七、Emby / Jellyfin 刮削结构

下载完成后的媒体库结构直接兼容 Emby 和 Jellyfin，无需额外刮削插件：

```
/mnt/user/QTZL/黄果/
├── AI成人短剧/
│   ├── 剧名A [huangguo-12345]/
│   │   ├── tvshow.nfo           # 剧集元数据（标题/分类/标签/完结状态）
│   │   ├── poster.jpg           # 剧集封面（自动解密）
│   │   └── Season 01/
│   │       ├── 剧名A.S01E01.mp4 # 视频文件
│   │       ├── 剧名A.S01E01.nfo # 单集元数据
│   │       ├── 剧名A.S01E02.mp4
│   │       └── 剧名A.S01E02.nfo
│   └── ...
└── AI成人漫剧/
    └── ...
```

在 Emby 中将 `/mnt/user/QTZL/黄果` 添加为**节目（电视节目）**类型的媒体库即可直接识别展示。

> 目录名使用 `[huangguo-专辑ID]` 后缀作为唯一标识（旧站是数字 ID，新站是 24 位十六进制 ID，两种都认）。站点改标题时程序会沿用状态库中记录的目录；从旧站换到新站后首次同步时，也会按标题自动接管已有的旧目录并改挂到新 ID，不会产生重复目录。

---

## 八、常见问题

| 现象 | 原因与处理 |
|------|-----------|
| 日志出现 `新站接口 ... 返回 code=...` | 新站接口返回业务错误（标签不存在、作品已下架等）。先确认配置里的分类 `path` 是有效的 `/tags/<slug>`；只有个别作品报错时通常是站点下架了该作品，重试无效 |
| 日志出现 `新站接口返回非 JSON` / `非 JSON` | 接口域被拦（返回了 HTML 拦截页）或临时维护。看同一行前后是否有 403/5xx；403 按下一行“出口被 CloudFront 拦”处理，5xx 等一会再跑 |
| 容器**退出码 137** | 137 = 128 + 9，进程被 SIGKILL。多数是「停止容器时 10 秒内没退出被强杀」，也可能是内存不足。先看日志最后一行：出现 `收到 SIGTERM，退出` 属正常停止；没有任何信号日志且发生在下载中，就要查内存（`docker stats HGXZ`）或降低同时下载的规模 |
| 容器**退出码 2** | 命令行参数错了。多半是 `command` 那行写了 `command: --daemon   # 说明` 这种行尾注释，被当成多余参数。改成 `command: ["--daemon"]` |
| 日志提示「配置文件不存在」 | `/config` 挂载的宿主机目录里还没有 `config.json`。把 `config.example.json` 复制过去改名即可 |
| 启动日志没有 `HTTP 传输层` 一行 | `curl_cffi` 没装进镜像，TLS 指纹仍是 Python 的。需要重新 `docker pull`（依赖层变了，只重启容器不生效） |
| 启动日志的 `出站代理` 和自己想的不一样 | 该行会说明代理来自 `config.json` 还是环境变量。若显示「直连」而你以为配了，检查变量名是否为 `HTTP_PROXY`/`HTTPS_PROXY`，以及是否写在了 compose 的 `environment` 里 |
| 容器启动后立即退出并报 JSON 解析错误 | `config.json` 内容不合法或为空文件。检查文件是否为合法 JSON |
| 日志出现 `SSL: WRONG_VERSION_NUMBER`，或**所有**地址都返回 `HTTP 404` | DNS 污染。确认 `HTTP_PROXY`/`HTTPS_PROXY` 已设置为局域网代理，且 `NO_PROXY` **不要**包含 `huangguo.com`、`dqsibjrdsxx5r.cloudfront.net` |
| 分类报「没有返回任何作品」/「未找到分类」 | 新站分类是标签，`site.categories[].path` 要写 `/tags/<slug>`（如 `/tags/aimj`），旧的 `/ai-duanju/`、`/ai-manju/` 在新站已不存在。分类 slug 会随站点改版变化（AI漫剧的 `aimanjud` 已改成 `aimj`）；1.4.0 起 slug 失效时会按配置的 `name` 自动匹配并打警告日志，看到 `分类 '…' 的地址 /tags/… 已失效…按分类名匹配到 /tags/…` 顺手把 config 里的 `path` 改成日志给的地址即可。slug 可在网站分类页地址栏里看到，或直接填标签的 24 位 id |
| 之前下载的剧集还躺在旧分类目录 / 换了分类配置 | 升级 1.4.0 后在 WebUI 点顶部 **🗂 重建分类**（或 `docker exec HGXZ python -m HGXZ.cli --config /config/config.json --reorganize`，1.4.1 起容器内直接执行即可；1.4.0 及之前会被 `DAEMON=true` 误带进常驻模式）。它会按当前 config 的 `categories[].library` 把 `<媒体根>/<旧库>/剧名 [huangguo-…]` 移进对应新库目录，合并同一部剧的旧站数字 ID 目录 / 1.3.0 单集目录，并重建状态库。想先看计划加 `--dry-run`。日志里 `N 个目录不在当前配置的分类里` 的是站点已下架/匹配不到的老剧，保持原位；要一起归进某库可在 config 里补对应分类标签后再跑一次 |
| 日志出现 `新站接口密文解密失败` / `缺少 cryptography` | 容器里没装 `cryptography`，重新 `docker pull` 新镜像即可（1.3.0 起依赖） |
| 目录变成每个视频一个文件夹 / 每集一个目录 | 1.3.0 的临时问题：新站每条视频是一集，当时按视频建了目录。1.3.1 起按剧名归组（每部剧一个目录、集号放进 S01EXX），并会把 1.3.0 建的单集目录自动合并进对应剧集目录。升级后拉新镜像重启即可，无需手动搬文件；WebUI 里旧的单集记录会被清掉 |
| 每部剧只下到 1 集 / 某部剧只有某一集（如目录里只有 `S01E08.mp4`） | 两层原因：① **站点本身只上架部分集**——新站官网每条视频是一个单集剧（`totalEpisode=1`），对多数剧只放出 1 集（常是最新一集，如「媳妇帮我追老师」官网只有 EP7、EP8），其余集要 App，这类目录里只有那一集是正常的，下载器也拿不到更多；② 1.4.x 及之前按分类各自归组再按剧集 ID 去重，同一部剧的集分散在不同标签下时（EP7 只在黄果原创、EP8 只在黄果短剧），后一个分类里的集会被整组丢掉。1.5.0 起改为**跨分类合并**同一部剧的所有集，并用站点搜索接口把分类里没列出的旧集补进来（`site.search_fill`，默认开启）；升级后等下一轮同步或点「立即同步」即会自动把缺的集补进原目录 |
| 日志出现 `HLS playlist parsed: 1 segments` 后 ffmpeg 报 `Invalid data found when processing input` / `Impossible to open '…/00000.ts'` | 播放清单地址返回的不是 m3u8（常见是站点接口回了 `{"code":4001,"msg":"parameters error"}` 之类的 JSON，HTTP 状态仍是 200），旧版本会把这一行 JSON 当成 1 个分片下载。1.3.2 起会直接报「播放清单不是有效的 m3u8（地址）：接口返回 code=…」，并且失败重试前会重拉一次视频详情；升级到 1.3.2 后按报错里的地址判断是接口下发的播放地址过期还是请求被拦即可 |
| 日志出现 `HTTP 403 (forbidden)` | 1.2.1 起同一行会带 `server=…; body=…` 摘要：`body=Request blocked` 且 `server=CloudFront` 说明出口地区/IP 被 CloudFront WAF 拦截（大陆出口很常见），把代理切换到韩国/日本/新加坡/美国等海外节点；`body=Just a moment` / `cf-mitigated=challenge` 是 Cloudflare 挑战页；`body` 写明 rate limit 多为出口 IP 被拉黑。若所有备用域名同时 403，几乎都是出口被封而非指纹问题；也可先试换 `site.browser.profile`（如 `chrome136`）、调大 `site.request_interval` |
| 日志出现 `BlockedError` / `请求被拦` | 同上，说明 CDN 识别到了异常流量。连续出现时先确认出网 IP 是否被站点拉黑 |
| 日志出现 `未安装 curl_cffi，退化为 urllib 传输层` | 容器/环境里缺 `curl_cffi`，只能挡请求头级检测。重装依赖：`pip install "curl_cffi>=0.7"` |
| 某集一直失败 | 剧集可能已下架，失败会进入 24 小时冷却。可在 WebUI 点「重置失败」立即重试 |
| 界面看不到封面 | 站点封面接口异常时会自动回退到 og:image；若两者都失败，日志中会有 `cover via ... failed` 记录 |
| 重新构建后行为没变 | 先看日志第一行 `HGXZ <版本> (build <commit> @ <时间>)`，对照仓库最新提交的 SHA。对不上说明容器还在用本地缓存的旧镜像——Unraid 的 Apply 不会自动重新拉取 tag 未变的 `latest`，需要在终端 `docker pull ghcr.io/huamei-du/hgxz:latest` 后再 Apply，或删掉旧镜像重拉。WebUI「运行参数」页也会显示同样的版本串 |
| 日志每行都显示两次 | 已修复：页面加载会先拉一次历史日志，WebSocket 连上后服务端又会重推最近 200 条。前端按「时间戳+级别+内容」去重，旧版本镜像仍会出现该现象 |

---

## 许可证

仅供个人学习与自用。
