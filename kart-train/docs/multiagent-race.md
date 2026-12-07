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

## 待改的硬编码维度（一处不漏）

`FINISH_OBS_DIM = 82` 之外，还有 6 处字面量等着：

| 位置 | 现状 |
| --- | --- |
| `bench/finish-context.ts:6` | `FINISH_OBS_DIM = 82` |
| `bench/race-probe.ts:44` | `model.obsDim !== 82` 直接拒收 |
| `live/live-ref.ts:22` | `OBS_DIM !== 82` 抛错 |
| `live/live-observe.ts:58` | `obsDim !== FINISH_OBS_DIM` 抛错 |
| `rl/model_import.py:79,81` | `(82,)` 与 `Policy(82, ...)` |
| `bench/stationary-roads.test.ts:231,252` | 断言头部 82 / `obs.length` 82 |
| `bench/gpu/m4/check_rl_server.py:43` | `(82,)` |

## 车群训练怎么接

在 `env-server` 增加 `--pack <1..8>`：把 N 个环境按序切成 `N / pack` 组，
**组内**每拍跑一次 `PackCatchup.update → PackSlipstreams.update → step 全部 →
resolvePackCollisions`，**组间完全独立**（否则 64 台车一锅粥，不是比赛）。
`RlEnv.observe()` 末尾追加 `writeRivalObservation(自己, 同组其他车, obs, 82)`。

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
