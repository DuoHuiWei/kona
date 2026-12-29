# 冻结 cut-v3 的五档网络与三种等长布局

源码冻结在 `c6967c061ac6ab0b83bc4d05352c15f71fac4ca7`。下面的命令从审查分支提取实验材料中的调度和分析脚本，在独立 WSL worktree 中使用已有 `kona-dev` 容器。运行前确认容器空闲且 `lo` 无其他任务的网络整形。

```bash
git fetch myrepo codex/block-execution-review-20261229
out=$(mktemp -d /tmp/kona-layout-replay.XXXXXX)
materials=docs/reviews/block-layout-grid-20261229
for script in run-layout-grid.sh summarize-layout-grid.py plot-layout-grid.py; do
  git show "FETCH_HEAD:$materials/$script" > "$out/$script"
done
git worktree add --detach "$out/worktree" c6967c061ac6ab0b83bc4d05352c15f71fac4ca7
cd "$out/worktree"
bash "$out/run-layout-grid.sh" "$out/results"
python3 "$out/summarize-layout-grid.py" "$out/results"
python3 "$out/plot-layout-grid.py" "$out/results"
```

调度脚本调用冻结的 `Scripts/run-cut-v3-bench.py`，由其复用既有容器同步与编译、CPU 亲和性、网络整形及对账流程。固定 N=4096、k=5、合成唯一距离输入、块阶段 DCF、`chunking off`、`performance`、同连接预热 1 次。PCM 使用冻结源码中的网络档位策略。各网络顺序为 Super-DC、LAN、Mid-LAN、Mid-WAN、WAN。每个网络依次测 2、4、8 个等长块。每个条件内三组顺序为 ABD、BDA、DAB。

- A 使用 Isolated，P0 绑 CPU 0、P1 绑 CPU 2。B 使用 Fused，绑核相同。D 使用 Parallel，P0 绑 CPU 0、4，P1 绑 CPU 2、6。CPU 数量是每服务器的数目。
- 来宾中 CPU 0、2、4、6、8、10、12、14 分属八个不同来宾核心，SMT 同胞分别是 0/1、2/3、4/5、6/7、8/9、10/11、12/13、14/15。WSL/容器未暴露可确认的 P/E 类型或 vCPU 到宿主物理核心的映射。四核对照跳过，双核数据继续按来宾绑核的探索性结果解读。
- `results/planned-order.csv` 预先声明顺序。`results/execution-order.csv` 记录实际顺序及时间。`results/trials/` 内每个试次保留双端日志、阶段表、构建和材料哈希、网络配置与前后核验。
- 完整在线时间取两个服务器中较大值。阶段分解同时保留完整在线较慢方对应的阶段值，各阶段自身较慢方与双方原始时间。通信调用时间包含对端就绪等待。预热结果、时间和计数与正式窗口分列。
- 真实 Isolated 墙钟和模拟理想并行估计都在 `results/trial-metrics.csv` 中，逐块双端时间见 `results/isolated-blocks.csv`。模拟估计取同一连接上测得的最长块耗时加 PCM 耗时，适用于此估计口径。并发共享链路需要独立实测。
- `results/summary.csv` 提供三个样本的均值、中位数、样本标准差及范围。`results/paired-speedups.csv` 提供同一条件同一重复组的原始比率。`results/paired-speedup-summary.csv` 汇总这些比率。图的柱高为中位数、线为最小值到最大值，各网络分面纵轴独立。
