# ProcessParallel 组件复现

在本研究分支的 WSL 独立 worktree 执行。要求已有且空闲的 `kona-dev` 容器、现有缓存合成 L2 测试材料及可用的来宾 CPU 分组。脚本会通过 `Scripts/codex-container-build.sh` 同步和编译，再用 Makefile 通用规则构建独立二进制。每个双端试次只应用一次已有 serialized 整形，前后检查网络规则及 offload。

```bash
git fetch myrepo codex/block-process-parallel-20261229
root=$(mktemp -d /tmp/kona-process-replay.XXXXXX)
git worktree add --detach "$root/worktree" FETCH_HEAD
cd "$root/worktree"
review=docs/reviews/block-process-parallel-20261229
KONA_PROCESS_VERIFY="$PWD/$review/verify-results.py" \
    bash "$review/run-validation.sh" "$root/results"
python3 "$review/verify-results.py" "$root/results" --include-performance
```

全套流程包括六个小规模 ProcessParallel/Isolated 双端功能对照、就绪后故障注入，以及功能门槛通过后的 Super-DC、WAN 两个单次性能 smoke。功能输入为 32/3 两块、48/3 四块、65/3 不等长四块、64/5 四块、65/3 平局不等长四块、3/1 平局两块。具体尺寸和参数见公开调度脚本。

单个用例如下。输出目录需为新目录。

```bash
python3 Scripts/run-block-process-bench.py --layout 12,12,12,12 --k 3 \
    --profile super-dc --measurement validation --output "$root/n48-process"
```

- 固定使用 cached L2 合成材料、块阶段 DCF、chunking off、原 PCM 策略、同连接预热一次。每试次各块使用确定性的同一全局输入份额生成顺序，仅保留本块输入。
- `validation` 保留正式窗口的逐层快照并在正式计时后打开核对。`performance` 跳过逐层快照，仍核对预热及正式的局部候选和全局输出。
- `manifest.json` 保存同步时的 Git HEAD、源码及材料哈希。本轮在独立 worktree 的工作区构建，日志中的 HEAD 为基准 `af2c359`，新文件以清单中的 SHA-256 对应到审查提交。
- `logs` 保存每个进程原始 stdout/stderr，并记录拓扑、TCP 两端端口、同步门及退出状态。单进程通信调用耗时可直接从日志读出，`summary.json` 同时保留每条连接及每方累计计数。性能烟测的 Isolated 参照来自 `af2c359` 已归档三个同布局试次的中位数。
