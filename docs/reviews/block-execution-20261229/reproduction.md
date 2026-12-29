# cut-v3 三执行模式组件验证

## 入口

用仓库根目录执行以下小规模组件命令。launcher 为每次运行创建新结果目录，加上 `--output PATH` 可指定一个尚不存在的目录。

```bash
args=(--n 48 --k 3 --block-sizes 19,17,12 --profile super-dc --scopes topk --block-backend dcf)
python3 Scripts/run-cut-v3-bench.py "${args[@]}" --block-execution isolated
python3 Scripts/run-cut-v3-bench.py "${args[@]}" --block-execution fused
python3 Scripts/run-cut-v3-bench.py "${args[@]}" --block-execution parallel --cores-per-party 1
python3 Scripts/run-cut-v3-bench.py "${args[@]}" --block-execution parallel --cores-per-party 2 --p0-cpus 0,4 --p1-cpus 2,6
```

新模式仅支持组件 `topk`、固定块阶段 DCF、`--chunking off` 和原缓存 L2 材料。省略全部实验选项走原有自动后端路径。相同的布局计划也用于候选收集和原 PCM。每对进程以同样的建连和小消息同步开始，共用一个 peer TCP 连接直至该试次结束。Isolated 按块在这条连接上分别发起交换，每块的长度、线对、输出线和 keep 都来自同一份计划。跨块的 TCP 状态会随已经执行的交换演进。

每块以较慢一方的墙钟作为分块耗时。CSV 中的 `serial_block_wall_ms` 是实际整个块阶段墙钟，`sum_block_critical_ms` 是各块关键方耗时和，`ideal_parallel_estimate_ms` 是最长块加共同末端的估计。估计无法复现共享链路上的竞争。

## 执行器与材料

`KonaLocal::Executor::parallel_for(items, task)` 同步调用 `task(worker, begin, end)`。索引区间连续、互斥，主线程参与，其他线程常驻。调用级计时包含分发和等待，另存各线程任务数、元素数和线程 CPU 时间。一个核心时仍执行并行版的分阶段调用。当前接入点只在 DCF 批量交换之后的 63 层求值及逐对输出修正，分别使用一个同步任务阶段。

共享 key/node 和打开值只读，PRNG 及临时 seed 每线程独有，初始化各线程的 bigint 状态。可变批量数组由主线程预先调整大小，worker 只更新分配到的切片。同一比较对的两份求值输入一起处理。网络、材料选择、计数和分块开关由主线程管理。验证使用固定的既有 k/r 文件，每次在 manifest 中核对文件哈希。fresh key 和 dealer triple 的在线领取均为零，分别保留原有 64 层路径和 L2 路径的区分。

比较开头的准备和交换、SCS、PCM、向量层次以及其余协议保持既有执行方式。组件验证模式在线保存用于逐层检查的输出快照，验证揭示在计时后。快照处理留在块阶段残差中，因此这些只作为功能实测。正式 KNN 入口未接入新模式。

## 结果索引

- `rank-verified/` 保存最终源码验证的所有双方日志、phase/batch CSV、材料指纹及 worker 记录。
- `rank-verified/communication-cross-check.csv` 记录参考布局的通信对账。`verify-component.py` 核对候选、PCM 排名、掩码、逐批字节和轮次。
- `legacy-baseline/` 保存变动前自动后端、单块、多块及 terminal 快照回归。
- `executor-smoke.log` 验证区间拆分、不整除、少量任务、异常传播和复用。`invalid-*.log` 保存拒绝 SMT 同胞、冲突 cpuset 和研究模式 chunking on 的诊断。
- P0 使用可见 CPU 0、4，P1 使用 2、6。worker 自行验证单 CPU 亲和性和当前 CPU。容器可见拓扑提供 SMT 同胞和不同 core ID，core_type 为 UNKNOWN，宿主物理绑定与 P/E 类型没有证据；四核未作为本次公平验证运行。
- `worktree-before.txt`、`worktree-after.txt` 和 `component-only-changes.diff` 记录本任务边界。早期失败输出单独保留，未计入最终 PASS。
