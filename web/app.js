import {prepare,conflict,issues,solve,unique,escape as e,periods,defaults,setPeriods,blocked} from './scheduler.js'
import {timetable,ghostMarkup} from './timetable.js'
import {calendar,download,png} from './exporter.js'
import {shell,planner,library,smart,command,radar,settings,results,diagList,tool,btn,chip,select,icon,timingOptions} from './views.js'
import {snatchDefaults,migrateSnatchSettings,snatchOptions,laterStartDescription} from './snatch.js'

const $=selector=>document.querySelector(selector), dialog=$('dialog')
const ui={q:'',tab:0,cell:'',expanded:new Set(),safe:false,open:false,star:false,
  sort:'default',grouped:true,bundleToggle:new Map(),expandAll:null,addTo:'priority',nature:'all'}
const watch={on:false,count:0,updated:''}
const newRun=()=>({active:false,live:false,overloadCount:0,rateLimitCount:0,log:[],steps:{}})
const remoteRunning=status=>['syncing','starting','running','offline','stopping'].includes(status)
let s,data,all,by,page=0,offset=0,ws,run=newRun(),options,solutions,drag,toastTimer,audio
let auth={connected:false,source:'none',cdp_open:false,clock_synced:false,server_offset_ms:0,rtt_ms:null}
let loginCredential={configured:false,username:''}
let remoteConfig={enabled:false,servers:[]}
let localRunDone=false,remoteRunNodes={},stopPending=false,stopSummary=null
let diag=null
let previewId=null, previewTimer=null
let autoSnatchQueue=[]

const plan=()=>s.plans[s.active]
const fixed=()=>s.fixed.map(i=>by[i]).filter(Boolean)
const primary=()=>plan().groups.map(g=>g.find(id=>by[id])).filter(Boolean).map(id=>by[id]).filter(c=>!fixed().some(x=>x.key===c.key))
const list=()=>[...fixed(),...primary()]
const mergedBatches=()=>{
  const base=data?.batches||[]
  const live=auth?.batches||[]
  if(!live.length) return base
  const map=new Map(base.map(b=>[b.code,{...b}]))
  for(const lb of live) {
    if(!lb?.code) continue
    map.set(lb.code,{...(map.get(lb.code)||{}),...lb})
  }
  return [...map.values()]
}
const batch=()=>{
  const bs=mergedBatches()
  return bs.find(b=>b.code===s?.batch)||bs[0]||{code:'',name:'暂无批次',type_code:'02',begin_time:''}
}
const targetBatchFor=groups=>{
  const bs=mergedBatches()
  const firstCid=groups?.[0]?.find?.(id=>by?.[id])
  const firstCourse=firstCid?by[firstCid]:null
  if(firstCourse?.batch_code) {
    const matched=bs.find(b=>b.code===firstCourse.batch_code)
    if(matched) return matched
  }
  if(firstCourse?.batch_begin_time) {
    return {code:firstCourse.batch_code||'',name:firstCourse.batch_name||'',type_code:firstCourse.batch_type||'02',begin_time:firstCourse.batch_begin_time}
  }
  return batch()
}
const activeQueueGroups=()=>{
  const gs=primary().map(c=>plan().groups.find(g=>g.includes(c.id))?.filter(id=>by[id])).filter(g=>g?.length)
  return gs
}
const online=()=>ws?.readyState===1
const syncRunActive=()=>{
  run.active=stopPending||!localRunDone||(!stopSummary&&Object.values(remoteRunNodes).some(node=>remoteRunning(node.status)))
}
const context=()=>({s,data,all,by,page,ui,list:list(),plan:plan(),run,online:online(),offset,batch:batch(),
  batches:mergedBatches(),targetBatch:targetBatchFor(run.groups||activeQueueGroups()),watch,auth,diag,loginCredential,
  remoteConfig,remoteRunNodes,stopPending,stopSummary})
const toggle=(a,k)=>a.includes(k)?a.filter(x=>x!==k):[...a,k]
const icons=()=>window.lucide?.createIcons()
const effectiveOffsetMs=()=>auth?.clock_synced?(offset+(auth.server_offset_ms||0)):offset
const time=()=>new Date(Date.now()+effectiveOffsetMs()).toLocaleTimeString('zh-CN',{hour12:false})

function notify(text) {
  const box=$('#toast')
  if(dialog.open)dialog.append(box)
  else document.body.append(box)
  box.textContent=text
  clearTimeout(toastTimer)
  toastTimer=setTimeout(()=>box.textContent='',3600)
}
async function api(url,opts) {
  const r=await fetch('/api/'+url,opts)
  if(!r.ok) {
    const txt=await r.text().catch(()=>'')
    throw Error(txt||('本地服务请求失败 '+r.status))
  }
  return r.json()
}
const postApi=(url,body={})=>api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})

let writes=Promise.resolve(),dirty=false
function save() {
  const body=JSON.stringify(s)
  dirty=true
  writes=writes.then(()=>api('state',{method:'PUT',headers:{'Content-Type':'application/json'},body}))
    .then(()=>{if(body===JSON.stringify(s))dirty=false})
    .catch(()=>notify('保存失败，请检查本地服务并导出备份'))
}
window.addEventListener('beforeunload',ev=>{if(dirty){ev.preventDefault();ev.returnValue=true}})

async function sync() {
  const start=Date.now()
  const res=await api('clock')
  offset=Math.round(res.now-(Date.now()+start)/2)
  auth.clock_synced=Boolean(res.clock_synced)
  if(res.clock_synced) {
    auth.server_offset_ms=res.server_offset_ms
    auth.rtt_ms=res.rtt_ms
  }
}

async function syncServerClock() {
  notify('正在与教务服务器校准时间...')
  const start=Date.now()
  const res=await postApi('time/sync',{})
  if(res.now) offset=Math.round(res.now-(Date.now()+start)/2)
  auth.clock_synced=Boolean(res.clock_synced)
  auth.server_offset_ms=res.server_offset_ms||0
  auth.rtt_ms=res.rtt_ms??null
  render()
  if(res.ok && res.clock_synced) {
    const offSec=(res.server_offset_ms/1000)
    notify(`教务对时成功：偏差 ${offSec>=0?'+':''}${offSec.toFixed(3)}s · RTT ${res.rtt_ms??'-'}ms`)
  } else {
    notify('教务对时失败：'+(res.error||'请检查网络连通性'))
  }
  return res
}

async function fetchAuthStatus(silent=true) {
  try {
    auth=await api('auth/status')
    if(!silent) render()
  } catch {}
}

async function refreshAuth(source='auto',reloadTab=false) {
  notify(source==='cdp'?'正在从调试浏览器自动提取 Cookie 与 Token...':'正在校验认证信息...')
  const st=await postApi('auth/refresh',{source,cdp_port:+(s?.cdpPort||9222),reload_tab:reloadTab})
  auth=st
  render()
  if(st.connected) {
    const syncTip=st.clock_synced?`对时 ${(st.server_offset_ms/1000).toFixed(2)}s`:'未对时'
    notify(`认证成功：${st.student_name} (${st.source.toUpperCase()} · ${syncTip})`)
  } else {
    notify('未获取到有效 Token：'+(st.error||'请先在调试浏览器中登录'))
  }
  return st
}

function tick() {
  if(!s)return
  const eff=effectiveOffsetMs()
  if($('#clock')) {
    const tag=auth?.clock_synced?`${(auth.server_offset_ms/1000)>=0?'+':''}${(auth.server_offset_ms/1000).toFixed(2)}s`:`未对时`
    $('#clock').textContent=`${time()} (${tag})`
    $('#clock').className=`chip ${auth?.clock_synced?'tone0':'tone1'}`
  }
  const tb=targetBatchFor(run.groups||activeQueueGroups())
  const beginStr=tb?.begin_time||''
  const parsedMs=beginStr?Date.parse(beginStr.replace(' ','T')+'+08:00'):NaN
  if(!Number.isFinite(parsedMs)) {
    if($('#countdown')) $('#countdown').textContent='--:--:--.---'
    return
  }
  const ms=Math.max(0,parsedMs-Date.now()-eff)
  if($('#countdown'))$('#countdown').textContent=[Math.floor(ms/3600000),Math.floor(ms/60000)%60,Math.floor(ms/1000)%60]
    .map(n=>String(n).padStart(2,'0')).join(':')+'.'+String(ms%1000).padStart(3,'0')
}

function connect() {
  ws=new WebSocket(`ws://${location.host}/ws`)
  ws.onopen=()=>{shell(context());icons();tick()}
  ws.onclose=()=>{
    if(run.active)run.log.unshift('WebSocket 连接断开，任务已停止')
    run.active=false
    render()
    setTimeout(connect,2500)
  }
  ws.onmessage=ev=>{
    const m=JSON.parse(ev.data)
    if(m.type==='assist') {
      notify(m.message)
      return
    }
    if(m.type==='assist_done') {
      if(m.auth) { auth=m.auth; sync().finally(()=>render()) }
      notify(m.message)
      return
    }
    if(m.type==='auth_recovered') {
      if(m.auth) { auth=m.auth; render() }
      notify(m.message)
      return
    }
    if(m.type==='auth_dropped') {
      if(m.auth) { auth=m.auth; render() }
      notify(m.message)
      if(s.notify && window.Notification?.permission==='granted') {
        new Notification('暨大选课工作台 · 登录已掉线',{body:'已自动置顶调试浏览器，请划一下滑块恢复登录'})
      }
      if(s.sound) {
        enableSound()
        if(audio) {
          for(const [delay,freq] of [[0,660],[0.18,880],[0.36,660]]) {
            const osc=audio.createOscillator(),gain=audio.createGain()
            osc.frequency.value=freq
            gain.gain.setValueAtTime(.14,audio.currentTime+delay)
            gain.gain.exponentialRampToValueAtTime(.001,audio.currentTime+delay+.16)
            osc.connect(gain).connect(audio.destination)
            osc.start(audio.currentTime+delay)
            osc.stop(audio.currentTime+delay+.17)
          }
        }
      }
      return
    }
    if(m.type==='remote_status') {
      if(m.node) {
        remoteRunNodes[m.node_id||m.node]={
          id:m.node_id||m.node,
          name:m.node,
          status:m.status||'unknown',
          message:m.message||'',
          attempt:m.attempt||0,
          updated_at:m.updated_at||Date.now()/1000,
        }
        syncRunActive()
        run.log.unshift(`${time()}  [${m.node}] ${m.status||'状态'}${m.message?' · '+m.message:''}`)
      }
      else if(m.message)run.log.unshift(`${time()}  ${m.message}`)
      run.log.splice(160)
      if(page===1||page===2)render()
      return
    }
    if(m.type==='stop_started') {
      stopPending=true
      stopSummary=null
      run.log.unshift(`${time()}  正在等待本机和 ${m.nodes?.length||0} 台远端服务器确认停止`)
      syncRunActive()
      if(page===1||page===2)render()
      return
    }
    if(m.type==='stop_summary') {
      stopPending=false
      stopSummary=m
      for(const item of Object.values(m.nodes||{})) {
        remoteRunNodes[item.node_id||item.node]={
          id:item.node_id||item.node,
          name:item.node,
          status:item.status||'unknown',
          message:item.message||'',
          attempt:item.attempt||0,
          updated_at:item.updated_at||Date.now()/1000,
        }
      }
      const failed=Object.values(m.nodes||{}).filter(item=>['error','offline','timeout'].includes(item.status)).length
      run.log.unshift(`${time()}  停止汇总：${failed?`${failed} 台远端服务器未确认`:'本机和远端服务器均已结束'}`)
      syncRunActive()
      if(page===1||page===2)render()
      return
    }
    if(m.type==='stop_retry_started') {
      run.log.unshift(`${time()}  [${m.node_id}] 已开始重试停止`)
      if(page===1||page===2)render()
      return
    }
    if(m.type==='remote_sync') {
      const retry=m.complete?`同步${m.ok?'成功':'最终失败'}`:`第 ${m.attempt||'?'} 次尝试${m.ok?'成功':'失败'}`
      run.log.unshift(`${time()}  [凭证同步] ${m.name} ${retry}${m.detail?` · ${m.detail}`:''}`)
      run.log.splice(160)
      if(page===1||page===2)render()
      if(m.complete&&!m.ok)notify(`${m.name} 凭证同步失败，已完成重试`)
      return
    }
    if(m.type==='remote_event') {
      const ev=m.event||{}
      if(ev.type==='step') {
        run.log.unshift(`${time()}  [${m.node}] ${ev.cid||''} P${ev.rank||''} ${ev.phase||''}${ev.detail?' · '+ev.detail:''}`)
        if(ev.phase==='实操成功')notify(`${m.node} 已由官方课表确认选中 ${ev.cid||''}`)
      } else if(ev.type==='log')run.log.unshift(`${time()}  [${m.node}] ${ev.text||''}`)
      else if(ev.type==='verified') {
        const ids=(ev.class_ids||[]).filter(id=>by[id])
        if(ids.length){s.fixed=unique([...s.fixed,...ids]);save()}
        run.log.unshift(`${time()}  [${m.node}] 官方课表确认已选 ${ids.length} 门`)
      } else if(ev.type==='done')run.log.unshift(`${time()}  [${m.node}] 远端任务结束 · 成功 ${ev.success_count||0} 组`)
      else if(ev.type==='error')run.log.unshift(`${time()}  [${m.node}] 远端任务错误 · ${ev.message||''}`)
      run.log.splice(160)
      if(page===1||page===2)render()
      return
    }
    if(m.type==='step') {
      run.steps[m.group]=m
      if(m.overload_count!=null) run.overloadCount=m.overload_count
      if(m.rate_limit_count!=null) run.rateLimitCount=m.rate_limit_count
      run.log.unshift(`${time()}  ${m.cid}  P${m.rank} ${m.phase}${m.detail?' · '+m.detail:''}`)
    } else if(m.type==='log') {
      run.log.unshift(`${time()}  ${m.text}`)
    } else if(m.type==='verified') {
      const ids=(m.class_ids||[]).filter(id=>by[id])
      if(ids.some(id=>!s.fixed.includes(id))) {
        s.fixed=unique([...s.fixed,...ids])
        save()
      }
      run.log.unshift(`${time()}  官方已选已更新，共 ${m.class_ids?.length||0} 门`)
    } else {
      if(m.type==='stopped')stopPending=false
      localRunDone=true
      syncRunActive()
      if(m.overload_count!=null) run.overloadCount=m.overload_count
      if(m.rate_limit_count!=null) run.rateLimitCount=m.rate_limit_count
      run.log.unshift(`${time()}  `+(m.type==='done'?`实操结束 · 成功 ${m.success_count||0} 组 · 未中 ${m.failed_count||0} 组 · ${m.ms} ms`:m.message||'任务已停止'))
      if(m.type==='error') notify(m.message||'执行出错')
      // 若捡漏自动秒抢队列中仍有待抢课程，顺序依次提交下一门（绝不丢失同轮多门放余量）
      if(m.type==='done' && autoSnatchQueue.length && watch.on && s.autoSnatch && auth.connected && online()) {
        while(autoSnatchQueue.length) {
          const nextCid=autoSnatchQueue.shift()
          const nextCourse=by[nextCid]
          if(!nextCourse) continue
          const alreadyGot=s.fixed.some(fid=>by[fid]?.key===nextCourse.key)
          if(alreadyGot) continue
          history(`[自动秒抢] 队列顺延提交：${nextCourse.name} · ${nextCourse.teacher}`)
          save()
          executeLive({mode:'liveSingle',groups:[[nextCid]],leakMode:true,stayOnPage:true})
          break
        }
      }
    }
    run.log.splice(160)
    if(page===1||page===2)render()
  }
}

function prepareGroups(mode) {
  const isGeneral=id=>by[id]?.batch_type==='01'
  let groups=primary().map(c=>plan().groups.find(g=>g.includes(c.id))?.filter(id=>by[id])).filter(g=>g?.length)
  if(mode==='generalRun'||mode==='liveGeneral') groups=groups.filter(g=>isGeneral(g[0]))
  if(!groups.length){notify('当前没有可提交的课程');return null}
  if(issues(list()).length){review();return null}
  return groups
}

function findBackupConflicts(groups) {
  const bad=[]
  for(const g of groups) {
    for(const id of g.slice(1)) {
      const c=by[id]
      if(!c) continue
      const reasons=issues([...list().filter(x=>x.key!==c.key),c])
      if(reasons.length) bad.push({c,reasons})
    }
  }
  return bad
}

function askConfirmLive(mode,singleId=null) {
  if(run.active)return notify('已有任务正在运行，请先停止')
  if(!online())return notify('本地服务离线')
  if(!auth.connected) {
    openConnectionModal()
    return notify('实操前请先完成 CDP 自动抓 Token 或导入 cURL')
  }
  const groups=singleId?[[singleId]]:prepareGroups(mode)
  if(!groups)return
  const tb=targetBatchFor(groups)
  const beginTime=tb?.begin_time||''
  const batchTimes=unique(groups.map(g=>targetBatchFor([g])?.begin_time).filter(Boolean))
  const badBackups=singleId?[]:findBackupConflicts(groups)
  const titleMap={
    liveArm:'确认启动【实操倒计时待命】',
    liveNow:'确认启动【立即实操开抢】',
    liveGeneral:'确认启动【实操提交通选预选】',
    liveSingle:'确认【实操秒抢单门课程】',
  }
  const clockDesc=auth.clock_synced
    ? `已校准教务时间（偏差 ${(auth.server_offset_ms/1000)>=0?'+':''}${(auth.server_offset_ms/1000).toFixed(3)}s）`
    : '当前未完成教务对时（暂按本机时间，强烈建议先点「校准时间」）'
  const startDesc=mode==='liveSingle'?'单课立即启动':`优先课全量启动，${laterStartDescription(s)}`
  const desc=mode==='liveArm'
    ? `将按${clockDesc}等待各自批次开抢。${startDesc}。每课每 ${s.requestIntervalMs}ms 发起请求，超时 ${s.timeoutSec}s。`
    : `将向 volunteer.do 发起真实选课请求。${startDesc}，每课每 ${s.requestIntervalMs}ms 发起请求，超时 ${s.timeoutSec}s。`
  window.__pendingLive={mode,groups,beginTime,leakMode:mode==='liveSingle',stayOnPage:mode==='liveSingle'&&page===2}
  show(titleMap[mode]||'确认实操抢课',`<div class="stack">
    <p>${e(desc)}</p>
    <div class="flow">
      ${chip(`账号：${auth.student_name} (${auth.student_code})`,0)}
      ${chip(`共 ${groups.length} 组课程`,2)}
      ${chip(`优先抢 ${groups.filter(g=>!plan().later.includes(by[g[0]].key)).length} 组 · 随后选 ${groups.filter(g=>plan().later.includes(by[g[0]].key)).length} 组`,3)}
      ${!auth.clock_synced?chip('未对时 · 建议先校准时间',4):chip(`目标批次：${tb?.name||tb?.code||'默认'}`,0)}
      ${batchTimes.length>1?chip(`共 ${batchTimes.length} 个开抢时间，各批次独立启动`,1):''}
      ${badBackups.length?chip(`注意：含 ${badBackups.length} 个存在时间冲突的备选班`,4):''}
      ${chip('安全护栏：绝不自动退课',1)}
    </div>
    <small>队列顺序：${e(groups.map(g=>by[g[0]]?.name||g[0]).join(' → '))}</small>
    <div class="flow">
      ${!auth.clock_synced?btn('syncTime','先校准时间','','tone3'):''}
      ${btn('close','取消','','tone5')}
      ${btn('confirmLive','确认启动实操','','primary')}
    </div>
  </div>`)
}

function executeLive({mode,groups,beginTime,leakMode=false,stayOnPage=false}) {
  const modeMap={liveArm:'live_arm',liveNow:'live_now',liveGeneral:'live_general',liveSingle:'live_single'}
  const effBegin=beginTime??targetBatchFor(groups)?.begin_time??''
  run={...newRun(),groups,active:true,live:true}
  localRunDone=false
  stopPending=false
  stopSummary=null
  remoteRunNodes={}
  if(remoteConfig.enabled)for(const node of remoteConfig.servers.filter(x=>x.enabled)) {
    const id=node.id||node.name||node.host
    remoteRunNodes[id]={id,name:node.name||node.host,status:'starting',message:'',attempt:0,updated_at:Date.now()/1000}
  }
  run.log.push(`${time()}  [LIVE] 启动真实抢课引擎 (${modeMap[mode]}${mode==='liveArm'&&effBegin?' · 目标 '+effBegin:''})`)
  ws.send(JSON.stringify({
    type:'snatch',
    confirm_live:true,
    groups,
    wishes:s.wishes||{},
    options:snatchOptions(s,plan(),groups.map(g=>({key:by[g[0]].key,ids:g})),
      Object.fromEntries(groups.flatMap(g=>g.map(cid=>[cid,targetBatchFor([[cid]])?.begin_time||effBegin]))),
      {mode:modeMap[mode]||'live_now',leakMode:Boolean(leakMode)}),
  }))
  if(!stayOnPage) page=1
  render()
}

function indexCourses() {
  all=Object.values({...data.courses,...s.extra}).map(prepare)
  by=Object.fromEntries(all.map(c=>[c.id,c]))
}
function findMissingIds() {
  const ids=[...s.fixed,...s.radar,...s.plans.flatMap(p=>p.groups.flat())]
  return unique(ids.filter(id=>!by[id]))
}
function showMissingModal(missing) {
  show('发现本地目录缺失的历史班号',`<div class="stack">
    <p>当前课程目录中缺少 ${missing.length} 个历史方案/已选/雷达中记录的教学班，已自动隔离以防工作台异常锁死。</p>
    <small>缺失班号：${e(missing.slice(0,12).join('、'))}${missing.length>12?' 等':''}</small>
    <div class="flow">
      ${btn('cleanMissing','一键清理缺失班号','','primary')}
      ${btn('openCloudScan','重新云端抓课','','tone0')}
      ${btn('close','暂不处理','','tone5')}
    </div>
  </div>`)
}
function cleanMissingIds() {
  s.fixed=s.fixed.filter(id=>by[id])
  s.radar=s.radar.filter(id=>by[id])
  for(const p of s.plans) {
    p.groups=p.groups.map(g=>g.filter(id=>by[id])).filter(g=>g.length)
  }
  dialog.close()
  commit(true)
  notify('已清理全部缺失班号')
}
function syncValidBatch() {
  const batches=data?.batches||[]
  if(!batches.length) return false
  if(!batches.some(b=>b.code===s.batch)) {
    s.batch=(batches.find(b=>b.type_code==='02')||batches[0]).code
    return true
  }
  return false
}
function initial() {
  const groups=new Map()
  for(const id of data.reference||[]) {
    const c=data.courses[id]
    if(!c)continue
    if(!groups.has(c.course_number))groups.set(c.course_number,[])
    groups.get(c.course_number).push(id)
  }
  return {version:2,plans:[{name:'参考方案',groups:[...groups.values()].map(a=>a.slice(0,3)),later:[]}],active:0,
    seed:0,theme:0,density:0,batch:(data.batches?.find(b=>b.type_code==='02')||data.batches?.[0])?.code||'',
    stars:[],banned:[],notes:{},fixed:[],wishes:{},extra:{},history:[],radar:[],interval:4,
    delay:350,notify:false,sound:true,autoSnatch:false,sessionGuard:true,afterLoginBrowser:'minimize',
    useSavedLoginCredentials:false,cdpPort:9222,
    ...snatchDefaults,
    browser:data.browsers?.[0]||'',monday:''}
}
function validate(p) {
  if(typeof p?.name!=='string'|| !Array.isArray(p.groups) || p.groups.length>100)throw Error('方案格式不正确')
  const keys=new Set()
  for(const g of p.groups) {
    if(!Array.isArray(g)||!g.length||g.length>3||unique(g).length!==g.length||
      !g.every(id=>typeof id==='string'&&Object.hasOwn(by,id)&&by[id].key===by[g[0]].key)||
      keys.has(by[g[0]].key)) throw Error('方案含未知或重复教学班，请先核对课程目录')
    keys.add(by[g[0]].key)
  }
  if(p.later!==undefined&&(!Array.isArray(p.later)||!p.later.every(k=>keys.has(k))))throw Error('方案中的启动顺序无效')
}
function render(animatePage=false) {
  const scrolls=[...document.querySelectorAll('main .scroll')].map(el=>el.scrollTop)
  const libraryBox=$('#library')?.getBoundingClientRect()
  const anchor=libraryBox&&[...document.querySelectorAll('#library .bundleHead,#library article[data-hover]')].find(el=>{
    const box=el.getBoundingClientRect()
    return box.bottom>libraryBox.top&&box.top<libraryBox.bottom
  })
  const anchorSelector=anchor&&(anchor.matches('.bundleHead')
    ?`[data-bundle="${CSS.escape(anchor.closest('[data-bundle]').dataset.bundle)}"] .bundleHead`
    :`article[data-hover="${CSS.escape(anchor.dataset.hover)}"]`)
  const anchorOffset=anchor&&anchor.getBoundingClientRect().top-libraryBox.top
  document.body.className=`seed${s.seed} ${s.theme===1||s.theme===2&&dark.matches?'dark':''} ${s.density?'comfort':''}`
  const ctx=context()
  shell(ctx)
  $('main').innerHTML=[planner,command,radar,settings][page](ctx)
  if(!animatePage) $('main').firstElementChild?.classList.remove('pageEnter')
  if(!page)grid()
  icons()
  tick()
  document.querySelectorAll('main .scroll').forEach((el,i)=>el.scrollTop=scrolls[i]||0)
  const restored=anchorSelector&&$('#library')?.querySelector(anchorSelector)
  if(restored)$('#library').scrollTop+=restored.getBoundingClientRect().top-$('#library').getBoundingClientRect().top-anchorOffset
}
function commit(reset=false) {
  for(const p of s.plans)p.later=p.later.filter(key=>p.groups.some(g=>by[g[0]]?.key===key))
  if(reset&&!run.active)run=newRun()
  save()
  render()
}
function grid(forceDays=0) {
  if(!$('#grid'))return
  previewId=null
  clearTimeout(previewTimer)
  const courses=list()
  $('#grid').innerHTML=timetable(courses,null,ui.cell,forceDays)
  for(const el of document.querySelectorAll('#grid .lesson')) {
    if(s.fixed.includes(el.dataset.id))el.classList.add('locked')
  }
  const hint=$('#hint')
  if(hint){hint.className='';hint.textContent=''}
}

function applyPreview(ghost) {
  const sched=$('#grid .schedule')
  const hint=$('#hint')
  if(!sched||!hint)return
  const nextId=ghost?ghost.id:null
  if(nextId===previewId)return

  const curDays=Number(sched.dataset.days||5)
  const courses=list()
  const baseNeeds7=courses.some(c=>c.slots.some(sl=>sl.day>=5))
  const ghostNeeds7=ghost?.slots?.some(sl=>sl.day>=5)
  if(ghostNeeds7 && curDays<7) { grid(7); return applyPreview(ghost) }
  if(!ghost && !baseNeeds7 && curDays>5) { grid(5); return }

  previewId=nextId
  const layer=sched.querySelector('.previewLayer')
  if(!layer)return

  for(const old of layer.querySelectorAll('.ghost:not(.ghost-exit)')) {
    old.classList.remove('ghost-enter')
    old.classList.add('ghost-exit')
    setTimeout(()=>old.remove(),210)
  }

  sched.classList.toggle('previewing',Boolean(ghost))
  for(const el of sched.querySelectorAll('.lesson:not(.ghost)')) {
    el.classList.remove('selfFocus','replacing','clashFocus')
  }

  if(!ghost) {
    hint.classList.remove('show','isBad','isInfo')
    return
  }

  if(courses.some(c=>c.id===ghost.id)) {
    for(const el of sched.querySelectorAll(`.lesson[data-id="${CSS.escape(ghost.id)}"]`)) el.classList.add('selfFocus')
    hint.textContent=`已在课表中 · ${ghost.name} (${ghost.teacher} · ${ghost.short||'时间待核'})`
    hint.className='show isInfo'
    return
  }

  const isLockedCourse=fixed().some(c=>c.key===ghost.key)
  const sameCourse=isLockedCourse?null:courses.find(c=>c.key===ghost.key)
  const checkAgainst=sameCourse?courses.filter(c=>c.key!==ghost.key):courses
  const clashes=checkAgainst.filter(c=>conflict(c,ghost))

  if(sameCourse) {
    for(const el of sched.querySelectorAll(`.lesson[data-id="${CSS.escape(sameCourse.id)}"]`)) el.classList.add('replacing')
  }
  for(const hit of clashes) {
    for(const el of sched.querySelectorAll(`.lesson[data-id="${CSS.escape(hit.id)}"]`)) el.classList.add('clashFocus')
  }

  const html=ghostMarkup(ghost,clashes,Boolean(sameCourse))
  if(html) layer.insertAdjacentHTML('beforeend',html)

  if(clashes.length) {
    const msgs=clashes.map(c=>`${conflict(c,ghost)}：${c.name} (${c.teacher})`)
    hint.textContent=`⚠ ${msgs.join(' / ')}`
    hint.className='show isBad'
  } else if(sameCourse) {
    hint.textContent=`替换预览 · ${ghost.name}：${sameCourse.teacher} (${sameCourse.short})  →  ${ghost.teacher} (${ghost.short||'时间待核'})`
    hint.className='show isInfo'
  } else {
    hint.textContent=`新增预览 · ${ghost.name} (${ghost.teacher} · ${ghost.short||'时间待核'})`
    hint.className='show isInfo'
  }
}

function schedulePreview(ghost) {
  clearTimeout(previewTimer)
  if(ghost) previewTimer=setTimeout(()=>applyPreview(ghost),previewId?20:35)
  else previewTimer=setTimeout(()=>applyPreview(null),75)
}

function show(title,body,wide=false) {
  const toast=$('#toast')
  document.body.append(toast)
  dialog.className=wide?'wide':''
  dialog.innerHTML=`<div class="row dialogTitle"><h2>${title}</h2><div class="grow"></div>${tool('close','x','关闭')}</div>${body}`
  if(!dialog.open)dialog.showModal()
  icons()
}

function openConnectionModal() {
  const a=auth||{}
  show('认证连接 (CDP / cURL)',`<div class="stack">
    <div class="flow">
      ${chip(a.connected?`${a.source.toUpperCase()} 已认证 · ${a.student_name} (${a.student_code})`:'当前未认证',a.connected?0:4)}
      ${chip(`CDP :${a.cdp_port||s.cdpPort||9222} ${a.cdp_open?'在线':'未启动'}`,a.cdp_open?0:1)}
      ${a.token_preview?chip('Token '+a.token_preview,2):''}
      ${a.last_verified_at?chip('最近验证 '+a.last_verified_at,3):''}
      ${chip(a.clock_synced?`对时 ${(a.server_offset_ms/1000).toFixed(3)}s`:'未对时',a.clock_synced?0:1)}
    </div>
    ${a.error?`<small style="color:var(--red)">${e(a.error)}</small>`:''}
    <small>推荐方式：点「一键唤起调试浏览器」过滑块登录后，工作台自动捕获完整 Cookie（含 HttpOnly）与 Token，并自动进目标选课轮次。</small>
    <div class="flow">
      ${btn('launchCdp','一键唤起调试浏览器','','primary')}
      ${a.cdp_open?btn('refreshCdp','立即自动抓 Token','','tone0'):btn('openCurl','粘贴 / 刷新 cURL','','tone2')}
      ${!a.clock_synced?btn('syncTime','校准教务时间','','tone3'):''}
    </div>
    <details class="advBox"><summary>高级浏览器操作 / 备用 cURL</summary>
      <div class="flow" style="margin-top:8px">
        ${btn('assistLogin','自动点登录 / 进选课轮次','','tone0')}
        ${btn('bringFront','置顶调试浏览器','','tone5')}
        ${btn('reloadCdp','刷新页面续签 Token','','tone1')}
        ${a.cdp_open?btn('closeBrowser','关闭调试浏览器','','tone4'):''}
        ${btn('openCurl','粘贴 / 刷新 cURL','','tone2')}
      </div>
    </details>
  </div>`)
}

function openCurlModal() {
  show('刷新 / 粘贴 cURL 认证',`<div class="stack">
    <small>从浏览器 F12 → Network 复制任意 jwxk.jnu.edu.cn 请求为 cURL（兼容 Chrome / Edge / Cent Browser），粘贴到下方并验证；若留空则直接重新读取磁盘上的 curl_input.txt。</small>
    <textarea id="curlInput" rows="6" placeholder="粘贴 curl 'https://jwxk.jnu.edu.cn/...' （留空则直接刷新现有 curl_input.txt）"></textarea>
    <div class="flow">
      ${btn('submitCurl','保存并验证 cURL','','primary')}
      ${btn('reloadCurlFile','仅重载 curl_input.txt','','tone0')}
    </div>
  </div>`)
}

function openCloudScanModal() {
  show('云端抓取教务信息',`<div class="stack">
    <small>使用当前认证状态直连 jwxk.jnu.edu.cn 实时拉取课程与余量，自动更新本地目录（不触发任何选课/退课接口）。</small>
    <div class="flow">
      ${btn('scanNormal','抓常规全部批次（方案内/推荐/通选）','','primary')}
      ${btn('syncSelected','同步官方已选课表','','tone0')}
    </div>
    <hr>
    <label>按关键字云端搜全校课 (QXKC，如 体育 / Python / 艺术)</label>
    <div class="row">
      <input id="scanKeyword" class="grow" placeholder="输入关键字，如：体育">
      ${btn('scanKeyword','云端搜课并合并','','tone2')}
    </div>
  </div>`)
}

function showDiagnosticsModal() {
  if(!diag?.checks?.length) return notify('尚未执行网络全面自检')
  show(`网络全面自检 (${diag.checked_at}) · ${diag.all_ok?'全部通过 ✓':'存在提醒项'}`,
    `<div class="stack">${diagList(diag)}
      <div class="flow">
        ${!auth.connected?btn('launchCdp','一键唤起调试浏览器','','primary'):''}
        ${btn('refreshCdp','重抓 Token','','tone0')}
        ${btn('runDiag','重新自检','','tone2')}
      </div></div>`,true)
}

async function runDiagnostics(openModal=true) {
  notify('正在执行 6 项网络与教务接口全面自检...')
  const res=await postApi('diagnostics',{})
  diag={...res,open:false}
  if(res.auth) auth=res.auth
  await sync()
  render()
  if(openModal) showDiagnosticsModal()
  else notify(res.all_ok?'网络全面自检 6/6 全部绿灯通过！':'自检完成，请点击查看明细')
}

function detail(c) {
  const star=(k,name)=>btn('star',(s.stars.includes(k)?'★ ':'☆ ')+name,k,'tone1')
  const isBanned=blocked(c,s.banned)
  const group=plan().groups.find(g=>g.some(id=>by[id]?.key===c.key))
  const inGroup=group?.includes(c.id),isP1=group?.[0]===c.id,isFixed=s.fixed.includes(c.id)
  show(e(c.name),`<div class="stack details courseDetails">
    <div class="detailIdentity"><span class="stamp tone${c.tone}">${icon('book-open')}</span><div class="grow"><strong>${e(c.teacher)}</strong><small>${e(c.key)} · ${e(c.id)}</small></div>${inGroup?chip('P'+(group.indexOf(c.id)+1)):isFixed?chip('官方已选',2):''}</div>
    <div class="flow">${chip(c.credits+' 学分',1)}${c.nature?chip(e(c.nature),2):''}${chip(e(c.type),3)}</div>
    <dl class="courseFacts"><div><dt>${icon('calendar-days')}上课</dt><dd>${e(c.time_place)}</dd></div>
      <div><dt>${icon('clipboard-list')}考试</dt><dd>${e(c.examText||'未提供')}</dd></div>
      <div><dt>${icon('users')}余量</dt><dd>${Math.max(0,(+c.capacity||0)-(+c.selected||0))} / ${e(c.capacity||'未知')}</dd></div>
      <div><dt>${icon('layers')}批次</dt><dd>${e(c.batch_name||c.batch_code||'未提供')}</dd></div></dl>
    ${c.can_select==='0'?chip('目录标记不可选，请核对资格',4):''}
    ${c.has_test?chip('含绑定实验班，选课前请核实实验班号',1):''}
    <div class="flow">${star(c.key,'课程')}${star(c.teacher,'教师')}${btn('ban',isBanned?'取消屏蔽':'屏蔽教师',c.id,'tone4')}</div>
    <textarea maxlength="500" data-note="${c.id}" placeholder="本地备注">${e(s.notes[c.id])}</textarea>
    ${!isFixed?`<label class="detailDestination"><span>${group?'课程分组':'添加到'}</span>${select(group?'start:'+c.key:'addTo',timingOptions,group?(plan().later.includes(c.key)?'later':'priority'):ui.addTo)}</label>`:''}
    <div class="detailActions">${!isP1&&!isFixed?btn('first',icon('plus')+'设为首选',c.id,'primary'):''}${!inGroup&&!isFixed?btn('backup',icon('list-plus')+'加入备选',c.id,'tone0'):''}
      ${group?btn('removeCourse',icon('trash-2')+'移出本地方案',c.id,'dangerAction'):''}</div>
    <div class="flow detailSecondary">${btn('radar',icon('radar')+(s.radar.includes(c.id)?'移出雷达':'加入雷达'),c.id,'tiny tone2')}
      ${btn('mark',isFixed?'取消本地已选标记':'标记官方已选',c.id,'tiny tone3')}</div></div>`)
  dialog.dataset.course=c.id
}
function review() {
  const warnings=issues(list())
  show('冲突与备选链',`<div class="stack">${warnings.length?warnings.map(x=>chip(e(x),4)).join(''):chip('首选无冲突 · 学分合规')}
    ${plan().groups.flatMap(g=>g.slice(1).map((id,i)=>{
      const c=by[id], reasons=issues([...list().filter(x=>x.key!==c.key),c])
      return btn('preview',`P${i+2} · ${e(c.name)} ${e(c.teacher)} · ${e(reasons.join(' / ')||'兼容')}`,id,reasons.length?'bad':'tone0')
    })).join('')}</div>`)
}
function preview(courses,action) {
  show('课表预览',`<div class="preview">${timetable(courses)}</div><div class="flow">${action}${issues(courses).map(x=>chip(e(x),4)).join('')}</div>`,true)
}
function choose(c,backup) {
  if(fixed().some(x=>x.key===c.key))return notify('该课程已有官方已选标记')
  const groups=plan().groups, g=groups.find(g=>by[g[0]]?.key===c.key)
  if(!g&&backup)return notify('请先为同一门课设置首选')
  if(!g){
    groups.push([c.id])
    if(ui.addTo==='later')plan().later.push(c.key)
  }
  else if(backup) {
    if(g.includes(c.id)||g.length>=3)return notify('已在队列中或备选已满')
    g.push(c.id)
    ui.expanded.add(c.key)
  } else {
    if(g[0]===c.id) {
      // 再次点击已是 P1 的课程时直接移出（若还有备选则 P2 自动顺延为 P1）
      g.shift()
      if(!g.length) groups.splice(groups.indexOf(g),1)
    } else {
      if(!g.includes(c.id)&&g.length===3)return notify('请先移除一项备选')
      g.splice(0,g.length,c.id,...g.filter(id=>id!==c.id))
    }
  }
  if(ui.grouped)ui.bundleToggle.set(c.key,true)
  ui.cell=''
  dialog.close()
  commit(true)
}
function editPlans() {
  show('管理课表方案',`<div class="stack"><input id="planName" maxlength="28" value="${e(plan().name)}">
    <div class="flow">${btn('rename','重命名','','tone0')}${btn('copy','复制','','tone2')}${btn('new','新建空白','','primary')}${btn('delete','删除方案','','tone4')}</div></div>`)
}
function editPeriods(values) {
  show('节次时间 · 北京时间',`<div class="stack"><div class="bell scroll">${values.map((v,i)=>{
    const [a,b]=v.split('-')
    return `<label>第 ${i+1} 节<div class="grow"></div><input type="time" value="${a}"> 至 <input type="time" value="${b}"></label>`
  }).join('')}</div><div class="flow">${btn('defaults','恢复预设','','tone1')}${btn('savePeriods','应用到课表与日历','','primary')}</div></div>`,true)
}
function openSmart() {
  if(!options)options={required:primary().map(c=>c.key),weights:[90,65,80,50,75],backups:true,locks:0,...s.preferences}
  show('✦ 智能排课引擎',smart(context(),options),true)
  compute()
}
function compute() {
  const scoped=all.filter(c=>!batch()?.code||c.batch_code===batch().code)
  solutions=solve(scoped,{...options,fixed:fixed(),stars:s.stars,banned:s.banned})
  $('#results').innerHTML=results(solutions)
  icons()
}
function rememberPreferences() {
  const {required,...prefs}=options
  s.preferences=prefs
  save()
}
function history(text) {
  s.history.unshift({time:new Date().toLocaleString('zh-CN'),text})
  s.history.splice(100)
}
function enableSound() {
  if(!window.AudioContext)return
  audio??=new AudioContext()
  audio.resume()
}
function alertSeat(c,left) {
  const text=`${c.name} · ${c.teacher} 余量 ${left}`
  notify('🎯 '+text)
  if(s.notify && window.Notification?.permission==='granted')new Notification('暨大捡漏雷达 · 发现余量！',{body:text})
  if(s.sound && audio) {
    const osc=audio.createOscillator(),gain=audio.createGain()
    osc.frequency.value=880
    gain.gain.setValueAtTime(.14,audio.currentTime)
    gain.gain.exponentialRampToValueAtTime(.001,audio.currentTime+.28)
    osc.connect(gain).connect(audio.destination)
    osc.start()
    osc.stop(audio.currentTime+.3)
  }
}

async function refresh(auto=false) {
  const latest=await api('catalog'),previous=by
  data=latest
  watch.updated=latest.updated
  indexCourses()
  const batchCorrected=syncValidBatch()
  for(const id of s.radar) {
    const c=by[id], prev=previous?.[id]
    if(!c||!prev) continue
    const old=(+prev.capacity||0)-(+prev.selected||0),left=(+c.capacity||0)-(+c.selected||0)
    if(left!==old) {
      history(`${c.name} · ${c.teacher} 余量 ${old} → ${left}`)
      if(left>0&&old<=0)alertSeat(c,left)
      save()
    }
  }
  if(batchCorrected) save()
  const missing=findMissingIds()
  if(!auto||page===2)render()
  if(!auto && missing.length) showMissingModal(missing)
  else if(!auto) notify('本地目录已刷新')
}

async function probeRadarOnce(auto=false) {
  if(!s.radar.length) {
    if(!auto) notify('请先添加要蹲守的课程')
    return
  }
  if(!auto && s.sound) enableSound()
  if(auth.connected) {
    const res=await postApi('cloud/capacities',{class_ids:s.radar})
    if(res.auth_expired) {
      auth.connected=false
      render()
      notify(res.error||'云端余量探测发现登录态已失效，请重新认证')
      if(!res.ok) return
    }
    if(res.ok && res.live) {
      watch.updated=res.checked_at
      let changed=false
      const triggered=[]
      for(const [cid,cap] of Object.entries(res.capacities||{})) {
        const c=by[cid]
        if(!c)continue
        const oldLeft=Math.max(0,(+c.capacity||0)-(+c.selected||0))
        c.selected=cap.selected
        c.capacity=cap.capacity
        c.is_full=cap.is_full
        if(data.courses[cid]) Object.assign(data.courses[cid],cap)
        const newLeft=Math.max(0,cap.capacity-cap.selected)
        if(newLeft!==oldLeft) {
          changed=true
          history(`[云端] ${c.name} · ${c.teacher} 余量 ${oldLeft} → ${newLeft}`)
          if(newLeft>0 && oldLeft<=0) {
            alertSeat(c,newLeft)
            const hasSameFixed=s.fixed.some(fid=>by[fid]?.key===c.key)
            // 仅在巡航中(auto && watch.on)且勾选 autoSnatch 时自动秒抢；手动点「立即探测」不无确认提交
            if(auto && watch.on && s.autoSnatch && !hasSameFixed && online()) {
              triggered.push(cid)
            }
          }
        }
      }
      if(triggered.length) {
        for(const cid of triggered) {
          if(!autoSnatchQueue.includes(cid)) autoSnatchQueue.push(cid)
        }
        if(!run.active && autoSnatchQueue.length) {
          const firstCid=autoSnatchQueue.shift()
          const c=by[firstCid]
          if(c) {
            changed=true
            history(`[自动秒抢] 触发实操提交：${c.name} · ${c.teacher}${autoSnatchQueue.length?`（队列待提交 +${autoSnatchQueue.length}）`:''}`)
            executeLive({mode:'liveSingle',groups:[[firstCid]],leakMode:true,stayOnPage:true})
          }
        }
      }
      if(changed) save()
      if(page===2) render()
      if(!auto) notify(`云端探测完成 (${Object.keys(res.capacities||{}).length}/${s.radar.length} 班)`)
      return
    }
  }
  await refresh(auto)
}

async function poll() {
  if(!watch.on)return
  watch.count++
  try{await probeRadarOnce(true)}catch(error){notify(error.message)}
  if(watch.on)watch.timer=setTimeout(poll,Math.max(2000,s.interval*1000+Math.random()*3000-1500))
}

function importFile(kind) {
  const input=$('#import')
  input.value=''
  input.onchange=async()=>{
    try {
      const file=input.files[0]
      if(!file)return
      if(file.size>1024*1024)throw Error('文件过大')
      const obj=JSON.parse(await file.text())
      if(kind==='importPlan') {
        validate(obj)
        s.active=s.plans.push({name:obj.name.slice(0,28),groups:obj.groups,later:obj.later||[]})-1
        for(const id of obj.groups.flat())if([1,2,3].includes(+obj.wishes?.[id]))s.wishes[id]=+obj.wishes[id]
      } else {
        const extra={...s.extra}
        if(!obj.courses||!Object.keys(obj.courses).length)throw Error('缺少课程数据')
        for(const c of Object.values(obj.courses)) {
          if(!/^\d+$/.test(c.class_id)||typeof c.course_name!=='string'||typeof c.teacher!=='string'||
            typeof c.time_place!=='string'||!Number.isFinite(+c.credit)||!Number.isFinite(+c.capacity)||!Number.isFinite(+c.selected))throw Error('课程字段不完整')
          prepare(c)
          if(!data.courses[c.class_id])extra[c.class_id]=c
        }
        if(JSON.stringify(extra).length>300000)throw Error('合并目录过大')
        s.extra=extra
        indexCourses()
      }
      commit(true)
      notify('导入成功')
    } catch(error){notify('导入失败 · '+error.message)}
  }
  input.click()
}
function updateLibraryOnly() {
  const lib=library(context())
  $('#library').innerHTML=lib.rows
  $('#library').scrollTop=0
  $('#count').textContent=`(${lib.courseCount} 门 · ${lib.count} 班)`
  icons()
  applyPreview(null)
}
document.addEventListener('click',async ev=>{
  const button=ev.target.closest('[data-act]')
  if(!button)return
  const {act,id}=button.dataset, c=by[id],p=plan()
  const go=n=>{const changed=n!==page;dialog.close();page=n;render(changed)}
  document.querySelectorAll('details[open]').forEach(x=>x.open=false)
  try {
    switch(act){
      case 'nav':return go(+id)
      case 'close':return dialog.close()
      case 'command':return go(1)
      case 'connection':await fetchAuthStatus(true);return openConnectionModal()
      case 'launchCdp':{
        const pref=batch()?.name||'专业课选课轮次'
        const res=await postApi('auth/launch-browser',{cdp_port:+(s.cdpPort||9222),preferred_batch:pref})
        auth=res.auth||auth
        dialog.close()
        render()
        notify(res.message)
        return
      }
      case 'assistLogin':{
        const pref=batch()?.name||'专业课选课轮次'
        const res=await postApi('auth/assist-login',{cdp_port:+(s.cdpPort||9222),preferred_batch:pref})
        if(res.auth) auth=res.auth
        dialog.close()
        render()
        notify(res.message||'已开启极速接力监听')
        return
      }
      case 'saveLoginCredentials':{
        const username=$('#loginUsername')?.value.trim()||''
        const password=$('#loginPassword')?.value||''
        loginCredential=await postApi('auth/credentials',{username,password})
        render()
        return notify('账号密码已保存到 Windows 凭据管理器')
      }
      case 'clearLoginCredentials':{
        loginCredential=await postApi('auth/credentials/delete',{})
        s.useSavedLoginCredentials=false
        commit()
        return notify('已删除保存的账号密码，并关闭自动填充')
      }
      case 'remoteAdd':{
        remoteConfig.servers.push({id:crypto.randomUUID(),name:'新服务器',host:'',user:'codex',port:22,auth_type:'key',key_path:'',enabled:true})
        return render()
      }
      case 'remoteRemove':{
        remoteConfig.servers.splice(+id,1)
        return render()
      }
      case 'remoteSave':{
        remoteConfig.servers=remoteConfig.servers.map((_,i)=>remoteNodeFromForm(i))
        await saveRemoteSecrets()
        remoteConfig=await api('remote',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(remoteConfig)})
        render()
        return notify('多服务器设置已保存')
      }
      case 'remoteTest':{
        remoteConfig.servers[+id]=remoteNodeFromForm(+id)
        try {
          await saveRemoteSecrets()
          const result=await postApi('remote/test',{server:remoteConfig.servers[+id]})
          return notify(result.ok?'SSH 连接成功':`SSH 测试失败：${result.detail||result.error||'未知错误'}`)
        } catch(error) {return notify(`SSH 测试失败：${error.message}`)}
      }
      case 'bringFront':{
        const res=await postApi('auth/bring-front',{cdp_port:+(s.cdpPort||9222)})
        dialog.close()
        return notify(res.ok?'已将调试浏览器置顶到最前面':'未找到正在运行的调试浏览器窗口')
      }
      case 'closeBrowser':{
        const res=await postApi('auth/close-browser',{cdp_port:+(s.cdpPort||9222)})
        if(res.auth) auth=res.auth
        dialog.close()
        render()
        return notify(res.ok?'已优雅关闭调试浏览器（会话仍持续后台保活）':'未找到运行中的调试浏览器')
      }
      case 'refreshCdp':dialog.close();return await refreshAuth('cdp',false)
      case 'reloadCdp':dialog.close();return await refreshAuth('cdp',true)
      case 'openCurl':return openCurlModal()
      case 'submitCurl':case 'reloadCurlFile':{
        const txt=act==='submitCurl'?($('#curlInput')?.value||''):''
        const st=await postApi('auth/import-curl',{curl_text:txt})
        auth=st
        dialog.close()
        render()
        const ok=st.import_ok!==false && st.connected
        return notify(ok?`cURL 认证成功：${st.student_name} (${st.student_code})`:'cURL 验证失败：'+(st.error||'格式或登录态无效'))
      }
      case 'openCloudScan':return openCloudScanModal()
      case 'scanNormal':case 'scanKeyword':{
        const kw=act==='scanKeyword'?($('#scanKeyword')?.value||'').trim():''
        if(act==='scanKeyword'&&!kw) return notify('请先输入搜索关键字')
        dialog.close()
        notify(kw?`正在云端搜索「${kw}」并合并目录...`:'正在云端抓取全部可选批次课程...')
        const res=await postApi('cloud/scan',{keyword:kw,include_qxkc:false})
        await refresh(true)
        render()
        const missing=findMissingIds()
        if(missing.length) showMissingModal(missing)
        return notify(`云端抓课完成：本次获取 ${res.scanned_count} 班，目录共 ${res.total_catalog} 班`)
      }
      case 'syncSelected':{
        dialog.close()
        notify('正在从教务系统拉取官方已选课表...')
        const res=await postApi('cloud/selected',{})
        const validIds=(res.class_ids||[]).filter(cid=>by[cid])
        const missingCount=(res.missing_items||[]).length
        s.fixed=unique(validIds)
        save()
        render()
        if(missingCount>0) {
          return notify(`官方已选 ${res.items.length} 门（已匹配 ${validIds.length} 门，另有 ${missingCount} 门本地目录未收录，请先点击「云端抓课」）`)
        }
        return notify(`官方课表同步完成：当前已选 ${res.items.length} 门`)
      }
      case 'runDiag':dialog.close();return await runDiagnostics(true)
      case 'showDiag':return showDiagnosticsModal()
      case 'copyLog':{
        if(!run.log.length) return notify('日志为空')
        await navigator.clipboard?.writeText(run.log.join('\n'))
        return notify('已复制实时日志到剪贴板')
      }
      case 'clearLog':run.log=[];return render()
      case 'copyHistory':{
        if(!s.history.length) return notify('暂无记录')
        await navigator.clipboard?.writeText(s.history.map(x=>`${x.time}  ${x.text}`).join('\n'))
        return notify('已复制雷达记录到剪贴板')
      }
      case 'clearHistory':s.history=[];break
      case 'moveUp':case 'moveDown':{
        const [idx,target]=id.split(':').map(Number)
        ;[p.groups[idx],p.groups[target]]=[p.groups[target],p.groups[idx]]
        commit(true)
        return
      }
      case 'syncTime':case 'sync':dialog.close();return await syncServerClock()
      case 'cleanMissing':return cleanMissingIds()
      case 'reload':dialog.close();return await refresh()
      case 'tab':ui.tab=+id;ui.cell='';ui.bundleToggle.clear();ui.expandAll=null;render();$('#library').scrollTop=0;return
      case 'starOnly':ui.star=!ui.star;return render()
      case 'toggleGroup':ui.grouped=!ui.grouped;ui.bundleToggle.clear();ui.expandAll=null;return render()
      case 'toggleExpandAll':{
        const bundles=[...document.querySelectorAll('#library .bundle')]
        const anyClosed=bundles.some(el=>!el.classList.contains('open'))
        ui.expandAll=anyClosed
        ui.bundleToggle.clear()
        for(const el of bundles) {
          el.classList.toggle('open',anyClosed)
          el.querySelector('.bundleHead')?.setAttribute('aria-expanded',String(anyClosed))
        }
        return
      }
      case 'toggleBundle':{
        const sec=button.closest('.bundle')
        if(!sec)return
        const nowOpen=!sec.classList.contains('open')
        sec.classList.toggle('open',nowOpen)
        button.setAttribute('aria-expanded',String(nowOpen))
        ui.bundleToggle.set(id,nowOpen)
        return
      }
      case 'clearCell':ui.cell='';return render()
      case 'natureFilter':ui.nature=id;return render()
      case 'cell':
        if(dialog.open)return
        ui.cell=ui.cell===id?'':id
        if(ui.cell){ui.tab=3;ui.q='';ui.open=ui.star=false;ui.bundleToggle.clear();ui.expandAll=null}
        render();$('#library').scrollTop=0;return
      case 'detail':return detail(c)
      case 'star':s.stars=toggle(s.stars,id);commit();return detail(by[dialog.dataset.course])
      case 'ban':{
        const names=unique(c.teacher.split(/[,，、/]/).map(t=>t.trim()).filter(Boolean))
        if(blocked(c,s.banned)) {
          s.banned=s.banned.filter(t=>t!==c.teacher && !names.includes(t))
        } else {
          s.banned=unique([...s.banned,...(names.length?names:[c.teacher])])
        }
        break
      }
      case 'unban':s.banned=toggle(s.banned,id);break
      case 'mark':
        if(!s.fixed.includes(id)&&fixed().some(x=>x.key===c.key))return notify('请先核对同课程已选标记')
        s.fixed=toggle(s.fixed,id)
        break
      case 'first':case 'backup':return choose(c,act==='backup')
      case 'expand':{
        const open=!ui.expanded.has(id)
        open?ui.expanded.add(id):ui.expanded.delete(id)
        const sec=button.closest('.group')
        if(sec){sec.classList.toggle('open',open);return}
        return render()
      }
      case 'remove':p.groups=p.groups.map(g=>g.filter(x=>x!==id)).filter(g=>g.length);break
      case 'removeCourse':p.groups=p.groups.filter(g=>!g.some(cid=>by[cid]?.key===c.key));break
      case 'preview':return preview([...list().filter(x=>x.key!==c.key),c],btn('first','设为首选',id,'primary'))
      case 'review':return review()
      case 'plans':return editPlans()
      case 'rename':case 'new':case 'copy':{
        const name=$('#planName').value.trim()
        if(!name)return notify('请输入方案名称')
        if(act==='rename')p.name=name
        else s.active=s.plans.push({name:name===p.name?(act==='copy'?name+' 副本':'方案 '+(s.plans.length+1)):name,
          groups:act==='copy'?structuredClone(p.groups):[],later:act==='copy'?[...p.later]:[]})-1
        break
      }
      case 'delete':
        if(s.plans.length===1)return notify('至少保留一套方案')
        if(!confirm('删除当前方案？'))return
        s.plans.splice(s.active,1);s.active=0;break
      case 'smart':options=null;return openSmart()
      case 'lock':options.locks^=1<<+id;rememberPreferences();return openSmart()
      case 'unrequire':options.required=options.required.filter(x=>x!==id);return openSmart()
      case 'previewSmart':return preview(solutions.top[id].list,btn('returnSmart','返回比较','','tone2')+btn('applySmart','套用方案',id,'primary'))
      case 'returnSmart':return openSmart()
      case 'applySmart':
        s.active=s.plans.push({name:'智能方案 '+(s.plans.length+1),groups:solutions.top[id].groups,later:[]})-1
        break
      case 'liveArm':case 'liveNow':case 'liveGeneral':return askConfirmLive(act)
      case 'snatchOne':return askConfirmLive('liveSingle',id)
      case 'confirmLive':
        dialog.close()
        if(window.__pendingLive){const pending=window.__pendingLive;window.__pendingLive=null;executeLive(pending)}
        return
      case 'retryStop':if(online())ws.send(JSON.stringify({type:'retry_stop',node_id:id}));return
      case 'stop':
        autoSnatchQueue=[]
        stopPending=true
        syncRunActive()
        if(online())ws.send(JSON.stringify({type:'stop'}))
        render()
        return
      case 'miss':{
        const missed=Object.values(run.steps)
          .filter(m=>m?.cid && by[m.cid] && m.phase && !m.phase.includes('成功') && m.phase!=='模拟确认' && m.phase!=='已选跳过')
          .map(m=>m.cid)
        if(!missed.length)return notify('暂无未中课程')
        s.radar=unique([...s.radar,...missed]);page=2;break
      }
      case 'radar':
        s.radar=toggle(s.radar,id)
        history(`${s.radar.includes(id)?'加入':'移除'} · ${c.name} ${c.teacher}`)
        break
      case 'probeRadar':return await probeRadarOnce(false)
      case 'watch':
        watch.on=!watch.on
        clearTimeout(watch.timer)
        if(watch.on){enableSound();poll()}
        history(watch.on?(auth.connected?'开始云端余量雷达巡航 (capacity.do)':'开始本地目录雷达巡航'):'暂停雷达巡航')
        break
      case 'addWatch':return show('添加蹲守课',`<div class="stack">
        <div class="row"><input type="search" id="watchSearch" class="grow" placeholder="搜索课程 / 教师 / 班号 (不区分大小写)">${btn('addPlanFull','一键加入本方案已满课','','tiny tone1')}</div>
        <div id="watchList" class="stack scroll">${watchList('')}</div></div>`)
      case 'addPlanFull':{
        const fullIds=unique(plan().groups.flat().filter(cid=>{
          const item=by[cid]
          return item && (item.is_full || (+item.capacity>0 && +item.selected>=+item.capacity)) && !s.radar.includes(cid)
        }))
        if(!fullIds.length) return notify('当前方案中没有未加入雷达的已满课程')
        s.radar=unique([...s.radar,...fullIds])
        history(`一键加入本方案已满课程 ${fullIds.length} 门`)
        break
      }
      case 'periods':return editPeriods(periods)
      case 'defaults':return editPeriods(defaults)
      case 'savePeriods':{
        const values=[...dialog.querySelectorAll('label')].map(l=>[...l.querySelectorAll('input')].map(x=>x.value).join('-'))
        setPeriods(values)
        s.periods=values
        break
      }
      case 'set':{const [key,v]=id.split(':');s[key]=+v;break}
      case 'json':{
        const wishes=Object.fromEntries(p.groups.flat().filter(id=>s.wishes[id]).map(id=>[id,s.wishes[id]]))
        return download(p.name+'.json',new Blob([JSON.stringify({...p,wishes},null,2)],{type:'application/json'}))
      }
      case 'importPlan':case 'importCatalog':return importFile(act)
      case 'png':return png(list(),p.name)
      case 'ics':return download(p.name+'.ics',new Blob([calendar(list(),s.monday)],{type:'text/calendar;charset=utf-8'}))
    }
    dialog.close()
    commit(['new','copy','delete','mark','remove','removeCourse','applySmart'].includes(act))
  }catch(error){notify(error.message)}
})
function watchList(q) {
  const ql=(q||'').trim().toLowerCase()
  return all.filter(c=>!s.radar.includes(c.id)&&[c.name,c.teacher,c.time_place,c.id,c.key].join(' ').toLowerCase().includes(ql))
    .map(c=>{
      const left=Math.max(0,(+c.capacity||0)-(+c.selected||0))
      const badge=left===0?'[已满]':`[余 ${left}]`
      return btn('radar',`${e(c.name)} · ${e(c.teacher)} ${e(c.short)} ${badge}`,c.id,left===0?'tone4':'tone0')
    }).join('')||'无匹配课程'
}
document.addEventListener('input',({target:t})=>{
  if(t.id==='query') {
    ui.q=t.value
    updateLibraryOnly()
  } else if(t.id==='watchSearch')$('#watchList').innerHTML=watchList(t.value)
  else if(t.dataset.note){s.notes[t.dataset.note]=t.value;save()}
  else if(t.dataset.weight!=null)t.nextElementSibling.textContent=t.value+'%'
})
document.addEventListener('change',async({target:t})=>{
  const {bind:k,weight}=t.dataset,v=t.type==='checkbox'?t.checked:t.value
  if(t.dataset.remoteField) {
    const node=remoteConfig.servers[+t.dataset.remoteIndex]
    node[t.dataset.remoteField]=t.type==='checkbox'?t.checked:(t.dataset.remoteField==='port'?+v:v)
    if(t.dataset.remoteField==='auth_type')render()
    return
  }
  if(k==='remoteEnabled') {
    remoteConfig.enabled=v
    try {remoteConfig=await api('remote',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(remoteConfig)});render()}
    catch(error){t.checked=!v;notify(`设置保存失败：${error.message}`)}
    return
  }
  if(weight!=null){options.weights[weight]=+v;rememberPreferences();return compute()}
  if(!k)return
  if(k==='sort'){ui.sort=v;return updateLibraryOnly()}
  if(k.startsWith('start:')) {
    const key=k.slice(6)
    plan().later=plan().later.filter(x=>x!==key)
    if(v==='later')plan().later.push(key)
    return commit()
  }
  if(k in ui){ui[k]=v;return render()}
  if(k==='require'){if(v)options.required.push(v);return openSmart()}
  if(['sport','general','backups','onlyOpen'].includes(k)){options[k]=v;rememberPreferences();return compute()}
  if(k==='autoSnatch'&&v&&!confirm('开启「发现余量自动实操秒抢」后，巡航期间一旦探测到空位会跳过二次确认直接向 volunteer.do 提交选课。确认开启？')){
    t.checked=false;return
  }
  if(k==='monday'&&new Date(v+'T00:00:00Z').getUTCDay()!==1){render();return notify('请选择星期一')}
  if(k==='notify'&&v&&(!window.Notification||await Notification.requestPermission()!=='granted')){
    render();return notify('未获得桌面通知权限')
  }
  if(k==='sound'&&v)enableSound()
  if(k.startsWith('wish:'))s.wishes[k.slice(5)]=+v
  else if(['active','interval','cdpPort'].includes(k)) s[k]=Math.max(0,parseInt(v,10)||0)
  else if(['requestIntervalMs','timeoutSec','laterDelaySec'].includes(k)) {
    if(!t.validity.valid){render();return notify('请输入有效的提交参数')}
    s[k]=Number(v)
  }
  else s[k]=v
  if(k==='batch')ui.tab=3
  commit(k==='active')
})
function remoteNodeFromForm(index) {
  const node={...remoteConfig.servers[index]}
  document.querySelectorAll(`[data-remote-index="${index}"][data-remote-field]`).forEach(el=>{
    const key=el.dataset.remoteField
    node[key]=el.type==='checkbox'?el.checked:(key==='port'?+el.value:el.value.trim())
  })
  return node
}
async function saveRemoteSecrets() {
  for(const input of document.querySelectorAll('[data-remote-secret]')) {
    if(input.value) {
      const node=remoteConfig.servers[+input.dataset.remoteSecret]
      await postApi('remote/secret',{id:node.id,secret:input.value})
      input.value=''
    }
  }
}
for(const event of ['mouseover','mouseout'])document.addEventListener(event,ev=>{
  const row=ev.target.closest('[data-hover]')
  if(row&&!row.contains(ev.relatedTarget))schedulePreview(event==='mouseover'?by[row.dataset.hover]:null)
})
document.addEventListener('dragstart',ev=>{
  const g=ev.target.closest('[data-group]')
  if(!g)return
  drag={group:+g.dataset.group,rank:ev.target.closest('[data-rank]')?.dataset.rank}
  g.classList.add('dragging')
  ev.dataTransfer.effectAllowed='move'
  ev.dataTransfer.setData('text/plain',g.dataset.group)
})
function clearQueueDrag() {
  drag=null
  document.querySelectorAll('.dragging,.dropTarget').forEach(el=>el.classList.remove('dragging','dropTarget'))
}
document.addEventListener('dragover',ev=>{
  const section=ev.target.closest('[data-queue-section]')
  if(!drag||!section)return
  ev.preventDefault()
  ev.dataTransfer.dropEffect='move'
  document.querySelectorAll('.dropTarget').forEach(el=>el.classList.remove('dropTarget'))
  if(drag.rank==null)section.classList.add('dropTarget')
})
document.addEventListener('dragleave',ev=>{
  const section=ev.target.closest('[data-queue-section]')
  if(section&&!section.contains(ev.relatedTarget))section.classList.remove('dropTarget')
})
document.addEventListener('dragend',clearQueueDrag)
document.addEventListener('drop',ev=>{
  const section=ev.target.closest('[data-queue-section]')
  const g=ev.target.closest('[data-group]')
  if(!drag||!section)return
  ev.preventDefault()
  const i=g?+g.dataset.group:null,j=ev.target.closest('[data-rank]')?.dataset.rank
  const arr=plan().groups
  if(drag.rank==null) {
    const source=arr[drag.group],key=source.map(id=>by[id]).find(Boolean).key
    if(i===null)arr.push(...arr.splice(drag.group,1))
    else arr.splice(i,0,...arr.splice(drag.group,1))
    plan().later=plan().later.filter(x=>x!==key)
    if(section.dataset.queueSection==='later')plan().later.push(key)
  } else if(i===drag.group&&j!=null)arr[i].splice(+j,0,...arr[i].splice(+drag.rank,1))
  clearQueueDrag()
  commit(true)
})
dialog.addEventListener('close',()=>{document.body.append($('#toast'));if(!page)render()})
const dark=matchMedia('(prefers-color-scheme: dark)')
dark.onchange=()=>render()
async function init() {
  const [catalog,stored,_clock,savedLogin,savedRemote]=await Promise.all([
    api('catalog'),api('state'),sync(),
    api('auth/credentials').catch(()=>({configured:false,username:''})),
    api('remote').catch(()=>({enabled:false,servers:[]}))
  ])
  loginCredential=savedLogin
  remoteConfig=savedRemote
  data=catalog
  watch.updated=data.updated
  s={...initial(),...stored,version:stored?(stored.version||1):2}
  if(!Array.isArray(s.plans)||!s.plans.length) s.plans=initial().plans
  if(typeof s.active!=='number'||s.active<0||s.active>=s.plans.length) s.active=0
  if(s.periods)setPeriods(s.periods)
  indexCourses()
  const migrating=s.version<2
  migrateSnatchSettings(s,by)
  const batchFixed=syncValidBatch()
  if(batchFixed||migrating) save()
  render(true)
  const missing=findMissingIds()
  if(missing.length) showMissingModal(missing)
  connect()
  // 启动后后台静默尝试一次自动认证检查（优先 CDP -> curl_input.txt）
  postApi('auth/refresh',{source:'auto',cdp_port:+(s.cdpPort||9222)}).then(st=>{
    auth=st
    if(st.connected) sync().finally(()=>render())
    else render()
  }).catch(()=>{})
  setInterval(tick,80)
}
init().catch(error=>{$('main').textContent='无法打开工作台 · '+error.message})
