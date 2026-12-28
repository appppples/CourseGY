import {escape as e,seq,days,stats,sum,conflict,issues,starred,blocked} from './scheduler.js'
import {miniature} from './timetable.js'
import {laterStartOptions} from './snatch.js'

export const icon=name=>`<i data-lucide="${name}"></i>`
export const btn=(act,text,id='',cls='',title='')=>`<button class="${cls}" data-act="${act}" data-id="${e(id)}" ${title?`title="${e(title)}" aria-label="${e(title)}"`:''}>${text}</button>`
export const tool=(act,name,title,id='')=>btn(act,icon(name),id,'tool',title)
export const chip=(text,tone=0)=>`<span class="chip tone${tone}">${text}</span>`
export const check=(key,text,on,disabled=false)=>`<label><input type="checkbox" data-bind="${key}" ${on?'checked':''} ${disabled?'disabled':''}>${text}</label>`
export const select=(key,opts,val)=>`<select class="expressiveSelect" aria-label="${e(key)}" data-bind="${e(key)}"><button type="button"><selectedcontent></selectedcontent></button>${opts.map(([v,t])=>`<option value="${e(v)}" ${String(v)===String(val)?'selected':''}>${e(t)}</option>`).join('')}</select>`
export const timingOptions=[['priority','优先抢'],['later','随后选']]
export const split=(act,label,items)=>`<div class="split">${btn(act,label,'','primary')}<details><summary title="更多操作">${icon('chevron-down')}</summary><section>${items}</section></details></div>`
const remoteStatusText={
  syncing:'同步凭证中',starting:'启动中',running:'运行中',stopping:'停止中',
  stopped:'已停止',done:'已结束',error:'失败',offline:'离线',timeout:'超时',unknown:'未知',
}
const remoteStatusTone=status=>status==='running'?0:['stopped','error','offline','timeout'].includes(status)?4:status==='done'?0:['stopping','syncing','starting'].includes(status)?1:2

const modes=['排课','指挥室','捡漏','设置']
const symbols=['calendar-check','radio','radar','settings']

export function shell({s,data,batches:liveBatches,page,list,online,auth}) {
  const total=sum(list)
  const a=auth||{}
  let authLabel='未认证 · 点击登录', authCls='bad', dotCls=''
  if(!online) { authLabel='本地服务重连中'; authCls='bad' }
  else if(a.connected) {
    authLabel=`${a.source==='cdp'?'CDP':'cURL'} 已认证 · ${a.student_name||a.student_code}`
    authCls='tone0'
  } else if(a.cdp_open) {
    authLabel='调试浏览器待登录'
    authCls='tone1'
    dotCls='warn'
  }
  const batches=liveBatches||data.batches||[]
  const batchOpts=batches.length
    ? batches.map(b=>[b.code,`${b.type_code==='01'?'通选批次':'专业课批次'} · ${b.name||''}`])
    : [['','暂无可选批次']]
  document.querySelector('header').innerHTML=`<h1>${icon('graduation-cap')}暨大选课工作台</h1>
    ${select('batch',batchOpts,s.batch)}
    <div class="grow"></div>
    ${btn('connection',`<i class="status ${dotCls}"></i>${e(authLabel)} ${icon('chevron-down')}`,'',authCls,'点击管理 CDP 自动抓 Token / cURL / 网络自检')}
    ${chip(`学分 ${total}/22`,total>22?4:1)}
    <button class="chip ${a.clock_synced?'tone0':'tone1'}" data-act="syncTime" id="clock" title="点击立即校准教务服务器时间"></button>`
  document.querySelector('nav').innerHTML=modes.map((m,i)=>btn('nav',icon(symbols[i])+m,i,i===page?'active':'')).join('')
}
export const categories=['方案内','通选','体育','全部','官方已选']
export const sortOptions=[
  ['default','默认排序'],
  ['name','按课名 A-Z'],
  ['left','按余量最多'],
  ['credit','按学分最高'],
  ['time','按上课时间'],
  ['hot','按已选热度'],
]

const seatLeft=c=>Math.max(0,(+c.capacity||0)-(+c.selected||0))
const timeScore=c=>c.slots.length?Math.min(...c.slots.map(s=>s.day*100+s.start)):9999
const natureLabel=c=>String(c.nature||'').includes('必修')?'必修':
  /选修|限选|任选/.test(String(c.nature||''))?'选修':'其他'
const batchLabel=c=>c.batch_type==='01'?'通选批次':'专业课批次'

function compareCourses(a,b,sortKey,s) {
  switch(sortKey) {
    case 'name':
      return a.name.localeCompare(b.name,'zh-CN') || a.teacher.localeCompare(b.teacher,'zh-CN')
    case 'left':
      return seatLeft(b)-seatLeft(a) || a.name.localeCompare(b.name,'zh-CN')
    case 'credit':
      return b.credits-a.credits || a.name.localeCompare(b.name,'zh-CN')
    case 'time':
      return timeScore(a)-timeScore(b) || a.name.localeCompare(b.name,'zh-CN')
    case 'hot':
      return (+b.selected||0)-(+a.selected||0) || a.name.localeCompare(b.name,'zh-CN')
    default:
      return Number(starred(b,s.stars))-Number(starred(a,s.stars)) ||
        a.name.localeCompare(b.name,'zh-CN') || timeScore(a)-timeScore(b) ||
        a.teacher.localeCompare(b.teacher,'zh-CN') || a.id.localeCompare(b.id)
  }
}
export function isBundleOpen(key,totalBundles,ui) {
  if(ui.bundleToggle.has(key)) return ui.bundleToggle.get(key)
  if(ui.expandAll!==null) return ui.expandAll
  return Boolean(ui.q.trim() || ui.cell || totalBundles<=12)
}

function renderClassRow(c,{s,list,plan},compact=false) {
  const group=plan.groups.find(g=>g.includes(c.id))
  const hit=list.find(x=>x.key!==c.key && conflict(x,c))
  const isFixed=s.fixed.includes(c.id)
  const label=group?'P'+(1+group.indexOf(c.id)):isFixed?'已选':'+首选'
  const starFlag=starred(c,s.stars)?'★ ':''
  const noteFlag=s.notes[c.id]?' · 备注':''
  const left=seatLeft(c)
  const capCls=left===0?'capFull':'capOk'
  const seatText=left===0?`已满 ${e(c.selected)}/${e(c.capacity)}`:`已选 ${e(c.selected)}/${e(c.capacity)} · 余 ${left}`
  const tags=`<span class="courseTag ${natureLabel(c)==='必修'?'requiredTag':natureLabel(c)==='选修'?'electiveTag':'otherTag'}">${natureLabel(c)}</span>
    <span class="courseTag ${c.batch_type==='01'?'generalBatchTag':'majorBatchTag'}">${batchLabel(c)}</span>`
  const titleHtml=compact
    ? `<strong>${starFlag}${e(c.teacher)}${noteFlag}</strong>
       <small>${e(c.short||'时间待核')} · <span class="${capCls}">${seatText}</span></small><span class="courseTags">${tags}</span>`
    : `<strong>${starFlag}${e(c.name)}${noteFlag}</strong>
       <small>${e(c.teacher)} · ${e(c.short||'时间待核')} · <span class="${capCls}">${seatText}</span></small><span class="courseTags">${tags}</span>`
  const isP1=group?.[0]===c.id
  return `<article class="${compact?'subRow':''} ${isP1||isFixed?'inPlan':''}" data-hover="${c.id}" title="${e(c.time_place+'\n'+(s.notes[c.id]||c.examText))}">
    ${btn('detail',titleHtml,c.id,'course')}
    ${hit?chip(conflict(hit,c),4):''}
    ${btn('first',label,c.id,'tiny '+(isP1||isFixed?'selected':'tone0'),isP1?'再次点击移出首选':isFixed?'已标记为官方已选':'设为首选')}
    ${btn('backup','备',c.id,'tiny tone5','加入备选')}</article>`
}

export function library({s,all,ui,list,plan,batch}) {
  const tokens=ui.q.trim().toLowerCase().replaceAll('星期','周').split(/\s+/).filter(Boolean)
  const result=all.filter(c=>{
    if(batch?.code&&c.batch_code!==batch.code)return false
    if(ui.nature&&ui.nature!=='all'&&natureLabel(c)!==ui.nature)return false
    if(ui.tab===4?!s.fixed.includes(c.id):ui.tab!==3&&c.type!==categories[ui.tab])return false
    if(ui.tab!==4&&blocked(c,s.banned))return false
    if(ui.star&&!starred(c,s.stars))return false
    if(ui.open&&(c.is_full||+c.selected>=+c.capacity))return false
    if((ui.safe||ui.cell)&&(c.unknown||list.some(x=>x.key!==c.key&&conflict(c,x))))return false
    if(ui.cell&&!c.slots.some(t=>seq(t.end-t.start+1).some(i=>`${t.day}-${t.start+i}`===ui.cell)))return false
    const haystack=[c.name,c.teacher,c.id,c.key,c.short,c.time_place,s.notes[c.id]].join(' ').toLowerCase()
    return tokens.every(q=>haystack.includes(q))
  })

  const map=new Map()
  for(const c of result) {
    if(!map.has(c.key)) map.set(c.key,{key:c.key,name:c.name,credits:c.credits,nature:natureLabel(c),batch:batchLabel(c),tone:c.tone,items:[]})
    map.get(c.key).items.push(c)
  }
  const bundles=[...map.values()]
  for(const b of bundles) {
    b.items.sort((a,x)=>compareCourses(a,x,ui.sort,s))
    b.maxLeft=Math.max(...b.items.map(seatLeft))
    b.maxSelected=Math.max(...b.items.map(x=>+x.selected||0))
    b.minTime=Math.min(...b.items.map(timeScore))
    b.starred=b.items.some(x=>starred(x,s.stars))
    b.fixedItem=b.items.find(x=>s.fixed.includes(x.id))
    b.planGroup=plan.groups.find(g=>b.items.some(x=>x.id===g[0]))
  }

  bundles.sort((a,b)=>{
    switch(ui.sort) {
      case 'name': return a.name.localeCompare(b.name,'zh-CN')
      case 'left': return b.maxLeft-a.maxLeft || a.name.localeCompare(b.name,'zh-CN')
      case 'credit': return b.credits-a.credits || a.name.localeCompare(b.name,'zh-CN')
      case 'time': return a.minTime-b.minTime || a.name.localeCompare(b.name,'zh-CN')
      case 'hot': return b.maxSelected-a.maxSelected || a.name.localeCompare(b.name,'zh-CN')
      default:
        return Number(b.starred)-Number(a.starred) ||
          a.name.localeCompare(b.name,'zh-CN')
    }
  })

  let rows=''
  if(!result.length) {
    rows=`<p class="empty">${ui.tab===4?'暂无已选课（可点上方云端同步拉取官方课表）':'没有符合条件的课程'}</p>`
  } else if(!ui.grouped) {
    const flat=[...result].sort((a,b)=>compareCourses(a,b,ui.sort,s))
    rows=flat.map(c=>renderClassRow(c,{s,list,plan},false)).join('')
  } else {
    rows=bundles.map(b=>{
      const open=isBundleOpen(b.key,bundles.length,ui)
      const activeClass=b.fixedItem?'已选':b.planGroup?`P1 · ${b.items.find(x=>x.id===b.planGroup[0])?.teacher||''}`:''
      const badge=b.fixedItem?chip('已选',0):b.planGroup?chip(`已排 ${b.planGroup.length}班`,0):''
      return `<section class="bundle ${open?'open':''}" data-bundle="${e(b.key)}">
        <button class="bundleHead" data-act="toggleBundle" data-id="${e(b.key)}" aria-expanded="${open}">
          <span class="bundleBar tone${b.tone}"></span>
          <div class="grow">
            <strong>${b.starred?'★ ':''}${e(b.name)}</strong>
            <small>${b.credits}学分 · ${b.items.length} 个班 · ${e(b.nature)} · ${e(b.batch)}${activeClass?' · '+e(activeClass):''}</small>
          </div>
          ${badge}
          <span class="chev">${icon('chevron-down')}</span>
        </button>
        <div class="bundleBody"><div class="bundleInner">
          ${b.items.map(c=>renderClassRow(c,{s,list,plan},true)).join('')}
        </div></div>
      </section>`
    }).join('')
  }
  return {count:result.length,courseCount:bundles.length,rows}
}

export function queue({plan,by,s,ui,list}) {
  const groups=plan.groups.map((g,i)=>({ids:g.filter(id=>by[id]),index:i})).filter(g=>g.ids.length)
  return [['priority','优先抢','zap'],['later','随后选','clock']].map(([mode,title,symbol])=>{
    const section=groups.filter(g=>plan.later.includes(by[g.ids[0]].key)===(mode==='later'))
    const rows=section.map(({ids:validIds,index:i},position)=>{
      const c=by[validIds[0]],open=ui.expanded.has(c.key)
      const isAlreadyFixed=s.fixed.some(fid=>by[fid]?.key===c.key)
      const ranks=validIds.map((id,j)=>{
        const item=by[id], warning=!isAlreadyFixed&&list.some(x=>x.key!==item.key&&conflict(x,item))
        return `<div class="row rank" draggable="true" data-rank="${j}" data-hover="${id}">
          ${btn('preview',`P${j+1} · ${e(item.teacher)} ${warning?'冲突':''}`,id,warning?'bad':'',item.time_place)}
          ${item.batch_type==='01'?select('wish:'+id,[1,2,3].map(n=>[n,n+'志愿']),s.wishes[id]||1):''}
          <div class="grow"></div>${tool('remove','x','移出队列',id)}</div>`
      }).join('')
      return `<section class="group ${open?'open':''}" draggable="true" data-group="${i}" data-key="${e(c.key)}">
        <div class="groupBar">
          ${btn('expand',`${icon('grip-vertical')}<b class="number">${String(position+1).padStart(2,'0')}</b>
            <div class="grow"><strong>${e(c.name)} ${isAlreadyFixed?'<span class="chip tone0">已选跳过</span>':''}</strong><small>${validIds.map((id,j)=>`P${j+1} ${e(by[id].teacher)}`).join(' / ')}</small></div><span class="chev">${icon('chevron-down')}</span>`,c.key,'groupName')}
          <div class="orderBtns">
            ${position>0?tool('moveUp','chevron-up','组内上移',`${i}:${section[position-1].index}`):''}
            ${position<section.length-1?tool('moveDown','chevron-down','组内下移',`${i}:${section[position+1].index}`):''}
          </div>
          ${tool('removeCourse','trash-2','移出本地方案',validIds[0])}
        </div>
        <div class="groupTiming">${select('start:'+c.key,timingOptions,plan.later.includes(c.key)?'later':'priority')}</div>
        <div class="rankWrap"><div class="rankInner">${ranks}</div></div></section>`
    }).join('')
    return `<section class="queueSection" data-queue-section="${mode}" aria-labelledby="queue-${mode}">
      <div class="queueSectionHead"><h3 id="queue-${mode}">${icon(symbol)}${title}</h3><span class="queueCount">${section.length} 门</span></div>
      <div class="queueSectionBody">${rows||'<p class="queueEmpty">暂无课程</p>'}</div>
    </section>`
  }).join('')
}

export function planner(ctx) {
  const {s,plan,ui,list,by}=ctx, summary=stats(list),problems=issues(list)
  const backups=plan.groups.flatMap(g=>g.slice(1)).map(id=>by[id]).filter(Boolean)
  const bad=backups.filter(c=>issues([...list.filter(x=>x.key!==c.key),c]).length)
  const lib=library(ctx)
  return `<div class="planner pageEnter">
    <aside class="catalog stack">
      <div class="row"><h2>课程库 <small id="count">(${lib.courseCount} 门 · ${lib.count} 班)</small></h2><div class="grow"></div>
      ${btn('openCloudScan',icon('cloud-download')+'云端抓课','','tiny tone0','云端抓取最新课程 / 搜全校课')}${tool('reload','refresh-cw','刷新本地目录')}${tool('importCatalog','folder-input','合并课程目录')}</div>
      <div class="tabs">${categories.map((x,i)=>btn('tab',x,i,i===ui.tab?'active':'')).join('')}</div>
      <div class="search">${icon('search')}<input type="search" id="query" placeholder="搜索课程 / 教师 / 课号 / 教室" value="${e(ui.q)}"></div>
      <div class="natureFilter" role="group" aria-label="课程性质筛选">
        ${[['all','全部'],['必修','必修'],['选修','选修'],['其他','其他']].map(([value,label])=>
          btn('natureFilter',label,value,ui.nature===value?'active':'')).join('')}
      </div>
      <div class="row filters">${check('safe','隐藏冲突',ui.safe)}${check('open','仅看未满',ui.open)}
      ${btn('starOnly',icon('star'),'','tool '+(ui.star?'active':''),'只看星标')}</div>
      <div class="row sortBar">
        ${select('sort',sortOptions,ui.sort)}
        ${btn('toggleGroup',icon(ui.grouped?'layers':'list')+(ui.grouped?'按课整合':'平铺列表'),'','tiny '+(ui.grouped?'tone0':'tone5'),'切换按课程聚合/平铺显示')}
        ${ui.grouped?tool('toggleExpandAll',ui.expandAll===false?'chevrons-down-up':'chevrons-up-down','全部展开 / 折叠'):''}
      </div>
      <label class="addDestination">${icon('list-plus')}<span>添加到</span>${select('addTo',timingOptions,ui.addTo||'priority')}</label>
      ${ui.cell?btn('clearCell',`周${days[+ui.cell.split('-')[0]]} 第${ui.cell.split('-')[1]}节 ×`,'','tone0'):''}
      <div class="scroll grow" id="library">${lib.rows}</div>
    </aside>
    <section class="center stack">
      <div class="row"><h2>周课表</h2>${select('active',s.plans.map((p,i)=>[i,p.name]),s.active)}
        ${tool('plans','ellipsis','管理方案')}
        <details class="exportMenu"><summary class="tiny tone5" title="导出当前课表方案">${icon('download')}导出</summary>
          <section>${btn('png','导出高清 PNG')}${btn('ics','导出手机日历 .ics')}${btn('json','导出方案 JSON')}</section>
        </details>
        <div class="grow"></div>
        <div class="legend">${['方案内','通选','全校','推荐','体育'].map((x,i)=>`<span><i class="tone${i}"></i>${x}</span>`).join('')}</div></div>
      <small class="gridSubHint">提示：点击课表空白节次可反查该时段无冲突课程 · 悬停左侧列表可实时预览排课位置</small>
      <div id="hint" aria-live="polite"></div><div id="grid" class="grow"></div>
    </section>
    <aside class="queue stack"><div class="row"><h2>抢课队列 (${plan.groups.length} 项)</h2><div class="grow"></div>${tool('review','list-checks','查看冲突明细')}</div>
      <div class="scroll grow" id="queueList">${queue(ctx)}</div></aside>
    <footer><div class="row">${btn('review',`${icon('calendar-check')} 早八 ${summary.early} 天 · 空闲 ${summary.half} 半天 · ${problems.length?`${problems.length} 项冲突待核`:bad.length?`备选 ${bad.length} 项待核`:'零冲突 ✓'}`,'',problems.length||bad.length?'bad':'tone0','点击查看冲突与备选链明细')}</div>
      ${btn('smart',icon('sparkles')+'智能排课','','primary fab')}
      ${btn('command',icon('radio')+'进入抢课指挥室','','primary')}
    </footer></div>`
}

export function smart({s,all,by},o) {
  const available=[...new Map(all.map(c=>[c.key,c.name]))].filter(([k])=>!o.required.includes(k)&&!s.fixed.some(id=>by[id]?.key===k))
  return `<div class="smart"><section class="stack scroll">
    <h3>${icon('graduation-cap')}必选课与避雷</h3>
    <div class="flow choices">${o.required.map(k=>{
      const name=all.find(c=>c.key===k)?.name||k
      return btn('unrequire',e(name.length>10?name.slice(0,9)+'…':name)+' ×',k,'tone0',name)
    }).join('')}
    ${select('require',[['','＋ 添加必选课'],...available],'')}</div>
    <div class="flow">${check('sport','体育 1 门',o.sport)}${check('general','通选 1 门',o.general)}${check('onlyOpen','仅排当前未满班',Boolean(o.onlyOpen))}</div>
    <small>已屏蔽 ${s.banned.length} 位教师 · 星标 ${s.stars.length} 项 · 已锁定 ${s.fixed.length} 门</small>
    <hr><h3>${icon('sliders-horizontal')}软偏好权重</h3>
    ${['少早八','少晚课','整天 / 半天空闲','减少连堂','优先星标'].map((x,i)=>`<label class="slider">${x}<input type="range" data-weight="${i}" value="${o.weights[i]}"><b>${o.weights[i]}%</b></label>`).join('')}
    <hr><h3>${icon('lock-keyhole')}禁排时段锁</h3>
    <div class="locks"><i></i>${seq(5).map(d=>`<span>周${days[d]}</span>`).join('')}
    ${['上午','下午','晚上'].map((x,i)=>`<span>${x}</span>`+seq(5).map(d=>btn('lock',o.locks&1<<(3*d+i)?'×':'',3*d+i,o.locks&1<<(3*d+i)?'bad':'tone5',`周${days[d]}${x}`)).join('')).join('')}</div>
    ${check('backups','自动生成 P2 / P3 无冲突备选链',o.backups)}
    </section><div class="stack scroll" id="results"></div></div>`
}
export function results(r) {
  return `<h3 class="banner tone3">${icon('chart-column')}已检查 ${r.attempts.toLocaleString()} 个分支 · ${r.ms} ms · ${r.limited?'搜索达到上限':'可行组合 '+r.complete} · 精选 ${r.top.length} 套</h3>`+
    (r.top.map((t,i)=>`<section class="result ${i===0?'best':''}">
      <div class="flow"><h2>方案 #${i+1} · 综合 <em>${t.score}</em> 分</h2>
      ${chip(t.early+' 早八')}${chip(t.free[0]?t.free[0]+'全空':t.half+' 半天空闲',1)}${chip(sum(t.list)+' 学分',2)}
      ${chip(t.groups.reduce((n,g)=>n+g.length-1,0)+' 个备选',3)}</div>
      <div class="row">${miniature(t.list)}<div class="stack grow">
      <small>${e(t.list.map(c=>`${c.name}(${c.teacher})`).join(' · '))}</small>
      <div class="flow">${btn('previewSmart','预览',i,'tone0')}${btn('applySmart','套用方案',i,'primary')}</div></div></div>
      </section>`).join('')||'<p class="empty">没有满足条件的方案。请检查必选课、22 学分上限和禁排时段。</p>')
}

export function diagList(diag) {
  if(!diag?.checks?.length) return ''
  return `<div class="diagGrid">${diag.checks.map(c=>{
    const tone=c.status==='ok'?0:c.status==='warn'?1:4
    const mark=c.status==='ok'?'✓':c.status==='warn'?'!':'✕'
    return `<div class="diagItem tone${tone}">
      <div class="row"><strong>${mark} ${e(c.name)}</strong><div class="grow"></div>${c.latency_ms!=null?`<small>${c.latency_ms} ms</small>`:''}</div>
      <div>${e(c.summary)}</div>
      <small>${e(c.detail)}</small>
    </div>`
  }).join('')}</div>`
}

export function command({s,by,plan,list,run,online,offset,batch,targetBatch,auth,diag,remoteRunNodes,stopPending,stopSummary}) {
  const rows=run.groups??plan.groups, problems=issues(list), a=auth||{}
  const effBatch=targetBatch||batch||{}
  const beginStr=effBatch.begin_time||''
  const clockLabel=a.clock_synced
    ? `服务器偏差 ${(a.server_offset_ms/1000).toFixed(3)}s · RTT ${a.rtt_ms??'-'}ms`
    : '未对时 · 点击「校准时间」对齐教务服务器时钟'
  const modeTag=run.active?chip('实操运行中 · LIVE',4):chip('实操待命',0)
  const engChip=`全量并发 · 每课 ${s.requestIntervalMs}ms · 超时 ${s.timeoutSec}s`
  const remoteNodes=Object.values(remoteRunNodes||{})
  const remoteFailures=remoteNodes.filter(node=>['error','offline','timeout'].includes(node.status)).length
  const remoteSummary=stopPending
    ? chip('停止中 · 等待所有节点确认',1)
    : stopSummary
      ? chip(remoteFailures?`部分节点未确认 · ${remoteFailures} 台`: '本机和远端均已结束',remoteFailures?4:0)
      : chip('远端状态',2)
  const remotePanel=remoteNodes.length?`<section class="panel stack remoteStatusPanel">
    <div class="row"><h2>远端服务器状态</h2><div class="grow"></div>${remoteSummary}</div>
    <div class="remoteStatusGrid">${remoteNodes.map(node=>{
      const label=remoteStatusText[node.status]||node.status||'未知'
      const canRetry=(stopPending||stopSummary)&&['error','offline','timeout'].includes(node.status)
      return `<div class="remoteStatusItem tone${remoteStatusTone(node.status)}">
        <div class="row"><strong>${e(node.name||node.id)}</strong><div class="grow"></div>${chip(label,remoteStatusTone(node.status))}</div>
        <small>${e(node.message||'')}</small>
        ${canRetry?btn('retryStop','重试停止',node.id,'tiny bad'):''}
      </div>`
    }).join('')}</div>
  </section>`:''
  return `<div class="page commandPage stack pageEnter"><section class="panel stack countdown">
    <div class="row">
      <h3>${beginStr?`距 ${e(beginStr)} 开抢`:'暂无预设开抢时间'} · ${a.clock_synced?'已对齐教务服务器时间':'本机时间（未对时）'}</h3>
      ${modeTag}
      <div class="grow"></div>
      ${btn('syncTime',icon('clock')+'校准时间','','tone3','校准教务服务器时钟偏差')}
      ${btn('runDiag',icon('activity')+'网络全面自检','','tone2')}
      ${btn('refreshCdp',icon('key-round')+'自动抓 Token','','tone0')}
    </div>
    <div class="row"><strong id="countdown"></strong><div class="grow"></div>
      ${split(
        run.active?'stop':'liveArm',
        run.active?(icon('square')+'停止当前任务'):(icon('rocket')+'实操倒计时待命'),
        btn('liveNow','⚡ 立即实操开抢','','bad')+
        btn('liveGeneral','实操仅提交通选预选')+
        btn('stop','停止任务')
      )}
    </div>
    ${remotePanel}
    <div class="flow">
      ${chip(a.connected?`${a.source.toUpperCase()} 认证存活 · ${a.student_name}`:'未认证 · 请先抓Token/导cURL',a.connected?0:4)}
      ${chip(clockLabel,a.clock_synced?0:1)}
      ${btn('nav',icon('sliders-horizontal')+engChip,'3','tiny tone2','提交设置')}
      ${run.overloadCount?chip(`5xx/超时重打 ${run.overloadCount} 次`,1):''}
      ${run.rateLimitCount?chip(`429 限流 ${run.rateLimitCount} 次`,4):''}
      ${chip(`${problems.length} 项待核 · ${sum(list)}/22 学分`,problems.length?4:0)}
      ${chip('安全护栏：严禁自动退课',2)}
    </div>
    ${diag?.checks?`<div class="diagBar row">${chip(`最近自检 ${e(diag.checked_at)} · ${diag.all_ok?'6/6 全部绿灯 ✓':'存在待处理项'}`,diag.all_ok?0:1)}<div class="grow"></div>${btn('showDiag','查看 6 项明细','','tiny tone2')}</div>`:''}
  </section>
    <div class="cols grow"><section class="panel scroll"><h2>实时队列执行监控 ${chip(run.live?'独立提交 · 官方核验':'实操队列',run.live?0:2)}</h2>
    <table><thead><tr><th>#</th><th>课程 / 老师</th><th>教学班</th><th>类型</th><th>状态</th><th>尝试</th><th>耗时</th></tr></thead>
    <tbody>${rows.map((g,i)=>{
      const step=run.steps[g[0]],c=by[step?.cid||g[0]]
      if(!c)return ''
      const isSkipped=!step && s.fixed.some(fid=>by[fid]?.key===c.key)
      const stText=step?`P${step.rank} ${step.phase}`:(isSkipped?'已选跳过':'排队待命')
      const stTone=!step?(isSkipped?0:2):(step.phase?.includes('成功'))?0:(step.phase?.includes('未中')||step.phase?.includes('满员')||step.phase?.includes('失败')||step.phase?.includes('未开放')||step.phase?.includes('未落袋')||step.phase?.includes('429'))?4:(step.phase?.includes('已入队'))?2:1
      return `<tr><td>${i+1}</td><td>${e(c.name)}<small>${e(c.teacher)}${c.batch_type==='01'?` · 志愿 ${s.wishes[c.id]||1}`:''}</small></td>
      <td>${c.id}</td><td>${e(c.teaching_class_type)}</td><td title="${e(step?.detail||'')}">${chip(stText,stTone)}</td><td>${step?.attempts||step?.rank||0}</td><td>${step?.ms!=null?step.ms+'ms':'-'}</td></tr>`
    }).join('')}</tbody></table></section>
    <div class="stack"><section class="panel stack logPanel"><div class="row"><h2>实时通信日志</h2><div class="grow"></div>${btn('copyLog','复制','','tiny tone5')}${btn('clearLog','清空','','tiny tone5')}</div><div class="log grow scroll">${run.log.map(l=>`<div>${e(l)}</div>`).join('')||'点击「网络全面自检」查看连接状态，或选择「实操倒计时待命」'}</div></section>
    <section class="panel stack verify"><h2>官方课表终验 (courseResult.do)</h2><h3>已核验落袋 ${s.fixed.length} 门</h3>
    <div class="flow">${s.fixed.map(id=>chip(e(by[id]?.name||id))).join('')||'<small>尚未同步官方已选</small>'}</div>
    <div class="flow">${btn('syncSelected',icon('cloud-download')+'云端拉取官方已选','','primary')}${btn('miss','未中课程转捡漏','','outline')}</div></section></div>
    </div></div>`
}

export function radar({s,by,watch,auth,run}) {
  const a=auth||{}
  const liveLabel=a.connected?'云端余量雷达 (capacity.do)':'本地目录雷达（认证后自动切云端 capacity.do）'
  const lastStep=run?.active&&run?.live?Object.values(run.steps||{})[0]:null
  return `<div class="page stack pageEnter"><section class="panel stack">
    <div class="flow"><h3><i class="status ${a.connected?'':'warn'}"></i>${liveLabel} · ${watch.on?'巡航中':'已暂停'}</h3>
    <span>探测 ${watch.count} 次</span><div class="grow"></div>
    ${select('interval',[4,8,15,30].map(v=>[v,v+'s ± 1.5s']),s.interval)}
    ${check('notify','桌面通知',s.notify)}${check('sound','提示音',s.sound)}
    ${check('autoSnatch','发现余量自动实操秒抢',Boolean(s.autoSnatch))}
    ${btn('probeRadar',icon('refresh-cw')+'立即探测','','tone0')}
    ${btn('watch',icon(watch.on?'pause':'play')+(watch.on?'暂停巡航':'开始巡航'),'','primary')}
    ${btn('addWatch',icon('plus')+'添加蹲守课','','tone5')}</div>
    ${run?.active&&run?.live?`<div class="diagBar row">${chip(`实时秒抢进行中 · ${lastStep?`${by[lastStep.cid]?.name||lastStep.cid} · ${lastStep.phase}`:'正在提交 volunteer.do'}`,4)}<div class="grow"></div>${btn('command','去指挥室看日志','','tiny tone2')}${btn('stop','停止秒抢','','tiny bad')}</div>`:''}
    </section>
    <div class="cols grow"><section class="panel stack"><h2>蹲守目标列表 (${s.radar.length} 门)</h2>
    <small>最近探测 ${e(watch.updated)} · ${a.connected?'直连教务 capacity.do，不占用提交锁':'当前未认证，仅对比本地快照'}</small>
    <div class="scroll grow">${s.radar.filter(id=>by[id]).map(id=>{
      const c=by[id],left=Math.max(0,(+c.capacity||0)-(+c.selected||0))
      const other=s.fixed.find(x=>by[x]?.key===c.key)
      return `<div class="target row">${btn('detail',icon(c.type==='体育'?'medal':'book-open'),id,'stamp tone'+c.tone,'课程详情')}
      <div class="grow"><strong>${e(c.name)} · ${e(c.teacher)}</strong><small>${e(c.short)} · cid=${c.id}</small></div>
      <label>${e(c.selected)} / ${e(c.capacity)}<progress value="${+c.selected}" max="${+c.capacity||1}"></progress></label>
      ${other?chip(other===id?'已选本班':'已选其他班 · 需手动退课',1):chip(left?'余量 '+left:'已满',left?0:4)}
      ${!other&&left&&a.connected?btn('snatchOne','秒抢',id,'tiny primary'):''}
      ${tool('radar','x','移出雷达',id)}</div>`
    }).join('')||'<p class="empty">尚未添加蹲守课程</p>'}</div></section>
    <section class="panel timeline scroll"><div class="row"><h2>余量波动与命中记录</h2><div class="grow"></div>${btn('copyHistory','复制','','tiny tone5')}${btn('clearHistory','清空','','tiny tone5')}</div>
    ${s.history.map((l,i)=>`<div><small>${e(l.time)}</small><p class="tone${i%4}">${e(l.text)}</p></div>`).join('')||'<p>暂无余量变化记录</p>'}</section>
    </div></div>`
}

export function settings({s,data,offset,all,auth,loginCredential,remoteConfig}) {
  const a=auth||{}
  const labels=['浏览器与 CDP 自动认证','抢课设置','会话与已选课程','课表与外观','多服务器抢课']
  const icons=['panel-top','zap','shield-check','palette','server']
  const head=i=>`<h2><span class="stamp tone${i}">${icon(icons[i])}</span>${labels[i]}</h2>`
  const segments=(key,text)=>`<div class="tabs">${text.map((v,i)=>btn('set',v,key+':'+i,s[key]===i?'selected':'')).join('')}</div>`
  const authSummary=a.connected
    ? `${a.source.toUpperCase()} 已连接 · ${a.student_name} (${a.token_preview})`
    : (a.cdp_open?'调试浏览器已开，待扫码登录':'未认证 · 请唤起浏览器或导入 cURL')
  return `<div class="page settings pageEnter">
    <div class="settingsList">
    <section class="settingsSection stack">${head(0)}
      ${check('useSavedLoginCredentials','使用工作台保存的账号密码',s.useSavedLoginCredentials===true)}
      <small>${s.useSavedLoginCredentials
        ? '已开启时，启动登录接力会在账号密码为空时填入 Windows 凭据管理器中的内容。'
        : '关闭时保留浏览器自动填充和现有 #un/#pd 登录识别。'}</small>
      ${s.useSavedLoginCredentials?`<label>教务账号<input id="loginUsername" type="text" autocomplete="username" value="${e(loginCredential?.username||'')}" placeholder="输入学号或统一认证账号"></label>
      <label>教务密码<input id="loginPassword" type="password" autocomplete="new-password" value="" placeholder="输入密码以保存或更新"></label>
      <div class="flow">${btn('saveLoginCredentials','保存账号密码','','primary')}${loginCredential?.configured?btn('clearLoginCredentials','删除已保存账号','','tone4'):''}</div>`:''}
      <label>认证状态 ${chip(authSummary,a.connected?0:a.cdp_open?1:4)}</label>
      <label>CDP 调试端口<input type="number" data-bind="cdpPort" min="1024" max="65535" value="${+(s.cdpPort||9222)}"></label>
      <label title="用于以独立桌面窗口启动本工作台的 Chromium 浏览器">工作台桌面窗口浏览器 ${select('browser',data.browsers.map(x=>[x,x]),s.browser)}</label>
      <small>本地目录 ${all.length} 个教学班 · 最近扫描 ${e(data.updated)} · ${e(data.campus)}</small>
      <div class="flow">
        ${btn('launchCdp',icon('globe')+'唤起调试浏览器','','primary')}
        ${btn('refreshCdp',icon('key-round')+'自动抓 Token','','tone0')}
        ${btn('openCurl',icon('terminal')+'粘贴 / 刷新 cURL','','tone2')}
      </div>
    </section>
    <section class="settingsSection stack">${head(1)}
      <label>教务服务器偏差 ${chip(a.clock_synced?`${(a.server_offset_ms/1000).toFixed(3)}s (RTT ${a.rtt_ms??'-'}ms)`:`未对时`,a.clock_synced?0:1)}${btn('syncTime','校准时间','','tone3')}</label>
      <div class="timingGrid">
        <label title="每门课启动新请求的间隔，之前的请求可以仍在等待响应">每课发包间隔（ms）<input type="number" required min="10" step="10" data-bind="requestIntervalMs" value="${s.requestIntervalMs}"></label>
        <label title="单个提交请求的完整等待时间，包含等待连接和接收响应">请求超时（秒）<input type="number" required step="0.1" min="0.1" data-bind="timeoutSec" value="${s.timeoutSec}"></label>
        <label class="laterStart" title="优先课全部确认成功或用尽备选后，视为处理完">随后课启动 ${select('laterStartMode',laterStartOptions,s.laterStartMode)}</label>
        ${s.laterStartMode==='priority_or_delay'?`<label title="从该课可开抢时开始计时，优先课提前处理完也会立即启动">最多等待（秒）<input type="number" required step="0.1" min="0" data-bind="laterDelaySec" value="${s.laterDelaySec}"></label>`:''}
      </div>
    </section>
    <section class="settingsSection stack">${head(2)}
      ${check('protect','严禁脚本自动退课（强制保护，绝不调用退课接口）',true,true)}
      ${check('sessionGuard','全程自动保活 & 掉线无法恢复时自动置顶弹出浏览器',s.sessionGuard!==false)}
      <label>登录成功后调试浏览器 ${select('afterLoginBrowser',[['minimize','自动最小化到任务栏（推荐，保留CDP续签）'],['keep','保持打开不隐藏'],['close','自动关闭（仅靠HTTP保活）']],s.afterLoginBrowser||'minimize')}</label>
      <h3>已屏蔽教师</h3><div class="flow">${s.banned.map(t=>btn('unban',e(t)+' ×',t,'tone4')).join('')||'暂无'}</div>
      <div class="flow">${btn('syncSelected','云端同步官方已选','','tone0')}</div>
    </section>
    <section class="settingsSection stack">${head(4)}
      ${check('remoteEnabled','在其它服务器上同步抢课',remoteConfig?.enabled===true)}
      <small>开启后，认证刷新会自动同步 Cookie 和 Token。启动或停止抢课时会通过 SSH 控制下方已启用的服务器。SSH 密码保存在 Windows 凭据管理器。</small>
      ${(remoteConfig?.servers||[]).map((node,i)=>`<div class="settingsSection stack remoteNode" data-remote-index="${i}">
        <div class="row"><strong>${e(node.name||`服务器 ${i+1}`)}</strong><div class="grow"></div>${btn('remoteRemove','删除',String(i),'tiny bad')}</div>
        <label>启用此服务器<input type="checkbox" data-remote-field="enabled" data-remote-index="${i}" ${node.enabled?'checked':''}></label>
        <label>名称<input data-remote-field="name" data-remote-index="${i}" value="${e(node.name||'')}"></label>
        <label>IP 或主机名<input data-remote-field="host" data-remote-index="${i}" value="${e(node.host||'')}" placeholder="198.51.100.10"></label>
        <div class="timingGrid">
          <label>用户名<input data-remote-field="user" data-remote-index="${i}" value="${e(node.user||'codex')}"></label>
          <label>SSH 端口<input type="number" min="1" max="65535" data-remote-field="port" data-remote-index="${i}" value="${+(node.port||22)}"></label>
        </div>
        <label>认证方式<select data-remote-field="auth_type" data-remote-index="${i}">
          <option value="key" ${node.auth_type!=='password'?'selected':''}>私钥文件</option>
          <option value="password" ${node.auth_type==='password'?'selected':''}>SSH 密码</option>
        </select></label>
        ${node.auth_type==='password'?`<label>SSH 密码<input type="password" autocomplete="new-password" data-remote-secret="${i}" placeholder="${node.secret_configured?'密码已保存，留空则保持不变':'输入 SSH 密码'}"></label>`
          :`<label>本机私钥路径<input data-remote-field="key_path" data-remote-index="${i}" value="${e(node.key_path||'')}" placeholder="C:\\Users\\YourName\\.ssh\\id_ed25519"></label>`}
        <div class="flow">${btn('remoteTest','测试 SSH',String(i),'tiny tone2')}</div>
      </div>`).join('')}
      <div class="flow">${btn('remoteAdd','添加服务器','','tone2')}${btn('remoteSave','保存服务器设置','','primary')}</div>
    </section>
    <section class="settingsSection stack">${head(3)}
      <div class="row">
        <label class="grow">第一周周一<input type="date" data-bind="monday" value="${e(s.monday)}"></label>
        ${btn('periods',s.periods?'自定义节次 · 编辑':'核对节次时间','','tone2')}
      </div>
      <div class="row">主题种子<div class="grow"></div>${['鼠尾草绿','雾霾蓝靛','暖陶土','暮色薰衣草'].map((v,i)=>btn('set',s.seed===i?'✓':'','seed:'+i,'swatch seed'+i,v)).join('')}</div>
      <div class="row">主题模式 ${segments('theme',['浅色','深色','跟随系统'])}</div>
      <div class="row">界面密度 ${segments('density',['桌面紧凑','标准舒适'])}</div>
      <div class="flow">${btn('json','导出 JSON','','tone0')}${btn('importPlan','导入方案','','tone2')}${btn('png','高清 PNG','','tone1')}${btn('ics','手机日历 .ics','','tone3')}</div>
    </section></div></div>`
}
