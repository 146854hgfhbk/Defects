# d4xenv — 环境自描述与稳定化工具包

解决两个问题：

1. **运行时就知道该用什么环境**：每个 case 一份 `environment/manifest.json`，
   把工具链、网络模式、构建开关、隔离需求、预算、随机种子写成机器可执行字段；
   `d4x doctor` 在跑之前逐项探测，不达标直接报 `BLOCKED_ENV`。
2. **让不稳定用例尽量稳定**：网络收敛成 `offline`/`pre_resolve`/`live` 三态、
   依赖走带哈希的快照、固定随机种子、端口动态分配、超时区分 SLOW 与 HANG、
   对 flaky 用例跑 N 次给 pass@1 / pass@N。

## 安装与运行

纯标准库，无第三方依赖（有 `jsonschema` 时会用它做严格校验，没有则用内置结构校验）。

```bash
cd work/d4x/envfix_toolkit
export PYTHONPATH=$PWD

# 1) 为所有 case 生成 manifest（先 dry-run 看摘要）
python -m d4xenv.build_manifests --repo /path/to/Defects
python -m d4xenv.build_manifests --repo /path/to/Defects --write

# 2) 跑之前体检
python -m d4xenv.doctor /path/to/Defects/cases/kotlin --only-blocked
python -m d4xenv.doctor /path/to/Defects/cases --json > doctor.json

# 3) 单测
python -m unittest discover -s tests -v
```

## manifest 长什么样

以 Kotlin 为例（字段经 schema 校验）：

```jsonc
{
 "schema_version": 1,
 "case_id": "KOTLIN-145",
 "language": "kotlin",
 "derived_from": {"case_json_sha256": "…", "builder": "d4xenv.build_manifests@1"},
 "toolchain": {
   "jdk":    {"version": "17", "path_hint": "jdk-17", "probe": "java -version", "expect": "version \""},
   "gradle": {"version": "8.10", "user_home_hint": "gradle-home-separate", "read_only_dep_cache": true}
 },
 "network": {"mode": "offline", "required_hosts": [], "proxy": "forbidden"},
 "build_env": {
   "env": {
     "KOTLIN_DAEMON_JVMARGS": "-XX:-UseParallelGC -Xmx4g",
     "GRADLE_RO_DEP_CACHE": "/home/yifeipei/d4x/gradle-home/caches",
     "ORG_GRADLE_CACHING": "false",
     "ORG_GRADLE_CONFIGURATION_CACHE": "false"
   },
   "forbid": ["systemProp.*proxy*", "org.gradle.caching=true"]
 },
 "isolation": {"container": false, "needs_git_metadata": false, "nofile": 65536},
 "budget": {"compile_s": 5400, "test_s": 1800, "wall_s": 9000, "rss_mb": 4096},
 "determinism": {"seed_env": null, "seed": null, "retries": 0, "flaky_prone": false},
 "checks": [
   {"id": "jdk:17", "kind": "command", "severity": "required",
    "cmd": "/home/yifeipei/d4x/jdk-17/bin/java -version", "expect": "version \""},
   {"id": "gradle:proxy-forbidden", "kind": "env_absent", "severity": "required",
    "expect": "http_proxy,https_proxy,HTTP_PROXY,HTTPS_PROXY"},
   {"id": "disk:free", "kind": "disk", "severity": "required", "expect": "100"}
 ]
}
```

每条 manifest 的每个 `checks[]` 都是**可执行的**，`doctor` 不读文档、只跑探测。

## doctor 的判定

| 状态 | 含义 | 对指标的影响 |
|---|---|---|
| `READY` | 全部 required 检查通过 | 可以跑 |
| `READY_WITH_SHIMS` | required 全过，但有 advisory 警告（如 worktree 需要挂载 gitdir） | 可以跑，但记下 shim |
| `BLOCKED_ENV` | 有 required 失败 | **不跑，不计入模型分母** |
| `UNKNOWN` | 有检查无法评估（缺 docker/超时） | 不跑 |

支持的检查类型：`command`、`docker_image`、`docker_run`、`http`、`file_sha256`、
`symlink`、`git_layout`、`env_absent`、`env_present`、`disk`。

## 错误归因（taxonomy）

`classify(log_text, candidate_lines)` 返回一个 `Attribution`。环境类别
（`ENV_NETWORK` / `ENV_DEPENDENCY` / `ENV_TOOLCHAIN` / `ENV_ISOLATION` /
`ENV_QUOTA` / `ENV_TIMEOUT` / `ENV_DEVICE`）`counts_against_model == False`。

模型归因有一条硬约束：**只有当报错位置落在候选补丁触及的行时，才算模型失败**。
传入 `candidate_lines={"Foo.kt": {42}}` 即可；报错在别的行会归到 `UNKNOWN`，
不会算成模型写错。

## 超时分档（timeout_guard）

`run_guarded()` 边跑边看日志：

- 日志在 `freeze_window_s` 内没有增长 → **HANG**（提前杀掉，不空等）
- 日志一直增长但超预算 → **SLOW**（值得用更大预算重试）
- 正常结束 → **DONE**

判定用"冻结时长是否达到窗口"，而不是"是否出现过一次静止"，避免误杀慢启动的构建。

## 稳定化（stabilize）

- `pin_seed(env, determinism)`：按 manifest 固定 `--seed`，消除测试顺序随机。
- `free_port()`：每次分配一个空闲高位端口，避免固定端口 `eaddrinuse`。
- `repeat_count()` / `RepeatOutcome`：`flaky_prone` 用例跑 N 次，
  同时给 `pass_at_1` 与 `pass_at_n`，并标注 `flaky`。
- `polling_assert()`：轮询到超时，替代 `sleep(1000)` 这种随机器负载漂移的等待。

## 与本次修复的对应关系

| 本次踩的坑 | 本工具包的哪一处挡住 |
|---|---|
| Perl 22 例按 5.36 跑、记成模型编译失败 | `toolchain.image.digest` 检查 → `BLOCKED_ENV` |
| Kotlin 共享 `gradle.properties` 死代理 | `network.proxy=forbidden` 主动清变量 + `build_env.forbid` |
| Kotlin 构建缓存吞掉 JUnit XML | `ORG_GRADLE_CACHING=false` |
| Swift `.git` 指向宿主路径 | `isolation.needs_git_metadata` + `git_layout` 检查 + 挂载 gitdir |
| Swift resolve 遇 `GnuTLS recv error` | `network.mode=pre_resolve` + `ENV_NETWORK` 归因 |
| Perl `sandbox/perl.supp` 悬空软链 | `isolation.needs_absolute_paths` + `symlink` 检查 |
| Elixir 固定端口 `eaddrinuse` | `free_port()` |
| Elixir 随机种子 | `determinism.seed_env` |
| 6 条超时混成一类 | `SLOW` / `HANG` 分档 + 冻结检测 |
| ArkTS UI 时序 | `flaky_prone` + `repeat=3` + `polling_assert` |
