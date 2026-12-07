// 对手观测：真对抗训练的唯一事实源。
//
// 训练器（bench/kartrl.ts）和比赛/游戏侧驱动（live/live-observe.ts）必须共用这里的实现：
// 网络在训练时看到的对手特征，和它在真实比赛里算出来的必须逐维相等。谁复制一份公式，
// 谁就埋下「训练一个世界、比赛另一个世界」的坑。
//
// 纯函数：只读 peers，只写 out 的一个切片，不碰任何车辆状态，因此同输入必同输出。
// 特征全部落在自车坐标系，赛道无关，换图不用重算逻辑。

/** 喂给网络的对手头数。3 台足以描述「被超车、并排、前车」三种局面。 */
export const RIVALS = 3;
/** 每台对头的特征数。 */
export const RIVAL_FEATURES = 6;
/** 对手块总维度：单车 82 维之上再加 18 维。 */
export const RIVAL_DIM = RIVALS * RIVAL_FEATURES;

/** 一辆车的对手视角快照。字段都是比赛引擎里现成拿得到的量。 */
export interface RivalVehicle {
  position: { x: number; y: number; z: number };
  forward: { x: number; y: number; z: number };
  right: { x: number; y: number; z: number };
  velocity: { x: number; y: number; z: number };
  /** 沿赛道中心线的累计里程（米），跨圈单调递增。名次就靠它比。 */
  routeDistance: number;
  /** 还在比赛中：完赛或退出的车不再占头。 */
  active: boolean;
  /** 正在吃尾流（推进力加成生效中）。这是对抗里最有信息量的一个布尔。 */
  boosting: boolean;
}

const clamp = (v: number, lo: number, hi: number) => (v < lo ? lo : v > hi ? hi : v);
const GAP_SCALE = 100, GAP_LIMIT = 2;          // 里程差 ±200 米
const LATERAL_SCALE = 25, LATERAL_LIMIT = 1;   // 横向偏移 ±25 米
const CLOSING_SCALE = 30;                      // 接近速度 ±30 米/秒

/**
 * 把 self 看到的对手写进 out[offset .. offset+RIVAL_DIM)。
 *
 * 头内特征顺序（顺序即契约，改一位就作废全部存档）：
 *   0 存在  1 里程差  2 横向偏移  3 接近速度  4 朝向差 sin  5 是否吃尾流
 *
 * 选谁：所有 active 对手里 |里程差| 最近的 RIVALS 台。
 * 谁在前：这三台按「带符号里程差升序」排列，所以块内从后往前永远是固定语义，
 *         网络不用每帧重新学习哪一头是谁。
 */
export function writeRivalObservation(self: RivalVehicle, peers: readonly RivalVehicle[],
  out: Float32Array, offset: number): void {
  const chosen: { rival: RivalVehicle; gap: number }[] = [];
  for (let i = 0; i < peers.length; i++) {
    const rival = peers[i];
    if (!rival || !rival.active) continue;
    if (rival.routeDistance === self.routeDistance && rival.position === self.position) continue;
    chosen.push({ rival, gap: rival.routeDistance - self.routeDistance });
  }
  // 先按绝对里程差取最近的几台，平手时按原始下标定序，保证跨进程可复现。
  chosen.sort((a, b) => Math.abs(a.gap) - Math.abs(b.gap));
  const shown = chosen.slice(0, RIVALS);
  // 再按带符号里程差排：块内位置 0 恒为最靠后的那台，位置 RIVALS-1 恒为最靠前的那台。
  shown.sort((a, b) => a.gap - b.gap);

  const fx = self.forward.x, fz = self.forward.z;
  const rx = self.right.x, rz = self.right.z;
  for (let k = 0; k < RIVALS; k++) {
    const base = offset + k * RIVAL_FEATURES;
    const picked = shown[k];
    if (!picked) {
      for (let f = 0; f < RIVAL_FEATURES; f++) out[base + f] = 0;
      continue;
    }
    const rival = picked.rival;
    const dx = rival.position.x - self.position.x;
    const dz = rival.position.z - self.position.z;
    // 接近速度：自车指向对手的单位向量，乘相对速度的反向投影；正值 = 正在拉近。
    const range = Math.hypot(dx, dz) || 1;
    const rvx = rival.velocity.x - self.velocity.x;
    const rvz = rival.velocity.z - self.velocity.z;
    const closing = -((dx / range) * rvx + (dz / range) * rvz);
    // 朝向差：两车前向在水平面的 sin(夹角)。同向 0，对撞 0（靠里程差表达），侧向 ±1。
    const headingSin = fx * rival.forward.z - fz * rival.forward.x;

    out[base] = 1;
    out[base + 1] = clamp(picked.gap / GAP_SCALE, -GAP_LIMIT, GAP_LIMIT);
    out[base + 2] = clamp((dx * rx + dz * rz) / LATERAL_SCALE, -LATERAL_LIMIT, LATERAL_LIMIT);
    out[base + 3] = clamp(closing / CLOSING_SCALE, -1, 1);
    out[base + 4] = clamp(headingSin, -1, 1);
    out[base + 5] = rival.boosting ? 1 : 0;
  }
}

/** 一个全零的对手块，供还没有对手可读时占位。 */
export function emptyRivalObservation(): number[] {
  return Array.from({ length: RIVAL_DIM }, () => 0);
}
