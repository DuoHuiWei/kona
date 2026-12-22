# 独立预处理材料生产与分发实验目录

建立日期：2026-11-05。

本目录用于 ConstantPP、Shao、SecKNN、Kona、Ours 的预处理材料实验。表 3 和表 4 的单进程第三方生成入口为 [dealer-material-bench.cpp](dealer-material-bench.cpp)。早期材料清单、库复用调查和在线记录用于核查配置与来源。

## 当前资料

- [五方案现成实现复用清单](library_reuse.md)：哪些底层协议已有，哪些需要适配或组合。
- [本次材料需求与缺口清单](material_requirements.md)：从文档目录迁入，先确认缺什么，具体数量暂缓核算。
- [已有材料审计](../docs/offline_materials_audit.md)：已有公式、格式、实现入口及五方案背景，保留原位置供参考。

## 后续收纳范围

确认生成方案后，把欧氏距离关联材料、算术 MUL 三元组、布尔 AND 三元组、DCF 密钥及关联掩码、ConstantPP洗牌关联材料、Shao的NHSS准备适配集中放在本目录；再补分发、消费标识和实验计量入口。NHSS输入编码与查询token单列为依赖输入的准备。

材料生产源码、库适配和实验输出都收在本目录。DCF 使用 [EzPC 的独立模块](vendor/ezpc-dcf/UPSTREAM.md)，构建依赖为 kona-dev 现有的 cryptoTools 和 libsodium。

## 表 3 和表 4 的离线生产

生成器为四个固定配置分别产生 P0/P1 的距离关联份额、MUL 三元组、DCF 密钥及其掩码份额。WAN 选择计划来自定稿选档器，四个配置的 AND 需求为零。计时覆盖生成与内存打包，网络通信量和网络轮次为零。材料负载按每方缓冲区字节计。

从仓库根目录构建并验证。

```bash
bash Scripts/codex-container-build.sh
docker exec kona-dev bash -lc '
  set -e
  cd /usr/src/Garnet
  make -j3 offline-online-exp/dealer-material-bench.o \
    offline-online-exp/vendor/ezpc-dcf/dcf.o offline-online-exp/vendor/ezpc-dcf/prng.o
  g++ -o /tmp/kona-table34-dealer-ezpc \
    offline-online-exp/dealer-material-bench.o \
    offline-online-exp/vendor/ezpc-dcf/dcf.o offline-online-exp/vendor/ezpc-dcf/prng.o \
    -L. -L./local/lib -Wl,-rpath,/usr/src/Garnet -Wl,-rpath,/usr/src/Garnet/local/lib \
    -lSPDZ -lcryptoTools -lmpirxx -lmpir -lsodium -lssl -lcrypto -lboost_system -pthread
  /tmp/kona-table34-dealer-ezpc --self-test
  /tmp/kona-table34-dealer-ezpc cut-v3-table4
'
```

Arcene 的三个配置为 `secknn-arcene`、`kona-arcene` 和 `cut-v3-arcene`。生成的 DCF 密钥使用 EzPC 格式。历史在线结果对应 Kona 原有 DCF 后端，端到端实测需使用同一套离线与在线后端。

## 表 3 单查询端到端实验

[表 3 执行器](run-table3.py) 在同一容器内启动第三方、查询方和 P0/P1。第三方每次生成新鲜的比较密钥、距离关联份额和 MUL 三元组。查询方通过真实 TCP 连接传送 P0/P1 各自的材料与输入，并接收两份预测标签份额。可信第三方和查询方由同一个协调进程编排，输入持有方的 ABY2 掩码通过临时文件交接。生成时间包括临时文件写入。训练输入、标签和一个查询的提交全部在计时内。

`--table3-client-port` 是正式在线入口的显式材料注入开关。KONA 继续采用批量 DCF，SecKNN 继续采用原串行扫描和 bigint 求值，cut-v3 使用 WAN 选档器选定的布局。新鲜比较密钥复用原树扩张、修正字和求值逻辑，走完整 64 位。原来的固定测试密钥继续使用原格式和 63 层路径。表 3 的在线时间来自新鲜材料模式，两方需要恰好耗完收到的材料才会返回份额。

外层计时从启动材料生成到查询方重构标签。网络整形及其前后校验在总计时外。WAN 使用正式脚本的 40 Mbps、单程 20 ms、serialized-v4 配置。第三方和查询方的连接也经过容器的同一套 loopback 整形。每个阶段的发送量表列为应用载荷字节。离线分发的 8 字节长度头和 1 字节确认、TCP/IP 开销，均走网络，载荷列只计材料本体。

从 WSL 仓库根目录同步，使用已有容器构建。

```bash
bash Scripts/codex-container-build.sh
docker exec kona-dev bash -lc '
  set -e
  cd /usr/src/Garnet
  make -j4 knn-bench.x offline-online-exp/table3-dealer.o
  g++ -o table3-dealer.x offline-online-exp/table3-dealer.o ConstantPP/{data-loader,sec-shuffle}.o \
    -L. -L./local/lib -Wl,-rpath,/usr/src/Garnet -Wl,-rpath,/usr/src/Garnet/local/lib \
    -lSPDZ -lmpirxx -lmpir -lsodium -lssl -lcrypto -lboost_system -pthread
'
```

WAN 实验复用现有网络控制脚本。先确认其他实验已退出。若 kona-dev 的普通进程缺少 NET_ADMIN，使用脚本自带的权限模式。

```bash
export KONA_NETWORK_PRIVILEGED=1
bash Scripts/container-network.sh wan lo --pacing serialized > /tmp/kona-table3-wan-profile.log
docker exec -i kona-dev tee /tmp/kona-table3-wan-profile.log < /tmp/kona-table3-wan-profile.log
docker exec kona-dev bash -lc '
  cd /usr/src/Garnet
  python3 -u offline-online-exp/run-table3.py \
    --wan-profile-log /tmp/kona-table3-wan-profile.log --output /tmp/table3-wan
'
bash Scripts/container-network.sh --clear --dev lo
```

表 3 补测使用 `--table 3 --schemes constantpp shao`。ConstantPP 复用仓库的洗牌生成器与新鲜 Beaver 向量乘法，SecED 消耗逐坐标平方份额，SecMax 保留打开频数的 `paper-local-l2` 性能模式并使用新生成的本地 DCF 缓存。Shao 复用 512 位 NHSS 的密钥、数据编码与查询 token 算法，由仓库 PRNG 提供随机性。在线 Rotated-MSB 消耗打包 AND 和算术 MUL，投票使用原 DCF。训练编码及查询 token 属于输入准备，和第三方随机材料生产分开记账。

## 表 4 的协议开销分解

在同一构建与 WAN 配置下，给执行器加 `--table 4`，并将 `--output` 改为新的目录。该入口固定合成夹具 `synthetic-n16384-d32`、(k=20)、4 类和一次 cut-v3 双方运行。布局在第三方准备材料时选定，双方沿用同一布局。离线 CMP/MUL 和欧氏材料各发送一帧并等待双方确认。生成计时、真实分发计时及应用载荷分别记账，第三方生成无通信轮次。

`table4.csv` 保存两方原值。局部 Top-k 对应 `block_cong`，包含块内比较和 SCS。PCM 整体对应 `terminal`，矩阵、rank-mask、候选收集和本地排名各自计时。在线总计取独立的 `knn_online`，端到端另行记录。执行器逐方核对生成与消费量、各阶段发送量和轮次，并检查时间闭合。
