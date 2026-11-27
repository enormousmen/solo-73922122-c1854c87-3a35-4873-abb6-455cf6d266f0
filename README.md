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
   清除注入后重新读取成功。

任何一项不符合预期，脚本以非零码退出。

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
| POST | `/api/debug/inject-torn` | 故障注入：`truncated` / `missing` / `stale_mix` |
| POST | `/api/debug/clear` | 清除注入，恢复到最新完整代次 |

错误响应统一为 `{"detail": {"code", "message", "retryable", ...}}`；跨代/读不全
都是 `409` + `retryable: true`，客户端据此重试即可。

## 配置项

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `CONFIG_ROOT` | `./runtime` | 卷目录，其中包含 `volume/` 与 `pinned/` |
| `PIN_NAME` | `routes.json` | 被 subPath 固定的文件名 |
| `SESSION_TTL_SECONDS` | `1800` | 暂停中的读取会话存活时间 |
| `REPIN_ON_START` | `1` | 进程启动时重建固定挂载（等价于新建 Pod） |
| `ALLOW_FAULT_INJECTION` | `1` | 是否开放演示用故障注入接口 |
| `HOST_UID` / `HOST_GID` | `1000` / `1000` | Compose 中容器运行用户；`demo.sh` 会自动填入当前用户，保证 `./runtime` 归属正确 |

## 测试

```bash
python3 -m pytest tests/ -q          # 13 项 API / 文件层测试
BASE=http://127.0.0.1:8000 python3 scripts/scenario.py   # 端到端脚本（HTTP）

# 页面级（jsdom 驱动真实页面脚本，29 项检查；需全新实例，空 CONFIG_ROOT）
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
