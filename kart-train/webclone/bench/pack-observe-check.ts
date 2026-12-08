// 红线校验：同一时刻、同一车群，训练侧（bench/kartrl.ts 的 RlEnv）与比赛侧（live/live-observe.ts 的
// Observer）算出来的 100 维观测必须逐位相等。母体只有单车的 live-ref 对照，本项目把对手块也纳进来。
//
// node pack-observe-check.mjs <track.1s> [racers=4] [ticks=2000] [kart=1587]
// 退出码 0 = 全部一致；1 = 有任何一维不同、对手块一次都没写进 1（说明车群没接近，等于没校验）。
import { KartEnv } from "./kartenv";
import { RlEnv, buildTrackInfo } from "./kartrl";
import { RaceProbe } from "./race-probe-core";
import { Observer, buildLiveTrack } from "../live/live-observe";
import { FINISH_OBS_DIM } from "./finish-context";
import { PACK_OBS_DIM, RIVAL_FEATURES, RIVAL_OBS_START, packViews } from "./rival-observe";
import { loadRailRegistry } from "./rail-config";

const [track, racersArg = "4", ticksArg = "2000", kartArg = "1587"] = process.argv.slice(2);
if (!track) throw Error("usage: pack-observe-check.mjs <track.1s> [racers] [ticks] [kart]");
const racers = Number(racersArg), maxTicks = Number(ticksArg), kartItemId = Number(kartArg);
if (!Number.isInteger(racers) || racers < 1 || racers > 8) throw Error("racers must be 1-8");
const trackId = track.split(/[\\/]/).pop()!.replace(/-track\.1s$/i, "");

const railConfig = await loadRailRegistry(track);
const shared = new KartEnv({ track, trackId, param: "practiceV1-param.xml", laps: 2, kartItemId,
  speedGrade: 7, version: "国服", railConfig });
const race = new RaceProbe(shared, true, true, true, racers);
const info = buildTrackInfo(shared);
const liveTrack = buildLiveTrack(shared.road.sections, shared.world.surface, trackId, shared.road.firstSection);
// 同一个视图对象喂给两侧：它只负责「从 KartEnv 现取一份对手快照」。尾流头直接拿 RaceProbe 自己的
// PackSlipstreams 窗口位，训练侧组内耦合用的也是同一个类，所以两边的第 6 个特征说的是同一件事。
const views = packViews(race.envs, slot => !!race.draft.states[slot]!.windowActive);

const trainers = race.envs.map((env, slot) => {
  // RlEnv normally owns its KartEnv; here it borrows the one the race is driving, so both sides look
  // at the very same vehicle on the very same tick.
  const rl = new RlEnv(shared, info, { repeat: 2, maxSteps: 1_000_000, officialProb: 1, rng: () => 0,
    finishAware: true }, env);
  rl.attachRivals(views[slot]!);
  return rl;
});
const pages = race.envs.map((_, slot) => {
  const observer = new Observer(shared.world.surface, liveTrack, PACK_OBS_DIM, 2, false);
  observer.attachRivals(views[slot]!);
  return observer;
});

// 82 维的老路径必须原样不动：没接对手的 RlEnv / Observer 仍然是 82 维，母体存档照旧能用。
if (new RlEnv(shared, info, { repeat: 2, maxSteps: 1000, officialProb: 1, rng: () => 0 }).obs.length !== FINISH_OBS_DIM)
  throw Error(`a driver without rivals must stay ${FINISH_OBS_DIM}-dimensional`);
if (new Observer(shared.world.surface, liveTrack, FINISH_OBS_DIM, 2, false).obs.length !== FINISH_OBS_DIM)
  throw Error(`the page observer without rivals must stay ${FINISH_OBS_DIM}-dimensional`);

/** 每席位一个固定驾驶风格：油门到底 + 按席位错相的方向与漂移，让车群真的挤到一起发生接近。 */
const keysFor = (slot: number, tick: number) => {
  const swing = (tick / 40 + slot) % 6;
  return { left: swing < 1, right: swing > 4.6, up: true, down: false,
    drift: slot % 2 === 0 && swing > 2 && swing < 4, boost: tick % 240 < 30, exceed: false };
};

let compared = 0, differing = 0, largest = 0, rivalHeads = 0, nearestGap = 0, firstDifference = "";
for (let tick = 0; tick < maxTicks && race.envs.some(env => !env.done); tick++) {
  race.step(race.envs.map((_, slot) => keysFor(slot, tick)));
  if ((tick + 1) % 2) continue;                 // 决策节奏 repeat=2：只在决策边界比对
  for (let slot = 0; slot < race.envs.length; slot++) {
    const env = race.envs[slot]!;
    if (env.done) continue;
    const route = env.world.getRouteState(env.v);
    const training = trainers[slot]!.syncObservation();
    const page = pages[slot]!;
    page.observe(env.v, route.section, false, [0, 0, 0, 0, 0], false, route);
    compared++;
    for (let i = 0; i < PACK_OBS_DIM; i++) {
      if (Object.is(training[i], page.obs[i])) continue;
      differing++;
      largest = Math.max(largest, Math.abs(training[i]! - page.obs[i]!));
      firstDifference ||= `tick ${tick} slot ${slot} value ${i}: training ${training[i]}, page ${page.obs[i]}`;
    }
    for (let head = 0; head < PACK_OBS_DIM - RIVAL_OBS_START; head += RIVAL_FEATURES) {
      if (training[RIVAL_OBS_START + head] !== 1) continue;
      rivalHeads++;
      nearestGap = Math.max(nearestGap, Math.abs(training[RIVAL_OBS_START + head + 1]!));
    }
  }
}

console.log(`RESULT dim=${PACK_OBS_DIM} track=${trackId} kart=${kartItemId} racers=${racers} decisions=${compared}`);
console.log(`RESULT rival heads filled=${rivalHeads} (${(rivalHeads / Math.max(1, compared)).toFixed(2)} per decision), ` +
  `largest |gap| seen=${nearestGap.toFixed(2)} (= ${(nearestGap * 100).toFixed(0)} m)`);
console.log(`RESULT values compared=${compared * PACK_OBS_DIM} differing=${differing}${differing ? ` largest=${largest}` : ""}`);
if (firstDifference) console.log(`RESULT first difference: ${firstDifference}`);
// 对手块一次都没写进 1，说明车群根本没接近，这个校验什么都没验证到 —— 当作失败。
const passed = !differing && compared > 0 && rivalHeads > 0;
console.log(`RESULT ${passed ? "same" : "DIFFERENT"}`);
process.exit(passed ? 0 : 1);
