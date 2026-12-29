# cut-v3 测量与复现

从审查分支的独立 worktree 执行。使用现有 `kona-dev` 和容器中既有的 cached L2 合成材料。执行脚本经现有同步入口构建组件，检查容器源码 SHA-256，记录每次试验的组件二进制及 `k0/k1/r0/r1` SHA-256。正确性和性能数据中的 `source_revision` 指向构建时的 HEAD。构建时本轮代码在独立 worktree 中，具体内容以日志中的源码哈希与 `source-diff/measurement.diff` 为准。

```bash
git worktree add --detach /tmp/kona-block-measurement-replay myrepo/codex/block-execution-review-20261229
cd /tmp/kona-block-measurement-replay
out=$(mktemp -d /tmp/kona-block-measurement.XXXXXX)
review=docs/reviews/block-execution-measurement
bash "$review/run-study.sh" correctness "$out/correctness"
bash "$review/run-study.sh" performance "$out/performance" "$out/correctness"
python3 "$review/study-report.py" correctness "$out/correctness"
python3 "$review/study-report.py" performance "$out/performance"
```

两个步骤均要求空闲容器和空闲实验锁。预实验开始前会重跑正确性证据的离线核查。每个试次在容器内建立新的双端进程和连接，试次内部的预热与正式测量共用连接与线程池。网络统一使用 `Scripts/container-network.sh` 的 serialized 配置，试次保留整形、队列、offload 及清理记录。运行脚本可直接查看完整参数和顺序。默认一个试次一对进程，故每个原始试次目录的内部编号从 1 开始。全局位置与重复编号见 `performance/schedule.csv`。

## 单项复现示例

```bash
python3 Scripts/run-cut-v3-bench.py --n 1024 --k 5 --block-sizes 256,256,256,256 \
  --profile super-dc --scopes topk --chunking off --block-backend dcf \
  --block-execution parallel --cores-per-party 2 --p0-cpus 0,4 --p1-cpus 2,6 \
  --measurement performance --warmup 1 --output "$out/parallel2-example"
```

- A 使用 `--block-execution isolated`。B 使用 `--block-execution fused`。C 使用 `--block-execution parallel` 和默认每方一核。D 使用上面列出的双核配置。
- 单核固定 P0=0、P1=2。双核额外分配 P0=4、P1=6。来宾 SMT 同胞分别是 0/1、2/3、4/5、6/7。宿主物理核心映射及 P/E 类型无法从 WSL 来宾证据确认。双核属于探索性对照。
- 显式块模式默认 `--measurement validation --warmup 0`。Validation 保存逐层 DCF 和 SCS 快照，正式计时后逐层验证。Performance 的逐层快照容器保持未构造，使用无快照回调，逐层证据标记 `SKIPPED`。两者均在计时后揭示并核对完全相同的最终候选、顺序、排名、掩码及 Top-k。
- `--warmup 1` 在同一进程内复制初始份额到独立预热数组。预热结束后重置 DCF 和执行器计数，双端同步后启动正式窗口。通信计数取窗口差值。预热输出留到正式计时后核查，预热时间和计数单列。
- 校验历史 terminal-only 快照的四组排除项为单块与不等长多块各自的 chunking on/off。这批快照依赖先前工作区里的 terminal 入口与候选快照功能。复测中的完整 Top-k 仍执行并核对 PCM 末端。
- 组件限定手工布局、合成输入、缓存 L2 测试材料、块阶段 DCF 和 chunking off。Parallel 范围为块阶段 DCF 本地求值和结果修正。SCS、PCM、投票、距离计算沿用原有执行路径。

## 指标定义与原始证据

- `phase_trials.csv` 的 `critical_party` 指完整在线时间较慢方，同一试次所有 `online_ms` 阶段值来自该方。另列 `phase_critical_party`、`phase_critical_ms` 和双方原始时间。不同阶段的双端最大值不能相加作为完整在线时间。
- `dcf_eval_ms` 和 `dcf_correction_ms` 分别是本地批量求值及修正的墙钟时间，`dcf_local_ms` 是两者之和。线程分发与等待已包含在对应阶段中。通信调用时间包括对端就绪等待，本地墙钟残差由阶段墙钟时间减去本方通信调用时间得到。
- Performance 在线窗口前后各采样一次每个执行器线程的 CPU 时钟。主线程的窗口 CPU 时间含本地协调、协议和网络处理消耗，工作线程的窗口 CPU 时间亦含调度开销。Validation 的 CPU 时间依旧按工作范围累计。`worker_trials.csv` 和 `local_trials.csv` 分别保留每线程及执行器证据。
- `isolated_block_trials.csv` 保留逐块双端原始时间。`execution_trials.csv` 保留真实串行墙钟、各块较慢方耗时之和、最长块与 PCM 较慢方。模拟理想并行取最长块加 PCM，忽略共享链路竞争及同一 TCP 连接在逐块执行时的状态演进。
- `warmup_trials.csv` 保存每方预热耗时、输出核查与通信对账。原始双端 stdout/stderr 位于每个试次的 `raw/`。测试材料本体和二进制均由环境提供。
- `pilot-trials.csv` 保存所有 64 个试次，`pilot-summary.csv` 保存各配置四次重复的均值、中位数、样本标准差和范围。`pilot-paired-ratios.csv` 按同一重复组计算比率。
