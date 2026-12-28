# PPC–DCF 基础操作成本与切换阈值

## 测量口径

`Machines/kona-primitive-cost-bench.cpp` 独立测量本地计算。`Scripts/run-primitive-cost-bench.py` 取得已有的实验锁，检查 `kona-dev` 内是否有运行中的基准二进制，通过规定脚本同步并构建，再按 CPU 0、CPU 2 的顺序执行。拓扑和绑核日志提供可见核心及 SMT 证据，物理核独占状态记为 `NOT_VERIFIED`。容器的频率数据以 `/proc/cpuinfo` 和可读的 cpufreq 文件为准，虚拟化下的频率读数可能恒定，且没有逐样本频率保证。

- 正式默认批量 128、1024、8192、32768、65536，每条件预热 5 次并记录 20 次，每个入表的计时区间至少 100 ms。smoke 用 128、1 次预热、2 次采样和 2 ms 下限。以单个条件自校准重复数。
- 批量模式每个 lane 独立，数据从预生成数组读取，结果写入预分配数组。编译器可在循环内向量化。每轮使用编译器屏障保留计算，最终在计时结束后读取校验值。
- 链式模式串行传递前次结果。布尔 AND 链可能收敛到零，编译器屏障保留每次 AND。动态 Ext 使用上次结果的一位影响下次索引。链式 G、Conv 用上次输出的一字节修改预编码种子，链式种子编码也包含反馈开销。链式值包含输入访问与循环开销，仅用于诊断。
- 逻辑单比特使用只存 0/1 的字节数据，宽字布尔操作使用 `uint64_t`。加、减、乘复用 `Z2<64>`，Ext 复用其动态 `get_bit()`。加减乘的逻辑位宽为 64，Ext 为输出的 1 位。原始和汇总 CSV 都保留 ns/op、逻辑位宽和 ns/bit。字节表示的一次布尔门和一次机器字异或分别计量。纯理论选用单比特门成本，宽字 ns/bit 用于诊断打包收益。
- G 使用原生 `PRNG`，从预编码种子调用一次 `SetSeed`，按 DCF 源码顺序产生 `uchar, word, word, uchar, word, word`，两个 uchar 各取最低位，有效输出 258 位。Conv 消费预编码种子，执行一次 `SetSeed` 和一次 `get_word`，有效输出 64 位。`SetSeed` 内含 16 字节复制及 PRNG 初始化和首次填充。G 和 Conv 都使用同一个生产 PRNG 类。
- `seed_encode` 独立计量从 64 位值构造 16 字节零扩展大端种子。源码每次 DCF 求值在每层编码两个转换种子和一个后继种子，叶节点直接消费上一层已编码种子。两次求值合计每比较 `6L_D` 次在线编码。缓存初始种子在构造期编码一次，64 层材料路径的初始种子来源另有区别。
- `raw.csv` 记录重复数、运行时间、操作单位耗时、校验值，`summary.csv` 按 CPU、操作、模式和批量分别记录均值、中位数、样本标准差、CV、最小值和最大值。原始日志中保留编译期 AES 宏、CPU flags、频率和拓扑，manifest 记录编译器版本、实际编译命令、Git commit、工作区状态和二进制哈希。

## A. 理论预测

预测脚本直接应用给定 PPC 和 DCF 数量公式。`--ppc-bits` 为实际参与进位的位数，`--dcf-depth` 为 DCF 深度，两者独立。`--ring-bits` 默认 64，`--seed-bits` 默认 128。较窄环需要显式同意以 `Z2<64>` 成本作代理。`--eta P0 P1` 按方指定外层条件加法，取 0 或 1。真实分支由已打开的移位值决定，可分别运行 `--eta 0 0` 与 `--eta 1 1` 检查敏感度。

采用指定批量、指定 CPU 的批量中位数。每个逻辑 XOR 或 AND 使用单比特对应成本。给定公式把加和减合称 Add，默认各占一半。`--sub-fraction` 可以预先指定另一取值。G 和 Conv 分别加权，另报告每方的有效 PRG 成本：

```text
t_PRG,eff = (2*L_D*t_G + (4*L_D+2)*t_Conv) / (6*L_D+2)
```

给定公式提供各方的总量，没有给出每次同步边界内的完整算术拆分。模型明确采用阶段近似。PPC 分输入位处理、carry 树及环运算三组，DCF 分打开前两次环加减与打开后的并行求值和修正两组。每组取双方本地开销的最大值再累加，JSON 同时保留按方计数、按方成本和阶段最大值。阶段划分是建模假设，尤其 PPC 外围环操作可能分布在多个真实边界。

带宽按 bit/ns，通信量按单方向每方 payload bit，时间按 ns。序列化时间用单向 payload 除以单向带宽。五档网络的参数从 `container-network.sh` 读取：

| 配置 | 单向速率 | 配置单程延迟 |
|---|---:|---:|
| Super-DC | 10 Gbps | 0.05 ms |
| LAN | 1 Gbps | 0.5 ms |
| Mid-LAN | 500 Mbps | 2 ms |
| Mid-WAN | 100 Mbps | 8 ms |
| WAN | 40 Mbps | 20 ms |

`exchange_concurrent` 走双向同时发送的 Exchanger，双方都已准备好时，理想单轮的传播依赖是接收对侧的单程消息。默认 τ 因此取配置单程延迟这一理想模型值。实际交换等待还受 TCP、队列、同步偏差和主机处理影响，可独立测量后在冻结前通过 `--tau-ms PROFILE=MS` 提供。JSON 将理想配置与显式 τ 分别标记。禁止根据 `compare1` 交叉点或总耗时回调 τ 和操作系数。公式分母小于等于零时结果标记为无正数交叉点。

## B. 针对现有 compare1 的实现诊断

这个口径固定对应 `compare1` 的 `existing-L2` 材料，独立于所选理论位长和深度。输出的实现阈值只覆盖已计价的源码运算和 payload，可用于定位差异。

- PPC 按 63 个低位左移后送进补零的 64 位 carry 树，另处理符号位。初始层发送 16 B，五个前缀层发送 16、8、4、4、4 B，根层 2 B，B2A 16 B，每次比较每方共 70 B、8 次交换。等价模型若取 `L_P=63, ell=64` 为 62.5 B；公式取 `L_P=64` 时为 63.25 B。
- PPC 源码通过机器字做异或、掩码及位移。端点路径在发送前和重构时各压缩本地两条消息，再展开一个输出。前缀每层每比较 8 次 compact、2 次 expand，根层分别为 4 和 1。计价表保留可归属的机器字和低位操作。端点循环、位移、常量乘 2、缓冲读写及打包解包单列为暂未独立计时的差异项。
- PPC 的 L2 布尔 AND 使用零辅助三元组路径，P0 承担打开项的 AND。L2 B2A 的 Beaver 辅助值为零，P1 承担动态乘积，多项与零相乘的源码表达式可以被消除。真实材料可能有不同的本地乘法、条件路径和取料成本。
- `Compare64::evaluate_batch()` 的缓存路径每次求值执行 63 层，共两次求值。每层每次有一个 G、两个 Conv、三个 seed encode、两个 64 位 XOR 和两个单比特 XOR，叶子另一次 Conv。源码以控制位选择修正值，并在 P0 累加而在 P1 扣减环元素。发送一个 64 位环元素，每方 8 B、1 次交换。启用 fresh dealer keys 的代码走 64 层，不能用于重标这次 `compare1`。
- `prediction.json` 保存近似源码计数及双方、各阶段成本。DCF 批量代码里的分支选择、bigint 往返、向量准备和复制、序列化、传输帧及调度成本仍需由源码级测量或原始阶段日志解释。已有 launcher 的通信时间含实际交换调用墙钟时间，计算时间是同一关键方的在线残差。

## 复现

本轮 smoke 顺序如下。目录名需选用新的路径：

```bash
run=KNN-experiment-res/primitive-smoke
python3 Scripts/run-primitive-cost-bench.py --smoke --output "$run"
python3 Scripts/predict-comparator-crossover.py predict \
  --summary "$run/summary.csv" --width 128 --ppc-bits 63 --dcf-depth 63 \
  --eta 1 1 --smoke-costs --output "${run}-prediction"
python3 Scripts/run-comparator-crossover.py --smoke --tests compare1 \
  --widths 8 32 --repeats 1 --trace-exchanges 1 --output "${run}-compare1"
```

正式阶段先测量所有默认宽度，再按事先确定的批量生成预测。下面示例预先采用 8192 的成本口径和双方 `eta=1`，可在采样方案中事先另定。预测 JSON、CSV 和建议网格保存在新目录中，可记录预测 JSON 的 SHA-256 作为冻结凭据。

```bash
run=KNN-experiment-res/primitive-formal
python3 Scripts/run-primitive-cost-bench.py --output "$run"
python3 Scripts/predict-comparator-crossover.py predict \
  --summary "$run/summary.csv" --width 8192 --ppc-bits 63 --dcf-depth 63 \
  --eta 1 1 --output "${run}-prediction"
sha256sum "${run}-prediction/prediction.json"
cat "${run}-prediction/compare1-commands.txt"
```

确认正式运行后，依次执行文件里的 `compare1` 命令。每档输出路径为 `"$run-prediction/compare1-PROFILE"`。若模型无正交叉点或阈值超出现有 launcher 范围，使用事先声明的覆盖网格，例如 `--widths 32 128 512 2048 8192 32768`，保留预测原状态。若需要单轮消息量和时序证据，在独立诊断中给原 launcher 加 `--trace-exchanges 1`。原 launcher 保存原始日志、`phase_trials.csv`、`summary.csv`、`paired_comparison.csv`、顺序、网络合同和正确性检查。

```bash
python3 Scripts/predict-comparator-crossover.py validate \
  --prediction "${run}-prediction/prediction.json" \
  --runs "${run}-prediction"/compare1-{super-dc,lan,mid-lan,mid-wan,wan} \
  --output "${run}-validation"
```

汇总器按均值、中位数各自查找区间。每点要求至少三次独立连接，稳定区间要求在至少两个宽度上 DCF 较快，之后在至少两个更大的宽度上 PPC 较快，且方向没有反转。报告保留左右端点，遇到证据不足则标为无稳定区间。形式化误差区间为 `[prediction/upper-1, prediction/lower-1]`，无需假设区间中点是真实交叉点。未测档位呈现 pending。
