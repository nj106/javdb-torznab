# javdb-torznab 设计稿

## 背景
机主批准删旧 Stack 231（他人部署）重建，按 ltxlib-torznab 同方案。
旧实现已备份 legacy-backup/app.py.orig（271 行，stdlib，网页抓取路线，含 ids 缓存逻辑）；
旧挂载目录 /Docker/javdb-torznab 仍在 NAS（含 cookie.txt，未删，待机主定）。

## 探查结论（2026-12-13，NAS 容器经代理 7890 实测）
- javdb.com 网页版：搜索页 /search?q=番号&f=all 与详情页 /v/<id> 均 200，
  无 Cloudflare 挑战、无需登录（带 over18=1 cookie + 浏览器 UA 即可）。
- 详情页 magnets-content 含全部磁力：名称、data-size(MB)、data-date、data-files。
  实测 SNOS-494 共 17 条，含 -C、-LTX、无水印等版本标记，大小真实。
- App API 通道已被服务端版本校验封（榜单插件），不用；网页抓取是正路。
- 限流：旧实现 1.2s 间隔串行；探查 2 请求无风控。建议沿用 >=1.2s + 缓存。

## 设计
- 形态：NAS 单容器适配服务（Torznab），与 ltxlib-torznab 同构：
  bridge、具名卷 javdb_torznab_data、Watchtower 标签、mem_limit 256m、
  代理走 Stack env 插值、端口 9797（沿用旧端口）。
- 镜像：新建公开仓 nj106/javdb-torznab，Actions→GHCR（workflow 文件需浏览器建，同 ltxlib 先例）。
- 接口：/api?t=caps|search|tvsearch|movie，q 提取番号；空 q 返回缓存条目防 Prowlarr 误判故障。
- 标题：保留磁力原始名称（去 .torrent 后缀），版本标记（-LTX/-C/破解）原样保留供选种；
  名称无番号时前缀番号。seeders 无真实值占位 5（低于 ltxlib 10，避免碾压 LTX 源）。
- size：真实值（data-size MB→bytes），0 时占位 6GiB 防选种硬条件过滤。
- 缓存：番号→vid 映射 + 结果缓存（命中 7 天/未命中 24 小时，具名卷 JSON）。
- 过门：不需要 turnstile-solver；可选登录 cookie 经 Stack env 注入（机主亲手填，默认不用）。
- Prowlarr：Generic Torznab，优先级建议 15（ltxlib 10 > javdb 15 > sukebei/Nyaa 25）。
- SakuraMedia：加索引器条目 kind bt 指 Prowlarr per-indexer api，挂 115。

## 与旧实现差异
- 旧：挂载目录跑 app.py、无镜像、无 Watchtower、cookie 文件在 NAS 目录。
- 新：GHCR 镜像、具名卷、配置走 Stack env、标题/占位/缓存按上、单元测试+全链路测试。

## 机主已确认（2026-12-13）
1. Prowlarr 优先级 javdb=15（ltxlib 10 > javdb 15 > sukebei/Nyaa 25）
2. 旧挂载目录不删、复用：部署 bind 宿主机
   /tmp/zfsv3/nvme13/18951898987/data/Docker/javdb-torznab → /data
   （Stack env JAVDB_DATA_HOST_PATH 注入宿主机路径）。
   兼容性：app.py 读旧 ids.json（code→vid dict，3526 条直接复用）、
   cookie.txt（可选登录 cookie，env JAVDB_COOKIE 优先）；结果缓存新文件
   results.json（命中 7 天/未命中 24 小时）。旧 app.py 在该目录的残留
   不影响新镜像（镜像内 /app/app.py 运行，/data 只存数据）。
   例外说明：此处用 bind 复用旧目录而非具名卷 javdb_torznab_data，
   为保留既有缓存，机主已同意。
3. 新建公开仓 nj106/javdb-torznab（GitHub 无既有对应仓库，已查）。

## 代码状态（2026-12-13）
app.py / test_app.py / Dockerfile / docker-compose.yml /
.github/workflows/build.yml 已写，单元测试 UNIT_OK，本地起服务
caps/healthz/空 q 实测正常。等仓库就绪推送→Actions 构建→NAS 部署→
Prowlarr(15)+SakuraMedia 条目→全链路测试。
