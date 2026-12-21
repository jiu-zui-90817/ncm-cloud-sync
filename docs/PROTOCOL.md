# 网易云音乐云盘上传协议笔记

> 本文是逆向整理的实现笔记，不是官方文档。接口、参数、风控都可能变化。代码实现见 [`src/ncm_cloud_sync/client.py`](../src/ncm_cloud_sync/client.py)。

## 1. 会话与请求头

登录后 Cookie 至少包含：

```text
MUSIC_U=...; __csrf=...
```

除云盘写入外，每次 weapi 请求：

- URL 追加 `csrf_token=<__csrf 的值>`（没有就空字符串）；
- Header `Referer: https://music.163.com`；
- Header `User-Agent` 使用桌面版 UA；
- Header `Content-Type: application/x-www-form-urlencoded`；
- Body 为 `params=<加密串>&encSecKey=<加密串>`。

建议再带 `os=pc`、`appver=2.7.1.198277` 等参数，降低被识别为脚本的概率。

## 2. weapi 加密

固定值：

```text
iv        = 0102030405060708
presetKey = 0CoJUm6Qyw8W8jud
```

随机生成 16 位 `secret`，字符集：

```text
abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789
```

每个字符取一个随机字节 `n`，用 `n % 62` 选字符。

加密步骤：

```text
json_text = 紧凑 JSON（无多余空格）
first     = AES-128-CBC(json_text, presetKey, iv)  -> base64
params    = AES-128-CBC(first, secret, iv)         -> base64
encSecKey = RSA_NO_PADDING(secret 反转后左侧补零到 128 字节) -> hex
```

RSA 公钥（1024 位，`e=65537`）：

```text
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDgtQn2JZ34ZC28NWYpAUd98iZ37BUrX/aKzmFbt7clFSs6sXqHauqKWqdtLkF2KexO40H1YTX8z2lSgBBOAxLsvaklV8k4cBFK9snQXE9/DDaFt6Rr7iVZMldczhC0JNgTz+SHXT6CBHuX3e9SdB1Ua44oncaTWz7OBGLbCiK45wIDAQAB
```

Python 里用 `Crypto.Cipher.AES`（CBC、PKCS#7）和 `Crypto.PublicKey.RSA` + `Crypto.Util.number` 即可；注意 RSA 输出必须是 **128 字节定长 hex**。

## 3. 登录检查

```http
POST https://music.163.com/weapi/w/nuser/account/get
```

weapi 明文：`{}`

返回 `code=200` 表示有效；`301` / `302` 通常表示未登录。

## 3.1 weapi 路径约定

weapi 请求的 URL 必须使用 `/weapi/...`。NCMApi 在发送前会把代码里的 `/api/...` 改写成 `/weapi/...`；如果直接把加密表单发到 `/api/...`，网关会按明文参数校验并返回 `[400] 参数错误`。本文件下面的路径都已经写成实际请求路径。

## 3.2 eapi 云盘写入

2026-11 起，`/api/upload/cloud/info/v2` 和 `/api/cloud/pub/v2` 通过 weapi 调用会返回 `[400] 接口调用失败`，必须改用 eapi。不同接口的 eapi 域名不同：

```text
check        https://interfacepc.music.163.com/eapi/cloud/upload/check
info/v2      http://musicupload.netease.com/eapi/upload/cloud/info/v2
pub/v2       https://interface.music.163.com/eapi/cloud/pub/v2
whale token  http://musicupload.netease.com/api/whale/token/alloc  （普通 form，不是 eapi）
```

eapi 有两种请求形状，不能混用：

- **查重 check / 发布 pub**：网页端 eapi。body 带 `header` 和 `e_r=false`；`header` 包含 `osver`、`deviceId`（52 位大写 hex）、`os`、`appver=3.1.29.205117`、`versioncode`、`mobilename`、`buildver`、`resolution`、`__csrf`、`channel`、`requestId`；UA 用 iPhone 客户端，Cookie 用完整登录 Cookie。
- **云盘信息 info/v2**：原版 `cloudmusic_util` 的 eapi。body 只有业务字段 + `header`，`header` 恰好 5 个字段：`os="pc"`、`appver="3.1.42.205594"`、`deviceId`、`requestId`、`clientSign`；**不发 `e_r`**；UA 用桌面客户端 `NeteaseMusicDesktop/3.1.42.205594`，Cookie 同样用完整登录 Cookie。

关键：**Cookie 头必须是完整登录 Cookie**。0.2.15/0.2.16 把 NMTID 同时塞进 header 和 Cookie、0.2.17 继续用网页端 12 字段 header 和 `e_r`，info/v2 都会 400；0.2.18 按原版桌面客户端收窄成 5 字段 header 后才成功。

加密步骤：

```text
uri       = /api/upload/cloud/info/v2
text      = 紧凑 JSON
md5_text  = md5("nobody" + uri + "use" + text + "md5forencrypt")
plain     = uri + "-36cd479b6b5-" + text + "-36cd479b6b5-" + md5_text
params    = AES-128-ECB(plain, "e82ckenh8dichen8") -> hex 大写
```

请求 URL 是各接口 eapi 域名加上 `/eapi/`，再接 `uri` 去掉 `/api/` 后的部分；加密和签名仍然使用完整的 `/api/...` uri。

## 4. 云盘列表

```http
POST https://music.163.com/weapi/v1/cloud/get
```

weapi 明文：

```json
{"limit": 100, "offset": 0}
```

用于 `check` 命令统计云盘歌曲数。

## 5. 上传前检查（去重核心）

```http
POST https://interfacepc.music.163.com/eapi/cloud/upload/check
Content-Type: application/x-www-form-urlencoded
User-Agent: NeteaseMusic 9.0.90/5038 (iPhone; iOS 16.2; zh_CN)
Cookie: <完整登录 Cookie>

params=<AES-128-ECB 十六进制大写>
```

eapi 明文（网页端形状，带 12 字段 `header`、`e_r=false`；0.2.16 起查重走这里）：

```json
{"bitrate":"999000","ext":"","length":<文件字节数，数字>,"md5":"<32位小写md5>","songId":"0","version":1}
```

0.2.16 起查重使用 eapi，响应可能带 `Set-Cookie: NMTID=...`，客户端会吸收它并放进完整 Cookie。info/v2 的 400 不是单纯缺 `NMTID` 导致，关键是 info/v2 必须使用原版桌面客户端的 5 字段 header、无 `e_r`、数字 id。

返回重点：

- `body.needUpload == false`：文件字节已在网易云对象存储，但仍需申请 token 并用 info/v2 + pub/v2 补建云盘条目；
- `body.songId`：云端已有歌曲 ID，后续 finalize 会用到；
- `body.needUpload == true`：申请上传 token 并上传文件字节。

## 6. 申请鲸鱼上传 token（新版主流程）

```http
POST http://musicupload.netease.com/api/whale/token/alloc
Content-Type: application/x-www-form-urlencoded
Cookie: <完整登录 Cookie>

channel=3&filename=<真实文件名，含扩展名>&md5=<md5>&type=audio&bucket=jd-musicrep-privatecloud-audio-public&bizKey=<随机 hex>
```

返回 `data.bucket`、`data.objectKey`、`data.token`、`data.resourceId`、`data.endpoint` 等字段。`resourceId` 服务端可能返回字符串或数字，info/v2 提交时统一转成数字。

这个 token 必须同时用于三处：上传字节用 `data.token` + `data.objectKey`；info/v2 的 `resourceId` 用同一个 `data.resourceId`；info/v2 的 `objectKey` 用 `{bucket}/{data.objectKey}`。不要再用老 `/weapi/nos/token/alloc` 的 `result.resourceId` 去提交 info/v2，这是 0.2.13-0.2.16 一直 400 的关键原因。

0.2.19 起鲸鱼 token 申请失败**不再回退**旧 `/weapi/nos/token/alloc`：客户端把 405/429 转成 `RateLimitError`，其他失败转成 `UploadError`，由 Syncer 暂停整轮并保留待续。旧接口已经从上传主流程移除，避免它被调用时产生新的 405 风暴。

## 7. 获取 NOS 上传节点

```http
GET https://wanproxy.127.net/lbs?version=1.0&bucketname=jd-musicrep-privatecloud-audio-public
```

实际返回形如：

```json
{"lbs":"https://wanproxy.127.net/lbs","upload":["http://nosup-jd1.127.net"]}
```

取顶层 `upload[0]`，并兼容旧版 `data.upload[0].host`。0.2.11 起先试 HTTPS，失败再试 HTTP；LBS 都不通时依次探测 `nosup-jd1.127.net`、`nosup-hz1.127.net`。仍失败则抛 `NosUnavailableError` 并暂停整轮，而不是给每个文件打印一次 traceback。

> 旧代码里硬编码的 `http://45.127.129.8` 已过时；现在用 LBS 返回的节点。参考 [NeteaseCloudMusicApi#1851](https://github.com/Binaryify/NeteaseCloudMusicApi/pull/1851)。

## 8. 上传文件到 NOS

```http
POST http://<host>/<bucket>/<objectKey>
```

- `objectKey` 来自第 6 步的鲸鱼 token；
- `objectKey` 中的 `/` 要转成 `%2F`；
- Query：`offset=0&complete=true&version=1.0`；
- Header `x-nos-token: <token>`；
- Header `Content-MD5: <hex md5>`；
- Header `Content-Type: audio/mpeg`（按实际格式可调整）；
- Body 是文件原始字节，`Content-Length` 必须准确。

本项目当前按整文件一次 POST；大文件分片可参考 HyPlayer 的 1 MiB 分片和 `context` 续传，但不是 0.2.19 的必要条件。

## 9. 写入云盘信息（原生桌面 eapi，musicupload 域名）

```http
POST http://musicupload.netease.com/eapi/upload/cloud/info/v2
Content-Type: application/x-www-form-urlencoded
User-Agent: Mozilla/5.0 (Windows NT 10.0; WOW64) ... NeteaseMusicDesktop/3.1.42.205594
Cookie: <完整登录 Cookie>

params=<AES-128-ECB 十六进制大写>
```

eapi 业务明文（加密前加上 5 字段 `header`，**不加 `e_r`**）：

```json
{"album":"","artist":"","bitrate":999000,"filename":"<真实文件名，含扩展名>","md5":"<md5>","objectKey":"jd-musicrep-privatecloud-audio-public/<objectKey>","resourceId":84294414064,"song":"<标题>","songid":0,"header":{"os":"pc","appver":"3.1.42.205594","deviceId":"<52位hex>","requestId":"<8位>","clientSign":"<设备签名>"}}
```

字段要求：

- `resourceId`：必须来自第 6 步实际用于上传的鲸鱼 token，**数字**；老 NOS token 的 resourceId 不行。
- `objectKey`：必须是 `{bucket}/{objectKey}`，与鲸鱼 token 对应；仅 `needUpload=true` 时发送。
- `needUpload=false`：不申请 token，也不发送 `objectKey`/`resourceId`，只提交 `md5`、`filename`、`song`、`album`、`artist`、`bitrate`、`songid`。
- `filename`：真实文件名（含扩展名）；`song`：标题。
- `songid`：check 返回的 `songId` **原样**提交；新文件是数字 0，不要转成字符串。
- `bitrate`：整数。
- `album` / `artist`：直接用标签值，缺失时为空字符串。

返回新的 `songId`（字符串或数字）和 `privateCloud`。

## 10. 发布到云盘（eapi）

```http
POST https://interface.music.163.com/eapi/cloud/pub/v2
```

eapi 业务明文（网页端形状，带 `header`、`e_r=false` 并加密）：

```json
{"songid":"<info v2 返回的 songId，字符串>"}
```

返回 `200` 表示发布成功；`201` 表示重复发布（`CloudPublishResp` 注释为“貌似重复上传”），同步时同样按成功处理。成功后可在云盘列表看到。

## 11. 完整顺序

```text
check(eapi, md5,size)                         -> needUpload/songId
  ├─ needUpload=false：不申请 token，直接 info/v2（不带 objectKey/resourceId）
  │    └─ info/v2 -> songId -> pub/v2
  └─ needUpload=true：whale token alloc (musicupload)
       -> resourceId, objectKey, token
       ├─ GET lbs                             -> NOS host
       ├─ POST NOS (bytes)                    -> 上传完成
       ├─ info/v2 (5字段 header, 无 e_r, 数字 resourceId) -> songId
       └─ pub/v2 (interface eapi, 201 也算成功)          -> 发布
```

鲸鱼 token 申请失败时整轮暂停，不再回退老 `/weapi/nos/token/alloc`，未处理文件保留为待续。

## 12. 常见错误

| 现象 | 可能原因 |
| --- | --- |
| `code=301/302` | Cookie 失效、未登录、风控 |
| `code=400` / `[400] 参数错误` | 参数不合法，或把 weapi 加密表单发到了 `/api/...` 而不是 `/weapi/...`（不是登录问题） |
| `info/v2` 返回 `[400] 接口调用失败` | 写入链路或请求形状不对：info/v2 必须用 `musicupload.netease.com` 的原生桌面 eapi（5 字段 header、无 `e_r`）+ 完整 Cookie，`resourceId` 必须来自同一个鲸鱼 token 且为数字；老 NOS token、interfacepc 域名、缺 objectKey、`e_r`/12 字段 header 或字符串 id 都会 400。0.2.18 已按此修复 |
| `code=405` | 操作频繁，被限流；应停止本轮并等待冷却，不能按文件重试刷请求 |
| `code=429` | 请求过多，与 405 同类，按限流处理 |
| NOS 403 / token 无效 | token 过期、objectKey 路径不对、Content-MD5 不匹配 |
| `needUpload=false` 但列表看不到 | 已上传未发布，或客户端缓存；检查 pub/v2 是否成功 |
| 上传成功但云盘不显示 | 发布失败、审核/格式限制、客户端刷新延迟 |

## 13. 稳定性建议

- 所有请求设置超时；网络错误和 5xx 才重试，4xx 不盲目重试；
- 鲸鱼 token 的 `resourceId`、`objectKey`、`token` 必须成组使用，不要跨 token 混用；`needUpload=false` 时不要申请 token；
- token 分配和 NOS 上传之间不要长时间停顿；
- 上传前先 `check`，这是最便宜、最有效的去重；
- 把协议封装在一个 client 模块里，接口变化时只改一处；
- 正式上传前先做一次完整预检（登录态、云盘列表、上传查重），接口不可用就中止本轮，不要带着失效接口逐文件重试；
- 不要并发上传大量文件，适当 `rate_limit`；遇到 405/429 暂停整轮，等冷却后再继续。
- 0.2.19 起支持在 Web UI 暂停、终止、继续；暂停在当前文件处理完后生效，终止会尽快结束本轮。
- 0.2.20 起终止只结束当前一轮，自动同步仍按计划运行；暂停才会暂停自动同步直到点“继续”；自动同步可在设置里单独关闭。通知只观察同步结果，发送失败不会影响同步流程。
- 不想上传的目录用 `exclude_dirs` 整棵排除，不要靠扩展名或文件名通配符硬凑。
- 0.2.21 起，命中 `exclude` / `exclude_dirs` 或小文件/扩展名过滤的状态记录会标记为 `ignored` 并从总数和问题列表隐藏；「关于」页只读检查 GitHub Release，通知（含钉钉）只观察同步结果，均不影响同步流程。
- 0.2.22 起，通知配置兼容 tuple/list（修复同步结束通知被静默跳过）；Web 图标与应用图标一致；覆盖安装或在应用中心修改设置时合并保留 `exclude_dirs`、`auto_sync`、`notify_on`、`notifications`。
- 0.3.0 起项目更名为 NCM Cloud Sync，应用标识/包名/CLI 改为 `ncm-cloud-sync`，Python 包改为 `ncm_cloud_sync`，环境变量前缀改为 `NCM_CLOUD_SYNC_`；钉钉新增自定义关键词支持，IP 地址段白名单需在钉钉侧配置 NAS 出口公网 IP。
- 0.3.1 起每轮同步前先读云盘列表，用 `privateCloud.md5` 做 MD5 对账，已在云盘的直接 `skipped_remote`；`needUpload=false` 的补建单独记为 `linked`，不计入 `uploaded` 和字节数；进程 stdout/stderr 写到 `app.out`，`app.log` 只由日志 handler 写，避免重复。
- 0.3.35 起加固云盘清理的非 VIP 判定。`_parse_cloud_item` 从 `privilege/simpleSong/song/privateCloud` 提取 st，并解析任意层级的 `noCopyrightRcmd` 提示；`_load_details` 对所有有公开 id 的条目都调用 `song_details`，用 `privileges` 中的 fee/st 覆盖列表字段。`scan_cloud` 将 `st<0` 或带版权提示的条目标记为 `copyright_blocked=True`，此类条目不进入 `non_vip`；扫描结果新增 `copyright_blocked_count` 与 `copyright_blocked_bytes`，界面显示“无版权/灰色（保留）”，选择非 VIP 时只会勾选 `non_vip` 且未被阻塞的条目。
- 0.3.34 起新增云盘清理（Web 设置页）。`CloudClient.cloud_delete(song_id)` 调用 `POST /weapi/cloud/del`（代码路径 `/api/cloud/del`），body 为 `{"songIds":["<云盘条目 songId>"]}`，逐个删除；200 成功，301/302 抛 AuthError，405/429 抛 RateLimitError，其他 code 抛 ApiError。`CloudClient.song_details(ids)` 按 200 个一批调用 `POST /weapi/v3/song/detail`，body 为 `{"c":"[{\"id\":123}]"}`，读取 `songs` 与 `privileges`，合并得到每首的 `fee` 和 `st`。`cloud_clean.scan_cloud` 从云盘列表提取云盘 songId、公开曲库 id、md5、名称、艺术家、专辑、大小；按 md5 标出完全重复，按 `(name, artist)` 标出同名但内容不同的版本（保留最小 songId），并按公开曲库 `fee=0 && st>=0` 标记非 VIP；无法取得公开 id 或权限字段的条目不算非 VIP。`POST /api/cloud/cleanup/scan` 只读返回列表与可释放空间；`POST /api/cloud/cleanup/delete` 接收 `{"song_ids":[...]}`，同步运行中返回 409。删除成功后，若某 md5 在云端已无剩余副本，调用 `state.mark_cloud_skipped_by_md5` 把本地记录状态改为 `cloud_skipped`；同步的快速跳过分支会跳过未变化的 `cloud_skipped` 本地文件，防止清理后又被上传。
- 0.3.33 起下载判重改为纯文件名。`Syncer._name_key(value)` 取 `Path(value).name`；后缀属于 `_DOWNLOAD_SUFFIXES` 时取 stem；去掉末尾的 `" (数字)"`；最后 `strip().casefold()`。`Syncer._local_names` 由扫描到的所有本地音频文件名和下载目录直接子文件名构建。`_download_missing` 在请求下载地址前用 `_download_base(info, song_id)` 生成 base，若 `_name_key(base)` 已在 `_local_names` 中，则 `stats.download_skipped += 1`，记录 `download_skipped`，detail 为“本地已有同名文件（按文件名跳过，不比较 MD5）”，并跳过该云端条目。这样同名但 MD5 不同的专辑版本不会重复下载；只有文件名为新时才请求下载地址。`_download_existing` 原有的按同内容 MD5 查找仍保留，作为额外保护。
- 0.3.32 起修复两处下载问题。其一，撤销 0.3.31 将 `download_dir` 自动加入 `scan_exclude_dirs` 的行为：下载目录可能正是音乐库，自动排除会让扫描结果为 0、本地歌曲被误判为云端独有；现在只排除用户 `exclude_dirs` 和 `post_sync_action=move` 的 `move_target`。已下载文件仍由 state 记为 `uploaded`，被扫描到也不会重复上传。
  其二，`_download_base` 不再无条件拼接歌手：先取 `info["name"]`，若其后缀属于 mp3/flac/m4a/ape/wav/ogg 则去掉扩展名并视为完整文件名，直接 `sanitize_filename` 后使用；否则若名称已含 `" - "` 也直接使用；只有纯标题且没有分隔符时才拼 `f"{artist} - {name}"`。这避免“肖倾月 - 做恋人还是朋友.mp3”被下载成“肖倾月 - 肖倾月 - 做恋人还是朋友.mp3”。
- 0.3.31 起修复重复下载：`_download_missing` 在计算 pending 前调用 `_index_local_files(files)`，对所有扫描到的本地音频补算或读取 state 中的 MD5，包括因 `min_size`、`upload_extensions`、`max_upload_size` 提前 return、原先没有写入 `_local_md5` 的文件；`_local_md5` 与 `_local_paths` 在每轮 `run_once` 开头清空。
  下载前用 `_download_existing(root, base, None, md5, size)` 在下载目录中查找同内容文件，接受 `stem == base` 或 `base + " (数字)"`、后缀在 mp3/flac/m4a/ape/wav/ogg 内，并校验大小与 MD5；命中则 `download_skipped += 1`、记录 `download_skipped`，不再请求下载地址。只有未命中才调用直链/回退接口并生成目标文件名。
  统计新增 `download_skipped`，运行摘要显示“下载跳过已存在 N 首”。
- 0.3.30 起新增 `download_dir`（绝对路径；空值仍用 `music_dirs[0]`，不存在时 `mkdir(parents=True, exist_ok=True)`），对应环境变量 `NCM_CLOUD_SYNC_DOWNLOAD_DIR` 与 Web 设置同名字段。下载时优先调用云盘专用 eapi 直链 `POST https://interfacepc.music.163.com/eapi/cloud/dowonload`，业务参数为 `{"songId": "<云盘条目 songId>"}`（字符串），使用完整登录 Cookie；响应兼容 `data` 对象、`data` 数组每项或顶层，依次读取 `url/downloadUrl/playUrl`（必须以 http 开头）、`type/ext`、`size`、`br`（大于 10000 时除以 1000）。
  直链 `301/302` 抛 `AuthError`，`405/429/-460/-462` 抛 `RateLimitError`，非 200 或无 URL 抛 `ApiError`；其他异常会回退到 `/weapi/song/enhance/player/url/v1` 与旧播放地址接口。两条路径都无 URL 才记 `download_failed`。该接口改善未匹配公开曲库或公开曲库受版权/VIP 限制的云盘文件，但不绕过账号授权。
- 0.3.29 起新增“下载云端独有歌曲”（`download_missing`，默认 `false`，环境变量 `NCM_CLOUD_SYNC_DOWNLOAD_MISSING`，Web 设置同名字段）：开启后 `_load_cloud` 改用 `cloud_song_index()` 一次取得 `md5 -> {song_id,name,artist,album,size}`，并把本次扫描到的本地 MD5 记入 `_local_md5`；上传循环结束后对云端有、本地没有的 MD5 逐个下载到第一个音乐目录。
  下载地址优先 `POST /weapi/song/enhance/player/url/v1`（`ids=[songId]` 的 JSON 字符串、`level=standard`、`encodeType=flac`），无 URL 时回退 `POST /weapi/song/enhance/player/url`（`ids`、`br=999000`）；只接受 `code=200` 且 `data[0].url` 非空，`301/302` 抛 `AuthError`，`405/429` 抛 `RateLimitError`。
  文件先写 `<name>.part` 再原子替换，写完用本地 MD5 与云盘 MD5 比对，不一致删除文件并记 `download_failed`。扩展名优先取响应 `type`（mp3/flac/m4a/ape/wav/ogg），否则取 URL 后缀，未知回退 `.mp3`。统计新增 `downloaded/download_failed/bytes_downloaded`，运行摘要显示“下载云端 N 首（失败 X）”。该功能只补齐本地文件，不修复 OpenList 的 `/api/linux/forward` 502。
- 0.3.28 起补全增强：文件名同时按“歌手 - 歌名”和“歌名 - 歌手”两种顺序生成搜索词；`POST /weapi/cloudsearch/pc` 返回的每条普通歌曲之外，若含 `originSongSimpleData` 还会追加一个 `origin=True` 的原曲候选（读取 `songId/name/artists/albumMeta`），匹配时优先采用原曲信息。统计新增 `metadata_checked/metadata_skipped/metadata_not_found/metadata_failed`，运行摘要显示“元信息检查 N 首（补全 X，未匹配 Y，失败 Z）”；未匹配会写 INFO 日志，写入/接口异常写 WARNING。补全仍只发生在准备上传且缺标签的文件上。
- 0.3.27 起新增 `metadata_fill`（默认 `true`，环境变量 `NCM_CLOUD_SYNC_METADATA_FILL`，Web 设置同名字段）：上传前用 `POST /weapi/cloudsearch/pc`（`s` 查询词、`type=1`、`limit<=30`、`offset=0`）搜索，只补 `title/artist/album` 中缺失的字段，已有标签不覆盖；查询词由文件名清理出标题/艺术家后拼接，标题必须匹配、艺术家参与打分，不可靠匹配不写。写标签用 mutagen，写后重新 `stat` 并重算 MD5，再走容量/上传流程；已在云端、`up_to_date` 的文件不会因补全被重新上传。接口失败只记日志并继续上传，统计新增 `metadata_filled`。
- 0.3.27 起同步后 delete/move 会处理同目录同名 `.lrc` 歌词（大小写不敏感，优先精确同名大小写）：delete 先删歌词再删音频，move 先移动歌词再移动音频并在目标冲突检查中同时避开音频和歌词，移动后歌词使用音频最终文件名；音频移动失败会回滚歌词。没有歌词、歌词删除/移动失败按原有 `post_action_failed` 记录，不影响上传结果。
- 0.3.26 起签到记录增加 `signin_backend=cloud_shell`；升级后若当天已有 0.3.24 及更早版本写入的 `success/already` 且没有该标记，`signin_status` 按未签到返回，允许手动或自动用新接口重签一次。
- 0.3.25 起签到改用云贝中心接口 `POST /weapi/pointmall/user/sign`：旧 `GET /api/point/dailyTask?type=1` 即使返回 200 也不会在 App 云贝中心产生记录，已移除；`data.sign=true` 为成功，`data.sign=false` 或 `-2` 为已签到，仅 `code=200` 成功，`code=-1` 或缺少 `data.sign` 抛 `ApiError`。成功后调用 `/weapi/point/today/get` 读取 `data.shells` 作为今日云贝。移除 0.3.24 的桌面/手机双签与 `signin_mobile`，旧配置该键会被忽略；`signin_details` 只保留一条“云贝中心”。连续签到奖励（`/weapi/pointmall/user/sign/config` + `/weapi/pointmall/user/sign/lottery/get`）不自动领取，需在 App 手动领。
- 0.3.24 起（0.3.25 起移除，改为云贝中心单接口）每日签到可同时签手机端：新增 `signin_mobile`（默认 `true`，环境变量 `NCM_CLOUD_SYNC_SIGNIN_MOBILE`，Web 设置同名字段）。一次签到先调用 `type=1`（桌面端），开启后再调用 `type=0`（手机端）；两端任务独立，已签到端返回 `-2` 记 `already`，不会重复领取。state meta 新增 `signin_details`（JSON 数组，每项含 `platform` / `label` / `signin_type` / `status` / `message` / `points`）；`signin_points` 为两端本次成功之和。两端都成功/已签到记 `success` / `already`，一端成功一端失败记 `partial`，两端都失败记 `failed`；自动模式遇到 `partial` / `failed` 当天不重试，手动可重试。`signin_status` 返回 `details`。
- 0.3.23 起签到随机窗口可配置：`signin_window_start` / `signin_window_end`（默认 `08:00` / `23:00`，格式 `HH:MM`，开始必须早于结束），环境变量 `NCM_CLOUD_SYNC_SIGNIN_WINDOW_START` / `NCM_CLOUD_SYNC_SIGNIN_WINDOW_END`，Web 设置同名字段。`signin_status` 返回配置的 `window_start/window_end`；state meta 新增 `signin_target_window`（窗口签名 `HH:MM-HH:MM`），同日窗口不变才复用 target，窗口变化会重抽。自动签到仍只在该范围内随机一次，手动签到不受限制。
- 0.3.22 起设置页的 `dailySignin` 复选框会按 `GET /api/status.settings.daily_signin` 回填（此前只保存不回显）；手动签到按钮移到首页账号栏 `headerSignin`，未登录时隐藏，成功/已签到后显示“今日已签到”并禁用，`POST /api/signin` 后端逻辑不变。
- 0.3.21 起 Web 签到按钮在成功/已签到后变为“今日已签到”并禁用；请求进行中显示“签到中…”并忽略重复点击。服务端仍以 state 中的当天签到状态去重，不会重复请求签到接口。
- 0.3.20 起每日签到改为随机时刻：每天在本地时间 08:00–23:00 内随机抽取（分钟 1–59，避开整点），目标写入 state meta 的 `signin_target`，同一日期不会重抽；Web 调度线程和 `daemon` 每 60 秒检查一次，到点且未签到才请求，与同步间隔解耦，错过时刻后下一次检查补签。`signin_status` 返回 `target/window_start/window_end`，`POST /api/signin` 手动签到忽略随机时刻（0.3.23 起窗口可由 `signin_window_start/end` 配置）。
- 0.3.19 起（0.3.25 起改用云贝中心接口，旧 `dailyTask` 不再使用）新增 `daily_signin`（默认 `false`，环境变量 `NCM_CLOUD_SYNC_DAILY_SIGNIN`，Web 设置同名字段）；开启后每轮 `run_once` 在 `_load_cloud` 后、`_preflight` 前尝试调用（0.3.20 起还要等到当天随机时刻） `GET https://music.163.com/api/point/dailyTask?type=1` 签到，每天最多自动尝试一次，失败只记日志、不影响同步。返回 `-2` 视为已签到，`301/302` 视为登录失效，`405/429` 按限流处理。签到结果写入 state meta 的 `signin_date/signin_status/signin_message/signin_points/signin_at`，`GET /api/status` 返回 `signin`，`POST /api/signin` 可手动签到；签到只领取云贝，不增加云盘空间。
- 0.3.18 起同步后处理只对本次上传成功（`uploaded`）或补建云盘条目成功（`linked`）的文件执行；`up_to_date`、`skipped_remote`、`remote_exists` 不再触发 delete/move，避免开启删除后误删已同步的旧文件。移动目录输入框补齐文本输入样式。
- 0.3.17 起 `move_target` 可以位于音乐目录内的子目录：该目录会通过 `Config.scan_exclude_dirs` 自动加入扫描排除，归档文件不会被再次扫描或移动；`move_target` 仍不能等于任一音乐根目录。Web UI 提示同步更新。
- 0.3.16 起新增同步后处理配置 `post_sync_action`（`none`/`delete`/`move`，默认 `none`）、`move_target`（move 时必填，绝对路径、不能位于音乐目录内，不存在会自动创建；0.3.17 起允许音乐目录内子目录并自动跳过扫描）和 `check_missing`（默认 `true`）；若未显式配置 `check_missing` 且 `post_sync_action != none`，默认改为 `false`。环境变量为 `NCM_CLOUD_SYNC_POST_SYNC_ACTION`、`NCM_CLOUD_SYNC_MOVE_TARGET`、`NCM_CLOUD_SYNC_CHECK_MISSING`，Web 设置返回和保存同样的三项。同步成功且确认云盘已有该 MD5 后，delete 删除本地文件并记 `deleted`，move 移动到 `move_target` 并记 `archived`；失败只记 `post_action_failed`，不影响上传结果（0.3.18 起仅本次上传/补建的文件）。`check_missing=false` 时跳过缺失检查，`/api/status.stats.missing` 归零，`GET /api/files?kind=missing` 返回 `disabled=true,total=0`。缺失语义改为只相对于云盘：云盘仍有该 MD5 且本地不存在才记 `missing`；本地和云端都没有的记录改记 `deleted`，不计缺失。`GET /api/permissions/check` 移除 `commands`，新增 `guidance[]`，改为引导在飞牛文件管理中授权。
- 0.3.15 起通知标题品牌改为“NCM 云盘同步”，DingTalk 默认 `keyword` 改为 `NCM`；读取配置时只把旧默认值“网易云”迁移为 `NCM`，其他自定义关键词不变。
- 0.3.14 起同步的 `up_to_date` 快速路径会校验记录中的 MD5 是否仍在云盘列表；不在时记录日志并走完整对账/上传流程，避免云盘条目被删除或替换后永久跳过。
- 0.3.13 起 `missing_candidates(..., include_missing=True)` 会重新检查已标记 `missing` 的记录：若同一 MD5 出现在新路径，旧记录改为 `moved` 并计入 `stats.moved`，不再重复计入 `missing`；仅有移动的运行也会保留。
- 0.3.12 起通知默认跳过空跑：`success` 事件在 `uploaded + linked == 0` 时不发送，配置新增 `notify_empty`（默认 false，环境变量 `NCM_CLOUD_SYNC_NOTIFY_EMPTY`）；失败、暂停、终止不受影响。DingTalk 未配置 `keyword` 时默认“网易云”，通知标题改为“网易云云盘任务…”。文件移动后旧记录状态改为 `moved`，新路径按 MD5 复用，不计入 `missing`。
- 0.3.11 起新增 `GET /api/files?kind=uploaded|pending|missing|skipped&limit=`，返回 `{kind,total,items,counts}`；`items[]` 含 `path/name,size,status,kind,song_id,duplicate_of,last_error,updated_at`。若最近一条运行是 `mode=scan`，`kind=pending` 改用该 run 的 `to_upload` 明细，并返回 `source=scan,run_id,finished_at`，保证与 `pending_scan` 数量一致。`StateStore.finish_run(..., keep=False)` 会删除该 run 和 run_items；同步仅在有上传、补建、失败、缺失或待续时保留，仅扫描仅在有待上传、失败、云端独有或本地重复时保留。
- 0.3.10 仅整理文档与更新日志，无协议变化。
- 0.3.9 起云盘容量来自 `/api/v1/cloud/get` 顶层 `maxSize`（总字节）、`size`（已用字节）、`count`（歌曲数），由 `parse_cloud_capacity()` 解析为 `supported/total_bytes/used_bytes/free_bytes/percent/songs`；字段缺失时 `supported=false`，不把 0 当已满。新增 `GET /api/capacity`，只请求一页 `limit=1` 读取容量，不拉取全部歌曲。`Syncer` 在云盘列表加载后记录容量，每个文件上传前用 `total_bytes - used_bytes - bytes_uploaded` 校验；空间不足时该文件标记失败并记录“云盘剩余空间不足”，不调用上传接口。
- 0.3.8 修复 0.3.7 的启动回归：`web.py` 丢失 `if __name__ == "__main__": raise SystemExit(main())`，`python -m ncm_cloud_sync.web` 只导入模块后退出 0，应用中心报“Web 服务启动失败”；已恢复入口并新增 `tests/test_web.py::test_web_module_entrypoint` 回归测试。
- 0.3.7 起新增 `GET /api/permissions/check`：只读检查当前 `music_dirs` 中配置扩展名的音频文件，返回 `ok/user/files/dirs/unreadable_files/unreadable_dirs/samples/directories/truncated/limit/commands/notes`（0.3.16 起移除 `commands`，新增 `guidance`，见上）；`directories[]` 含 `path/exists/readable/files/dirs/unreadable_files/unreadable_dirs/truncated`；`commands` 为去重后的 `setfacl` 修复命令，不会执行。单次最多 200000 个文件、30 秒，超限时 `truncated=true`。
- 0.3.7 起 `/api/status` 新增 `pending_scan`：最近一条运行记录为 `mode=scan` 时返回 `{run_id,finished_at,to_upload,incomplete}`，否则为 `null`；Web 概览「待处理」优先显示该 `to_upload`，不写 `files` 表。
- 0.3.6 修复 `CloudClient.preflight()`：`cloud_song_md5_map()` 的 value 是 songId（int），旧代码按 dict 调 `info.get("size")` 会抛 `'int' object has no attribute 'get'`，导致每轮同步在预检阶段中止。现在兼容 `md5 -> songId` 与 `md5 -> 元数据 dict` 两种映射。
- 0.3.5 起移除 `dry_run` / 演练（与仅扫描重叠），同步模式只剩 `sync` 和 `scan`；每轮上传前调用新增的 `CloudClient.preflight()`：检查 `login_status()`、读取云盘列表并调用一次 `/api/cloud/upload/check`（不申请 whale token）。预检失败时本轮直接中止、`stats.error` 记录“上传前接口检查失败：…”，运行记录写入错误，`notify_run` 会把 `stats.error` 视为失败事件推送；云盘列表读取失败也不再用空映射继续，避免重复上传。旧历史里的 `mode=dry_run` 和 item kind `planned` 仅保留只读展示兼容。
- 0.3.4 起 `runs` 新增 `mode`（sync/scan）和 `stats_json`，新增 `run_items` 表保存逐文件结果（kind/path/name/detail/size，按 run 索引）；`POST /api/sync` 支持 `{"scan_only": true}`，只读扫描、不写 `files`、不上传、不发通知；`GET /api/runs/<id>?kind=&limit=&offset=` 返回 `{run,counts,items,total,limit,offset,kind}`，`limit` 1–500，记录不存在返回 404；`/api/status` 的 `runs[].mode`/`runs[].stats` 可直接读取；`finish_run` 清理旧记录时先删对应 `run_items`，历史仍只保留 5 次。
- 0.3.3 起 `/api/status.stats` 新增 `problems_total`（失败 + 无权限）；`GET /api/problems` 默认 `kind=all`，每行新增 `kind`（failed/permission）。最近一次运行统计新增 `processed`、`cloud_songs`、`scan_unsupported`、`scan_excluded`、`scan_unreadable`、`scan_missing_roots`、`unsupported_extensions` 和 `filtered`；`scanned` 改为本地候选数，实际处理数看 `processed`。
- 0.3.2 起 `runs` 表只保留最近 5 次执行记录，`finish_run` 写入后自动删除更早行；`GET /api/runs?limit=` 返回记录（limit 上限 5），`/api/status` 也带 `runs`。`app.log` 单文件 2 MB、保留 2 个备份，`/api/logs` 返回 `log_files`（path/exists/size）和 `log_limit_bytes`。

## 14. 参考

- [Binaryify/NeteaseCloudMusicApi](https://github.com/Binaryify/NeteaseCloudMusicApi)
- [lulu-ls/cloud-uploader](https://github.com/lulu-ls/cloud-uploader)
- [Binaryify/NeteaseCloudMusicApi#1851](https://github.com/Binaryify/NeteaseCloudMusicApi/pull/1851)
- [SPlayer-Dev/ncm-api-rs](https://github.com/SPlayer-Dev/ncm-api-rs)：eapi 加密、header 构造参考
- [SPlayer-Dev/SPlayer-Next](https://github.com/SPlayer-Dev/SPlayer-Next)：eapi 云盘写入参考
- [HyPlayer/HyPlayer.NeteaseProvider](https://github.com/HyPlayer/HyPlayer.NeteaseProvider)：鲸鱼 token + musicupload info/v2 + objectKey 的当前参考
- [magic-akari/ncm_api](https://github.com/magic-akari/ncm_api)：musicupload info/v2 的另一份实现