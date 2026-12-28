export const snatchDefaults={requestIntervalMs:100,timeoutSec:5,preFireSec:2,staggerMs:5,laterStartMode:'priority_or_delay',laterDelaySec:3}

export const laterStartOptions=[
  ['together','优先课和随后课同时开始'],
  ['after_priority','优先课处理完后开始'],
  ['priority_or_delay','优先课处理完或经过指定秒数，以先到者为准'],
]

export function laterStartDescription(state) {
  if(state.laterStartMode==='together')return '随后课与优先课同时启动'
  if(state.laterStartMode==='after_priority')return '随后课在全部优先课处理完后启动'
  return `随后课在全部优先课处理完或开抢 ${state.laterDelaySec}s 后启动，以先到者为准`
}

export function migrateSnatchSettings(state,by) {
  if((state.version||1)<2) {
    Object.assign(state,snatchDefaults)
    for(const plan of state.plans) {
      plan.later=state.defer
        ? plan.groups.map(g=>by[g[0]]).filter(c=>c?.batch_type==='01').map(c=>c.key)
        : []
    }
    state.version=2
    state.timeoutDefaultMigrated=true
  }
  for(const key of ['windowSize','hedgeCount','maxInflight','maxRounds','retryMs',
    'pollTimeoutSec','strictVerify','preProbeMs','pollMs','keepAliveSec','defer']) delete state[key]
  state.preFireSec ??= snatchDefaults.preFireSec
  state.staggerMs ??= snatchDefaults.staggerMs
  if(!state.timeoutDefaultMigrated) {
    if(state.timeoutSec===2) state.timeoutSec=snatchDefaults.timeoutSec
    state.timeoutDefaultMigrated=true
  }
  for(const plan of state.plans) plan.later??=[]
  return state
}

export function snatchOptions(state,plan,groups,beginTimes,{mode,leakMode=false}) {
  return {
    mode,leak_mode:leakMode,
    request_interval_ms:state.requestIntervalMs,
    timeout_sec:state.timeoutSec,
    pre_fire_sec:state.preFireSec,
    stagger_ms:state.staggerMs,
    later_start_mode:state.laterStartMode,
    later_delay_sec:state.laterDelaySec,
    later_groups:groups.filter(g=>plan.later.includes(g.key)).map(g=>g.ids[0]),
    begin_times:beginTimes,
  }
}
