# ConfigMap 挂载读一致性排查页

复现并定位「Kubernetes 更新 ConfigMap 后，网关重读配置却继续使用旧路由」。
页面用真实文件在本机卷上复刻两种挂载的读法：

| 挂载方式 | 本仓库中的实现 | 读到的内容 |
| --- | --- | --- |
| 目录挂载（ConfigMap 整体挂载） | `runtime/volume/`：`data-<代次>-<摘要>/` 目录 + `..data` 符号链接，各表是 `routes.json -> ..data/routes.json` 的链接 | **每次打开都重新解析 `..data`**，可能在两表之间跨代 |
| `subPath` 固定挂载 | `runtime/pinned/routes.json`：Pod 启动时对卷中文件做硬链接（退化时为整文件拷贝） | **只在 Pod/容器重建时刷新**，卷更新后仍读旧文件 |

两者都落在本地卷的真实文件上，没有内存模拟。

## 快速开始

### 本机直接跑

```bash
pip install -r requirements.txt
CONFIG_ROOT=./runtime uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://127.0.0.1:8000/
```

### Docker Compose

```bash
docker compose up -d --build gateway     # 网页在 http://127.0.0.1:8000/
./scripts/demo.sh                        # 自动建栈、跑完整脚本、结束后清理
./scripts/demo.sh --keep                 # 跑完保留栈，方便手点
./scripts/demo.sh --down                 # 清理栈与 ./runtime
```

Compose 把 `./runtime` 整体绑进容器 `/data`，所以宿主机上可以直接
`ls -l runtime/volume`、`readlink runtime/volume/..data` 观察换链。

## 页面能做什么

1. **发布配置**：「发布下一代」由服务端生成第 N+1 代的路由表与上游表；
   也可以在两个文本框里填自定义表后「按此内容发布」。发布是原子换链：
   先写完整目录，再 `rename` 新的 `..data` 链接。
2. **按目录挂载读两张表**：点「开始读取」读完 `routes.json` 后**暂停**，
   此时照常发布；再点「继续」读 `upstreams.json`。两张表必须同代
   （代次号、各自表摘要、共享代次摘要、合并摘要四项一致），否则返回
   409 并提示重试，不会把半新半旧的两张表拼给调用方。
3. **按 subPath 固定挂载读路由表**：卷更新后固定文件代次落后，页面提示
   「请重建挂载」；点「重建挂载」后应读到新文件（代次与卷一致）。
4. **故障注入**（演示用，`ALLOW_FAULT_INJECTION=0` 可关）：把 `..data`
   指向故意损坏的副本 —— 上游表截断、上游表缺失、两表不同代 —— 验证
   读取方会拒绝并提示重试，而不是悄悄用半份配置。
5. **整表快速读取（自动重试）**：`/api/read/atomic` 的按钮版本，一次读完
   两张表；若中途发布导致跨代，服务端原地重读最多 3 次，仍不行才报
   「请重试」。这是网关应采用的读法。
6. **组合挂载演练（基础源 + 站点覆盖 → 同一挂载目录）**：详见下一节。

## 组合挂载演练：基础配置 + 站点覆盖

站点网关在**同一个挂载目录** `runtime/combined/` 里读基础配置和站点覆盖。
页面顶部「组合挂载演练」卡片可以完整操作这件事，全部是真实文件与真实换链：

| 角色 | 磁盘位置 | 发版方式 |
| --- | --- | --- |
| 基础源 base | `runtime/volume/`（沿用现有卷与 `..data` 代次布局） | 「发布下一代」，与原演练共用 |
| 覆盖源 override | `runtime/override/ov-NNNNNN-<摘要>/` + `..data` | **独立发版**；一次可以只含 `routes` 或 `upstreams` 一张表，也可以发 `{}` 空版本（= 撤下全部覆盖） |
| 映射 mapping | `runtime/mapping.json`（带 `revision`） | 页面表格编辑四个槽位的挂载相对路径与是否必需，保存即生效并自动投影 |
| 组合投影 | `runtime/projections/proj-NNNNNN/` | 每次投影写一棵完整的**真实文件**树，再原子换链 `runtime/combined -> projections/proj-N` |

规则与页面/接口行为一一对应：

- **同路径覆盖优先**：base 与 override 的同一槽位（或任意两槽位）映射到同一
  挂载路径时，投影只放覆盖源文件，并在来源列标出 `覆盖源 第 N 代`。
- **撤下覆盖 → 回落基础**：覆盖槽位是可选（`required=false`）且新的空版本不
  再提供该文件时，同一路径重新放入基础文件。
- **全可选且未提供 → 移除路径**：某个挂载路径对应的所有槽位都不要求必需、
  且没有任何来源提供文件时，整卷里不会出现该路径（连父目录也不会建），
  页面在「已移除路径」中列出它。
- **缺少必需文件**：任一 `required=true` 槽位在其来源版本里找不到文件，投影
  失败，错误给出 `missing_required_file`、挂载路径、槽位与期望的源文件路径。
- **同源目标路径不得相同**：同一来源的 routes / upstreams 必须映射到不同路径，
  否则报 `duplicate_target_same_source` 并列出路径与槽位。
- **文件占用另一文件的父目录**：例如 `gw-file` 与 `gw-file/upstreams.json`
  同时要落地，报 `parent_directory_occupied`，并把两条相关路径都列出。只有
  真正会落地的文件参与这项检查；按上一条会被移除的可选路径不会误报。
- **非法路径**：绝对路径、含 `..` 越界、反斜杠 / NUL 字符分别报
  `invalid_path` / `unsafe_path`。
- **投影失败保留原挂载**：任何投影错误都不会移动当前 `combined` 链接，页面
  红字提示「原挂载仍为投影第 M 代」，已发布的 base / override 源版本照常
  保留；修正映射后保存或点「重新生成投影」即可。
- **并发发版对应一致三元组**：base 发布、override 发布、映射保存以及
  「写整卷 + 换链」全部在同一把可重入锁内完成。每条投影记录都固化
  `(base_generation, override_generation, mapping_revision)` 与每个文件的
  来源 / 来源代次 / 摘要；并发两源发版后，最后一次切换的三元组必然等于当时
  已生效的最新源版本与映射，历史记录中的三元组单调、无空洞，且每个投影文件
  的摘要都能在它声明的来源版本目录里核对一致。

宿主机上可以直接观察整卷切换：

```bash
ls -l runtime/combined                 # combined -> projections/proj-00000N
find runtime/projections/proj-00000N   # 全是真实常规文件，不是符号链接
cat runtime/mapping.json               # 当前映射版本
ls -l runtime/override/..data          # 覆盖源当前版本
```

页面还提供「以网关方式读取组合挂载」：服务端穿过当前 `combined` 链接逐个读
真实文件、重算摘要并展示表内容；底部有最近 30 条投影 / 切换记录。

## 演示脚本做了什么

`scripts/scenario.py`（`demo.sh` 在容器网络里调用它）逐项检查并打印：

1. 读路由表后暂停（记录代次与摘要）；
2. 暂停期间发布下一代；
3. 此时读 subPath 固定挂载 → 固定文件仍是旧代，卷已是新代，`stale=true`，
   提示重建挂载；
4. 暂停期间重建固定挂载 → 固定文件追平新代，`stale=false`；
5. 继续读取 → 仍返回 409 `generation_changed`（重建挂载救不了已经开始的
   半读），提示重试，并给出两张表各自的代次；
6. 重试一次 → 两张表同代，返回路由与上游；
7. 注入「上游表截断」后读取 → 期望 409、`retryable=true`、提示重试；
   清除注入后重新读取成功；
8. 组合挂载：发布只含路由表的覆盖版本 → 同路径路由来自覆盖源第 1 代、
   上游仍来自基础源，`/api/combined/read` 摘要全部一致；
9. 撤下覆盖（发空版本）→ 同路径回落到基础文件；
10. 分别保存「缺必需覆盖文件」与「文件占父目录」映射 → 投影失败并指出
    `routes.json` 或 `gw-file` / `gw-file/upstreams.json`，原投影代次保留；
11. 恢复默认映射 → 投影重新健康，两条默认路径都来自基础源。

任何一项不符合预期，脚本以非零码退出。脚本按当前源代次取相对值，可对同一
实例重复运行（页面级 `ui_check.js` 仍要求全新空实例）。

## API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 卷/固定挂载当前代次、两表是否同代、过期警告 |
| POST | `/api/publish` | 发布下一代，可带 `routes` / `upstreams` |
| POST | `/api/read/begin` | 读路由表并创建暂停中的读取会话 |
| POST | `/api/read/{id}/continue` | 读上游表并校验同代；不一致返回 409 |
| POST | `/api/read/atomic` | 不暂停读法：失败自动重试最多 3 次，避免混用 |
| GET | `/api/subpath` | 读固定挂载，返回是否落后于卷 |
| POST | `/api/subpath/rebuild` | 重建固定挂载（相当于重建 Pod） |
| GET | `/api/tables` | 原始两张表 + 固定文件，便于页面外复现 |
| GET | `/api/combined/state` | 组合挂载：映射版本、两源代次、当前投影记录（每文件来源/代次/摘要）、缺失路径、错误与切换历史 |
| GET | `/api/combined/read` | 穿过 `combined` 链接实读全部挂载文件，重算摘要并返回表行 |
| PUT | `/api/combined/mapping` | 保存四槽位 `{path, required}` 映射（映射版本 +1）并立即投影；投影失败时响应体带 `projection_error`，旧挂载保留 |
| POST | `/api/combined/mapping/reset` | 恢复默认同名映射并重新投影 |
| POST | `/api/combined/reproject` | 按当前源与映射重新生成整卷（失败返回 409 与结构化路径错误） |
| POST | `/api/overlay/publish` | 覆盖源独立发版，body 可只含 `routes` 或 `upstreams`，都省略/为 null 即空版本 |
| POST | `/api/overlay/withdraw` | 发布空覆盖版本，撤下全部覆盖文件 |
| POST | `/api/debug/inject-torn` | 故障注入：`truncated` / `missing` / `stale_mix` |
| POST | `/api/debug/clear` | 清除注入，恢复到最新完整代次 |

错误响应统一为 `{"detail": {"code", "message", "retryable", ...}}`；跨代/读不全
都是 `409` + `retryable: true`，客户端据此重试即可。

## 配置项

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `CONFIG_ROOT` | `./runtime` | 状态目录，包含 `volume/`、`pinned/`、`override/`、`projections/`、`combined` 与 `mapping.json` |
| `PIN_NAME` | `routes.json` | 被 subPath 固定的文件名 |
| `SESSION_TTL_SECONDS` | `1800` | 暂停中的读取会话存活时间 |
| `REPIN_ON_START` | `1` | 进程启动时重建固定挂载（等价于新建 Pod） |
| `ALLOW_FAULT_INJECTION` | `1` | 是否开放演示用故障注入接口 |
| `HOST_UID` / `HOST_GID` | `1000` / `1000` | Compose 中容器运行用户；`demo.sh` 会自动填入当前用户，保证 `./runtime` 归属正确 |

## 测试

```bash
python3 -m pytest tests/ -q          # 28 项 API / 文件层 / 并发一致性测试
BASE=http://127.0.0.1:8000 python3 scripts/scenario.py   # 端到端脚本（HTTP，64 项断言）

# 页面级（jsdom 驱动真实页面脚本，54 项检查；需全新实例，空 CONFIG_ROOT）
mkdir -p /tmp/uitest && (cd /tmp/uitest && npm install jsdom@26)
JSDOM_PATH=/tmp/uitest/node_modules/jsdom BASE=http://127.0.0.1:8000/ \
  node tests/ui/ui_check.js
```

Compose 配置可用官方 schema 校验：

```bash
curl -sLO https://raw.githubusercontent.com/compose-spec/compose-spec/master/schema/compose-spec.json
python3 -c "import json,yaml,jsonschema;jsonschema.validate(yaml.safe_load(open('docker-compose.yml')),json.load(open('compose-spec.json')));print('ok')"
```

## 结论：为什么网关会继续用旧路由

- **目录挂载**下，每张表都是 `..data` 的链接，**每次 `open` 重新解析**。
  网关先把两张表分别读进内存；如果两次打开之间发生发布，就会拿到
  一旧一新的混合结果（旧路由 + 新上游，或反之）。正确做法是整份读完后
  用代次/摘要校验，不一致就整份重读，而不是逐表刷新。
- **subPath 固定挂载**下，容器看到的是 Pod 启动时绑定的那个文件 inode，
  ConfigMap 更新（换 `..data`）不会改变它；即便 kubelet 清理了旧目录，
  已绑定的 inode 仍存活。所以**必须重建 Pod/容器（或改用目录挂载）**才能
  读到新文件。
