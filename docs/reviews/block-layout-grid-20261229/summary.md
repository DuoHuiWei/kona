# cut-v3 五档网络分块对照

本轮测量使用冻结源码 `c6967c061ac6ab0b83bc4d05352c15f71fac4ca7`。固定 N=4096、k=5、块阶段 DCF、chunking off 和原 PCM 策略。每个条件用相同 TCP 连接预热一次，再计正式 Top-k。三种布局为 2×2048、4×1024、8×512，五档网络分别为 Super-DC、LAN、Mid-LAN、Mid-WAN 和 WAN。A 为 Isolated 单核，B 为 Fused 单核，D 为 Parallel 双核。

共完成 135 个双端正式试次。每个网络与布局组合内按 ABD、BDA、DAB 串行测量，270 份原始双端日志及 270 条逐端预热记录均已保留。核对了调度顺序、源文件、二进制及缓存材料哈希，验证各条件下三种方案的最终结果一致、预热与正式计数各自闭合，以及 B/D 的分层宽度、比较器、发送字节和两种轮次相同。网络整形最终恢复为 `noqueue`。

WSL 来宾与容器可见十个双 SMT 核心分组。P/E 核类型和 vCPU 到宿主物理核心的映射无法确认，因此跳过每方四核对照。单核沿用 P0=0、P1=2，双核沿用 P0=0,4、P1=2,6。

- [全条件中位数与通信计数](results/overview.md) · [五档网络对比图](results/topk-by-network-and-layout.svg)
- [135 次原始指标](results/trial-metrics.csv) · [分阶段与双端耗时](results/phase-breakdown.csv) · [均值、中位数、样本标准差及范围](results/summary.csv)
- [配对加速比](results/paired-speedups.csv) · [加速比汇总](results/paired-speedup-summary.csv) · [Isolated 逐块耗时](results/isolated-blocks.csv)
- [实际执行顺序](results/execution-order.csv) · [原始试次目录](results/trials/) · [CPU 与网络环境](results/environment.txt) · [完整复现命令](reproduction.md)

## 结果解读

1. **块数越多，合并通信在高延迟网络下的收益越大。** WAN 的 2、4、8 块布局中，A 的交换次数分别为 154、274、482 次，B 与 D 分别为 78、70、62 次。同一布局内三种方案的发送字节相同。B 相对 A 的配对加速中位数由 1.751× 增至 5.900×。同一比较在 Super-DC 为 1.031–1.115×。
2. **D 在全部 45 组配对中快于 B。** 五档网络内各布局的配对加速范围分别为 Super-DC 1.784–1.896×、LAN 1.664–1.693×、Mid-LAN 1.394–1.426×、Mid-WAN 1.149–1.173×、WAN 1.062–1.076×。WAN 的块 DCF 本地阶段仍达到 1.839–1.886×。B 的通信调用占完整在线时间约 84–87%，D 约 90–93%。通信调用时间包含对端就绪等待，这些比例用于分解墙钟时间。
3. **在本批样本中，D 的最低中位数出现在 Super-DC、Mid-LAN、Mid-WAN 和 WAN 的八块布局，以及 LAN 的四块布局。** Super-DC 和 LAN 的三种布局中位数相差不到 6 ms，需按紧邻样本解读。WAN 下 D 从两块的 1914.96 ms 降到八块的 1605.01 ms，实际交换从 78 次降到 62 次。块布局也会调整终端候选组织和 PCM 工作量，阶段数据随结果一并保留。
4. **Isolated 的理想估计和串行实测分列。** 例如 WAN 八块的实际串行中位数为 10179.02 ms，最长块加 PCM 的模拟估计为 1316.81 ms。这个模拟量来自独立串行块，适用于给定连接与计时口径。共享网络上的实际并发能力需要另行实测。
