import test from 'node:test'
import assert from 'node:assert/strict'
import {snatchDefaults,migrateSnatchSettings,snatchOptions} from './web/snatch.js'
import {queue,settings} from './web/views.js'

const by={
  '1':{id:'1',key:'A',name:'A',teacher:'teacher1',tone:0,batch_type:'02'},
  '2':{id:'2',key:'A',name:'A',teacher:'teacher2',tone:0,batch_type:'02'},
  '3':{id:'3',key:'B',name:'B',teacher:'teacher3',tone:1,batch_type:'01'},
}

test('old settings are removed and old general-course delay is migrated per plan',()=>{
  const state={version:1,plans:[{groups:[['1','2'],['3']]}],defer:true,timeoutSec:6,
    windowSize:3,hedgeCount:1,maxInflight:8,maxRounds:60,strictVerify:true,keepAliveSec:40}
  migrateSnatchSettings(state,by)
  assert.equal(state.version,2)
  assert.deepEqual(state.plans[0].later,['B'])
  for(const [key,value] of Object.entries(snatchDefaults))assert.equal(state[key],value)
  for(const key of ['windowSize','hedgeCount','maxInflight','maxRounds','strictVerify','keepAliveSec','defer'])assert.ok(!(key in state))
  state.timeoutSec=4
  state.preFireSec=1.5
  state.staggerMs=10
  migrateSnatchSettings(state,by)
  assert.equal(state.timeoutSec,4)
  assert.equal(state.preFireSec,1.5)
  assert.equal(state.staggerMs,10)
  const v2Legacy={version:2,plans:[{groups:[['1']],later:[]}],requestIntervalMs:80,timeoutSec:3,laterStartMode:'together',laterDelaySec:2}
  migrateSnatchSettings(v2Legacy,by)
  assert.equal(v2Legacy.preFireSec,snatchDefaults.preFireSec)
  assert.equal(v2Legacy.staggerMs,snatchDefaults.staggerMs)
  assert.equal(v2Legacy.timeoutSec,3)
  const v2OldDefault={version:2,plans:[{groups:[['1']],later:[]}],requestIntervalMs:100,timeoutSec:2,laterStartMode:'priority_or_delay',laterDelaySec:3}
  migrateSnatchSettings(v2OldDefault,by)
  assert.equal(v2OldDefault.timeoutSec,5)
  assert.equal(v2OldDefault.timeoutDefaultMigrated,true)
  v2OldDefault.timeoutSec=2
  migrateSnatchSettings(v2OldDefault,by)
  assert.equal(v2OldDefault.timeoutSec,2)
})

test('submission options contain pacing and group timing without legacy scheduler controls',()=>{
  const state={...snatchDefaults},plan={later:['B']}
  const options=snatchOptions(state,plan,[{key:'A',ids:['1','2']},{key:'B',ids:['3']}],
    {'1':'2026-12-29 10:00:00','3':'2026-12-29 10:05:00'},{mode:'live_arm'})
  assert.deepEqual(options,{
    mode:'live_arm',leak_mode:false,request_interval_ms:100,timeout_sec:5,pre_fire_sec:2,stagger_ms:5,
    later_start_mode:'priority_or_delay',later_delay_sec:3,
    later_groups:['3'],begin_times:{'1':'2026-12-29 10:00:00','3':'2026-12-29 10:05:00'},
  })
})

test('settings show five submission inputs and the queue preserves independent start choices',()=>{
  const s={...snatchDefaults,plans:[],fixed:[],wishes:{},banned:[],monday:'',seed:0,theme:0,density:0}
  const html=settings({s,data:{browsers:[],updated:'test',campus:''},all:[],auth:{}})
  assert.match(html,/data-bind="useSavedLoginCredentials"/)
  assert.ok(!html.includes('id="loginPassword"'))
  assert.match(html,/class="settingsList"/)
  assert.equal((html.match(/class="settingsSection stack"/g)||[]).length,4)
  assert.ok(!html.includes('class="tiles'))
  const timing=html.match(/<div class="timingGrid">([\s\S]*?)<\/div>/)[1]
  assert.equal((timing.match(/<input/g)||[]).length,5)
  assert.ok(!/hedge|windowSize|maxInflight|strictVerify|两波流/.test(html))
  const list=queue({plan:{groups:[['1','2'],['3']],later:['B']},by,s,ui:{expanded:new Set()},list:[]})
  assert.match(list,/data-bind="start:A"/)
  assert.match(list,/data-bind="start:B"/)
  assert.match(list,/P2/)
  assert.match(list,/<option value="later" selected>随后选<\/option>/)
  for(const mode of ['together','after_priority']) {
    const view=settings({s:{...s,laterStartMode:mode},data:{browsers:[],updated:'test',campus:''},all:[],auth:{}})
    assert.ok(!view.includes('data-bind="laterDelaySec"'))
    assert.match(view,/data-bind="laterStartMode"/)
    assert.match(view,new RegExp(`<option value="${mode}" selected>`))
  }
  const saved=settings({
    s:{...s,useSavedLoginCredentials:true},
    data:{browsers:[],updated:'test',campus:''},
    all:[],auth:{},loginCredential:{configured:true,username:'student'}
  })
  assert.ok(saved.includes('id="loginPassword"'))
  assert.ok(saved.includes('student'))
})
