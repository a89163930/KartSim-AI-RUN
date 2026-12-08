# 真对抗训练：从单车计时到八车博弈

本项目 `kart-arena` 由 `kart-ai-lab/KartSim` 克隆而来（`git remote lab` 指向母体，
`origin` 保留上游 `https://github.com/kbl13350/KartSim`），工作分支 `feat/multiagent-race`。

目标只有一个：**让 AI 看得见对手，并为了名次而不是单圈而驾驶。**

## 为什么要单开一个项目

母体的训练管线是纯单车计时赛。证据不是推测，是代码里写死的：

| 证据 | 位置 |
| --- | --- |
| `opponentObservations: false` 是硬编码常量，不是运行期算出来的 | `bench/race-probe.ts:214`、`:315` |
| 观测 82 维 = 33 车况 + 5 门点×5 + 11 激光×2 + 2 终点，**没有一项与对手有关** | `bench/kartrl.ts:17-24`、`bench/finish-context.ts:6` |
| 训练环境 `Array.from({length:N}, () => new RlEnv(...))` 是 N 个互不相干的世界副本 | `bench/env-server.ts:50` |
| 八车实验被刻意与训练器隔离 | `bench/race-probe-core.ts:1` 注释原文 "intentionally separate from the production solo trainer" |

所以母体的八车赛是真碰撞（实测一场 792 次车辆对响应），但每台车都是**盲跑自己的最优线**，
撞上了只是被动挨撞。同模型八车仅起跑位不同就能拉开 2.8 秒，这种名次不是对抗的结果。

## 已有的地基（本方案不自建物理）

三件难事母体已经做完了，直接复用：

1. **同一世界多车**：`KartEnv` 的 `share` 选项共享 `world` / `road` / `profile`，每辆车只独立持有
   车辆实例（`bench/kartenv.ts:326`）。车群不是要新造的，训练里 N 个环境本来就住在同一张图上。
2. **车群耦合机器**：`race-probe-core.ts` 里 `PackCatchup`（原版落后补偿）、`PackSlipstreams`
   （原版尾流）、`resolvePackCollisions`（先全量读快照、再统一施加冲量）已经实现并验证过。
3. **协议自带观测维度**：`env-server` 的 KRL1 头就是 `<iiif`（numEnvs, **obsDim**, nActions,
   lapLength），`rl/train.py:280` 动态解包。加宽观测**不需要改 Python 侧任何维度常量**。

## 红线（继承母体，不得违反）

- **不碰物理公式**。只搬运母体已有的碰撞/尾流/补偿函数，不重写、不改子步、不简化碰撞。
- **训练与比赛观测逐维相等**。对手特征只有一份实现 `bench/rival-observe.ts`，
  训练侧与 `live/live-observe.ts` 都 import 它。任何人复制粘贴一份公式即为埋雷。
- **不用真人录像做行为克隆**，随机初始化开练。
- **首版只锁一张图**：`village_R01`，练习车，两圈，标准速度，国服。

## 观测契约：82 → 100

新增 18 维对手块，顺序即契约，改一位作废全部存档：

```
RIVALS = 3, RIVAL_FEATURES = 6, RIVAL_DIM = 18
每台对头：0 存在 / 1 里程差 / 2 横向偏移 / 3 接近速度 / 4 朝向差 sin / 5 是否正在吃尾流
```

- 里程差取赛道中心线累计里程之差（跨圈单调），±200 米截到 ±2；
- 横向偏移投影到自车右向量，±25 米截到 ±1；
- 接近速度是相对速度在自车视线上的反向投影，正值代表正在拉近，±30 米/秒；
- 选谁：active 对手里 |里程差| 最近的 3 台；平手按原始下标定序，保证跨进程可复现；
- 排列：这 3 台再按**带符号**里程差升序，于是块内位置 0 恒为最靠后、位置 2 恒为最靠前，
  网络不必每帧重新学习"哪一头是谁"。

契约由 `bench/rival-observe.test.ts` 钉死（11 条：反对称性、忽略已完赛、只留最近、
块内定序与 peer 数组顺序无关、极值截断、纯函数无副作用、只写自己切片）。

## 维度接线（已改完）

观测不再是一个数，而是**两种并存**的形状，旧存档和新司机同时可用：

| 常量 | 值 | 位置 |
| --- | --- | --- |
| `FINISH_OBS_DIM` | 82 | `bench/finish-context.ts`（单车，母体原样） |
| `RIVAL_OBS_START` | 82 | `bench/rival-observe.ts`（对手块起点） |
| `PACK_OBS_DIM` | 100 | `bench/rival-observe.ts`（82 + 18） |

两边都只认这两个值，多余的一律拒：

| 位置 | 现在的行为 |
| --- | --- |
| `bench/rival-observe.ts` | `packViews(karts, boosting)` 是对手视图的唯一构造器，`RIVAL_OBS_START`/`PACK_OBS_DIM` 也从这里发 |
| `bench/kartrl.ts` | `attachRivals(view)` 把观测加宽到 100，`observe()` 尾部写对手块；没接就是 82，逐帧不变 |
| `live/live-observe.ts` | `Observer` 接受 82 或 100；`attachRivals(view)` 只能接在 100 维上 |
| `bench/race-probe.ts` | 每个席位按自己司机文件的 `obsDim` 接视图；100 维司机的第 6 个特征直接取 `PackSlipstreams.windowActive` |
| `live/live-ref.ts` | 82 或 100；100 维单车跑计时赛时尾部补全零，保证跑的是自己训练时那个观测空间 |
| `live/live-policy.ts` | `act()` 先检查观测长度与司机要求一致，长度不对直接报错，不会把 `undefined` 当 0 喗掉 |
| `rl/model_import.py` | 按存档里的 `obs_mean` 长度建 `Policy`，只认 82 / 100 |
| `rl/train.py` | 头部 `obs_dim` 只认 82 / 100（维度仍是从 KRL1 头动态解包，没写死） |

因为 `rival-observe.ts` 现在被两边共用，它已被加进所有拷贝清单：
`rl/train.py SOURCES`、`live/live.py SOURCES/PAGE_SOURCES/source_file`、
`rl/panel.py track_sections`，以及 `bench/build-race-probe.mjs` 的 `./` 别名。

## 验收门槛状态

| 门槛 | 状态 | 实测 |
| --- | --- | --- |
| 1 `rival-observe.test.ts` 全绿 | ✅ | 11/11 pass |
| 2 训练/比赛 100 维逐位相等 | ✅ | `pack-observe-check.mjs` 4 车 2000 拍：40 万个值 `differing=0`，每拍 3 个对手头全被写满 |
| 3 关掉 pack 与母体逐帧一致 | ✅ | 2 车 20 秒：改动前后比赛文件只差 `statistics.wallSeconds`（本来就是跑图耗时），frames/standings/events/inputs 逐字节相同；`env-server` 头部仍报 `obsDim=82` |
| 5 的导出环节 | ✅ | 把 82 维司机垫成 100 维（对手列权重置零）后，`race-probe` 接受且 `opponentObservations=true`，四车同场与 82 维逐帧一致 |
| 4 pack 冒烟（碰撞率、对手奖励占比） | ⬜ 待 `env-server --pack` | |
| 5 的模型来源（练出来的 100 维司机） | ⬜ 待 pack 训练 | |

跑法（服务器，arena 目录）：

```bash
export PATH=$HOME/.local/bin:$PATH
CLIENT=kart-train/webclone/KartSim-src/client
node kart-train/webclone/bench/build-race-probe.mjs $CLIENT kart-train/webclone/local/race-probe
cd $CLIENT
node ../local/race-probe/pack-observe-check.mjs village_R01-track.1s 4 2000 1587
node --import ./node_modules/tsx/dist/loader.mjs --test ../../bench/rival-observe.test.ts
```

## 车群训练怎么接

在 `env-server` 增加 `--pack <1..8>`：把 N 个环境按序切成 `N / pack` 组，
**组内**每拍跑一次 `PackCatchup.update → PackSlipstreams.update → step 全部 →
resolvePackCollisions`，**组间完全独立**（否则 64 台车一锅粥，不是比赛）。
这一步要在 `RlEnv` 里把 `step()` 拆成 begin/tick×repeat/end，因为耦合必须锁拍：
一台车跑第二拍物理时，同组其它车必须还停在第一拍。（待做）
`RlEnv.observe()` 末尾追加对手块已做：两侧都通过 `attachRivals(packViews(...)[i])` 注入，
绝对不在 `kartrl.ts` 里重写一遍取数。

### 打包链路约束（2026-12-08 实测，别重新试一遍）

`env-server.mjs` 是用 `esbuild-bench.mjs` 打包的（`train.py prepare` 里调的就是它），
而它**打包不了 `race-probe-core.ts`**：

```
$ node esbuild-bench.mjs tmp-pack-import.ts tmp-pack-import.mjs   # 里面只 import 了组内耦合那三个函数
✘ [ERROR] Could not resolve "upstream:kart-pair"
  race-probe-core.ts:4:62
```

原因：`pairResponse`/`toClient`/`toWeb`/`clientRotation` 在 `src/generated/world.js` 里是私有的
（压缩过的 `Pi0/RL/Nd/dE`），只有 `build-race-probe.mjs` 会用 Babel 把它们的词法依赖闭包拆出来，
当成 `upstream:kart-pair` 虚模块注进打包。所以组内碰撞进不了 env-server，除非先做到下面三件之一：

1. **采用**：把这段提敢抽成 `bench/esbuild-kart-pair.mjs`，`esbuild-bench.mjs` 与 `build-race-probe.mjs`
   共用。插件只对 `upstream:` 这个 scheme 生效，对其他 bench 构建完全惰性，Python 侧一行不用改。
   注意 `setup_env.py` 的 `PLACED` 会把 `bench/esbuild-bench.mjs` 放到 client 下，新抽的文件要跟着放进去。
2. 单独出一个 `pack-server.mjs`（用 build-race-probe.mjs 打包），Python 用 `KART_ENV_SERVER` 指过去——
   代价是要重做一份 KRL1 协议循环，两份协议会飘。
3. 在 env-server 里动态 import 已打包的 `pack-core.mjs`——路径与 `PACKED` 布局打架。


奖励仍保留母体的「前进米数 − 碰墙」骨架，只在 pack 模式下追加名次相对项：
超越/被超与车距变化计入回报。具体系数开训前用短冒烟标定，
并打印「对手相关奖励占总回报比例」——比例异常即怀疑刷奖励，先停。

## 自我博弈（避免训成单一最优线）

每个 pack 内混合策略： learner 当前权重 + 冻结的历史 checkpoint 池。
Python 侧本来就能给每个环境独立喂动作（`'S' + numEnvs u8`），
所以对手池只是「某些 slot 用旧权重出招」，不需要新增仿真能力。

## 网页（首版锁图）

- 赛道下拉锁定 `village_R01`，其余 129 张可训竞速图先不放出来；
- 房间仍按母体 `race-lineup` 的 1–8 位上限设计；
- 观战用现有 `race-viewer`（实测 8 车 120 FPS），首版不做推流改造。

## 验收门槛

1. `rival-observe.test.ts` 全绿；
2. **新增观测一致性测试**：同一时刻同一车群，`kartrl.ts` 算出的 100 维与
   `live-observe.ts` 算出的 100 维逐位相等（母体缺这条，本项目的红线全靠它守）；
3. 关闭 pack 时 82 维路径行为与母体逐帧一致（老存档仍可用）；
4. 开 pack 短冒烟：loss 正常下降、碰撞率显著高于盲跑基线、对手奖励占比合理；
5. 冒烟通过的模型能导出 100 维 driver JSON，并被 `race-probe` 接受跑进八车赛。
