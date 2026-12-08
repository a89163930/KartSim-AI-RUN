// 对手观测的契约测试。这里的每条断言都是「训练侧与比赛侧必须一致」的一部分，
// 改 rival-observe.ts 时若踩到任何一条，说明观测语义变了，全部旧存档作废。
import assert from "node:assert/strict";
import test from "node:test";
import { RIVAL_DIM, RIVAL_FEATURES, RIVAL_OBS_START, RIVALS, PACK_OBS_DIM, packViews, writeRivalObservation, type RivalVehicle } from "./rival-observe";
import { FINISH_OBS_DIM } from "./finish-context";

const vehicle = (over: Partial<RivalVehicle> = {}): RivalVehicle => ({
  position: { x: 0, y: 0, z: 0 },
  forward: { x: 0, y: 0, z: 1 },
  right: { x: 1, y: 0, z: 0 },
  velocity: { x: 0, y: 0, z: 0 },
  routeDistance: 0,
  active: true,
  boosting: false,
  ...over,
});

const block = (self: RivalVehicle, peers: RivalVehicle[]) => {
  const out = new Float32Array(RIVAL_DIM);
  writeRivalObservation(self, peers, out, 0);
  return out;
};

test("dimension contract: 3 rivals x 6 features", () => {
  assert.equal(RIVALS, 3);
  assert.equal(RIVAL_FEATURES, 6);
  assert.equal(RIVAL_DIM, 18);
});

test("no peers writes an all-zero block, never NaN", () => {
  const out = block(vehicle(), []);
  assert.equal(out.length, RIVAL_DIM);
  for (const value of out) assert.equal(value, 0);
});

/** 找出块内第一个被占用的头，返回它的特征基址。 */
const firstOccupied = (out: Float32Array) => {
  const slot = [0, 1, 2].find(k => out[k * RIVAL_FEATURES] === 1);
  assert.ok(slot !== undefined, "a rival should occupy a head");
  return slot * RIVAL_FEATURES;
};

test("a lone rival 50 m ahead occupies the first head with a +0.5 gap", () => {
  const ahead = vehicle({ routeDistance: 50, position: { x: 0, y: 0, z: 50 } });
  const out = block(vehicle(), [ahead]);
  const base = firstOccupied(out);
  assert.equal(base, 0);
  assert.ok(Math.abs(out[base + 1]! - 0.5) < 1e-6, `gap ${out[base + 1]}`);
});

test("gap is antisymmetric: ahead reads positive one way, negative the other", () => {
  const a = vehicle({ routeDistance: 100, position: { x: 0, y: 0, z: 100 } });
  const b = vehicle({ routeDistance: 130, position: { x: 0, y: 0, z: 130 } });
  const onlyGap = (self: RivalVehicle, peer: RivalVehicle) => {
    const out = block(self, [peer]);
    return out[firstOccupied(out) + 1]!;
  };
  const aSeesB = onlyGap(a, b), bSeesA = onlyGap(b, a);
  assert.ok(aSeesB > 0, `b (130 m) is ahead of a (100 m), got ${aSeesB}`);
  assert.ok(bSeesA < 0, `a (100 m) is behind b (130 m), got ${bSeesA}`);
  assert.ok(Math.abs(aSeesB + bSeesA) < 1e-6, "the two views must be equal and opposite");
});

test("inactive rivals (finished or retired) are ignored", () => {
  const out = block(vehicle(), [vehicle({ routeDistance: 5, active: false })]);
  for (const value of out) assert.equal(value, 0);
});

test("more than RIVALS peers keeps only the nearest by absolute gap", () => {
  const self = vehicle();
  const peers = [1, 2, 3, 9, 40].map(m => vehicle({ routeDistance: m, position: { x: 0, y: 0, z: m } }));
  const out = block(self, peers);
  const present = [...out].filter((_, i) => i % RIVAL_FEATURES === 0 && out[i] === 1).length;
  assert.equal(present, RIVALS);
  const gaps = [...out].filter((_, i) => i % RIVAL_FEATURES === 1 && out[i - 1] === 1).map(Math.abs);
  assert.ok(!gaps.includes(0.4), "40 m rival must be dropped in favour of nearer ones");
});

test("block order is behind-to-ahead regardless of peer array order", () => {
  const self = vehicle();
  const ahead = vehicle({ routeDistance: 40, position: { x: 0, y: 0, z: 40 } });
  const behind = vehicle({ routeDistance: -40, position: { x: 0, y: 0, z: -40 } });
  const side = vehicle({ routeDistance: 5, position: { x: 5, y: 0, z: 5 } });
  const a = block(self, [ahead, behind, side]);
  const b = block(self, [behind, side, ahead]);
  for (let i = 0; i < RIVAL_DIM; i++) assert.equal(a[i], b[i], `slot ${i} differs when peers are reordered`);
  const signed = [...a].filter((_, i) => i % RIVAL_FEATURES === 1);
  assert.ok(signed[0]! < 0 && signed[signed.length - 1]! > 0, "first head behind, last ahead");
});

test("extreme values clamp instead of overflowing the network", () => {
  const self = vehicle();
  const far = vehicle({ routeDistance: 1e6, position: { x: 0, y: 0, z: 1e6 } });
  const fast = vehicle({ routeDistance: 10, position: { x: 0, y: 0, z: 10 }, velocity: { x: 0, y: 0, z: -1e5 } });
  for (const out of [block(self, [far]), block(self, [fast])])
    for (const value of out) {
      assert.ok(Number.isFinite(value));
      assert.ok(Math.abs(value) <= 2, `${value} out of range`);
    }
});

test("boosting flag is carried through", () => {
  const out = block(vehicle(), [vehicle({ routeDistance: 20, position: { x: 0, y: 0, z: 20 }, boosting: true })]);
  assert.ok([...out].some((v, i) => i % RIVAL_FEATURES === 5 && v === 1));
});

test("deterministic and side-effect free", () => {
  const self = vehicle();
  const peers = [12, -30, 65].map(m => vehicle({ routeDistance: m, position: { x: m % 7, y: 0, z: m } }));
  const before = JSON.stringify(peers);
  const a = block(self, peers);
  const b = block(self, peers);
  assert.deepEqual([...a], [...b]);
  assert.equal(JSON.stringify(peers), before, "peers must not be mutated");
});

test("writes only its own slice of the observation", () => {
  const out = new Float32Array(82 + RIVAL_DIM).fill(7);
  writeRivalObservation(vehicle(), [vehicle({ routeDistance: 9, position: { x: 0, y: 0, z: 9 } })], out, 82);
  for (let i = 0; i < 82; i++) assert.equal(out[i], 7, `solo block index ${i} was clobbered`);
});

/** 把一辆手搭的车包成 pack 里的“引擎车”：只实现 rivalOfKart 真的会读的那几个字段。 */
const kart = (over: { x?: number; z?: number; distance?: number; done?: unknown } = {}) => {
  const distance = over.distance ?? 0;
  return {
    v: { body: { position: { x: over.x ?? 0, y: 0, z: over.z ?? 0 }, forward: { x: 0, y: 0, z: 1 },
      right: { x: 1, y: 0, z: 0 }, linearVelocity: { x: 0, y: 0, z: 0 } } },
    world: { getRouteState: () => ({ distance }) },
    done: over.done ?? "",
  };
};

test("packViews: each seat sees the other karts and never itself", () => {
  const views = packViews([kart({ distance: 0 }), kart({ distance: 30 }), kart({ distance: -20 })]);
  assert.equal(views.length, 3);
  const out = new Float32Array(RIVAL_DIM);
  for (const [slot, view] of views.entries()) {
    writeRivalObservation(view.self(), view.peers(), out, 0);
    const gaps = [...out].filter((_, i) => i % RIVAL_FEATURES === 1);
    assert.equal(gaps.filter(Number.isFinite).length, RIVALS, `slot ${slot}: three heads always exist`);
    // 只有两台对手，所以永远有一个空位（存在位 = 0）。
    const present = [...out].filter((_, i) => i % RIVAL_FEATURES === 0);
    assert.equal(present.reduce((sum, on) => sum + on, 0), 2, `slot ${slot}: two rivals, not three`);
    // 自己永远不会出现在 peers 里：里程差不可能是 0 且位置也重合。
    for (const other of view.peers()) assert.notEqual(other.position, view.self().position);
  }
});

test("packViews: the slot under a rival is its own, not the array order", () => {
  const views = packViews([kart({ distance: 0 }), kart({ distance: 60 })], slot => slot === 1);
  const out = new Float32Array(RIVAL_DIM);
  writeRivalObservation(views[0]!.self(), views[0]!.peers(), out, 0);
  const head = [0, 1, 2].find(k => out[k * RIVAL_FEATURES] === 1)!;
  assert.equal(out[head * RIVAL_FEATURES + 5], 1, "slot 1 is the one told to be boosting");
  writeRivalObservation(views[1]!.self(), views[1]!.peers(), out, 0);
  const behind = [0, 1, 2].find(k => out[k * RIVAL_FEATURES] === 1)!;
  assert.equal(out[behind * RIVAL_FEATURES + 5], 0, "the trailing kart is not in a slipstream");
});

test("packViews: a finished kart stops occupying its rivals' heads", () => {
  const views = packViews([kart({ distance: 0 }), kart({ distance: 12, done: "finished" })]);
  const out = new Float32Array(RIVAL_DIM).fill(9);
  writeRivalObservation(views[0]!.self(), views[0]!.peers(), out, 0);
  for (const value of out) assert.equal(value, 0, "a retired rival must not hold a head");
});

test("packViews: values are read live, so a kart swap is not a stale snapshot", () => {
  const moving = kart({ distance: 5 });
  const view = packViews([kart({ distance: 0 }), moving])[0]!;
  const out = new Float32Array(RIVAL_DIM);
  writeRivalObservation(view.self(), view.peers(), out, 0);
  const before = out[1]!;
  (moving.world as any).getRouteState = () => ({ distance: 105 });
  writeRivalObservation(view.self(), view.peers(), out, 0);
  assert.ok(Math.abs(out[1]! - before - 1) < 1e-6, `gap must follow the kart: ${before} -> ${out[1]}`);
});

test("packViews: a non-finite mileage becomes zero instead of poisoning the network", () => {
  const views = packViews([kart({ distance: 0 }), kart({ distance: NaN })]);
  const out = new Float32Array(RIVAL_DIM);
  writeRivalObservation(views[0]!.self(), views[0]!.peers(), out, 0);
  for (const value of out) assert.ok(Number.isFinite(value));
});

test("pack views match the observation contract constants", () => {
  assert.equal(RIVAL_OBS_START, FINISH_OBS_DIM, "the rival block starts right after the solo 82");
  assert.equal(PACK_OBS_DIM, FINISH_OBS_DIM + RIVAL_DIM);
});
