export const days = '一二三四五六日'
export const defaults = ['08:00-08:45','08:55-09:40','10:00-10:45','10:55-11:40',
  '11:50-12:35','14:00-14:45','14:55-15:40','16:00-16:45','16:55-17:40',
  '19:00-19:45','19:55-20:40','20:50-21:35']
export const periods = [...defaults]
export function setPeriods(values) {
  if (values.length!==12 || values.some((v,i)=>{
    if (!/^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$/.test(v)) return true
    const [a,b]=v.split('-')
    return b<=a || (i>0 && values[i-1].split('-')[1]>a)
  })) throw Error('节次起止时间应递增，且不能重叠')
  periods.splice(0,12,...values)
}
export const band = p => p <= 5 ? 0 : p <= 9 ? 1 : 2
export const sum = list => list.reduce((n,c) => n + c.credits, 0)
export const unique = a => [...new Set(a)]
export const seq = n => Array.from({length:n},(_,i)=>i)
export const escape = v => String(v ?? '').replace(/[&<>"']/g, x =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x]))

export function parseTime(text='') {
  const slots = []
  const pattern = /((?:\d+(?:-\d+)?[,、])*\d+(?:-\d+)?)周(?:[（(]?([单双])周?[)）]?)?\s*(?:星期|周)([一二三四五六日天])\s*第?(\d+)节?(?:-第?(\d+))?节\s*([^,;，；\n]*)/g
  for (const [,range,parity,day,first,last,room] of text.replace(/[~至–—]/g,'-').matchAll(pattern)) {
    const weeks = []
    for (const part of range.split(/[,、]/)) {
      const [a,b=a] = part.split('-').map(Number)
      if (a<1 || b>53 || a>b) continue
      for (let w=a;w<=b;w++) if (!parity || w%2===Number(parity==='单')) weeks.push(w)
    }
    const start=+first, end=+(last||first)
    if (weeks.length && start>0 && end>=start && end<=12)
      slots.push({weeks:unique(weeks), range:range+'周'+(parity||''), day:day==='天'?6:days.indexOf(day), start,end,room:room.trim()})
  }
  return slots
}

export function prepare(raw) {
  const slots=parseTime(raw.time_place || '')
  let mask=0n, locks=0, weekly=Array(7).fill(0)
  // 84 bits per teaching week. The smaller daily masks are for preferences only.
  for (const s of slots) {
    const bits=((1<<(s.end-s.start+1))-1)<<(s.start-1)
    weekly[s.day]|=bits
    for (let p=s.start;p<=s.end;p++) locks|=1<<(s.day*3+band(p))
    for (const w of s.weeks) mask |= BigInt(bits)<<BigInt((w-1)*84+s.day*12)
  }
  const examText=raw.exam_time || raw.examTime || ''
  const exams=[...examText.matchAll(/(\d{4}-\d\d-\d\d)\s+(\d+):(\d\d)\s*[-~至]\s*(\d+):(\d\d)/g)]
    .map(([,date,a,b,c,d])=>({date,from:a*60+(+b),to:c*60+(+d)}))
  const name=raw.course_name, sport=raw.teaching_class_type==='TYKC'||/^体育[ⅠⅡⅢⅣIV一二三四1234（(]/.test(name)
  const type=sport?'体育':raw.batch_type==='01'||raw.teaching_class_type==='XGXK'?'通选':
    raw.teaching_class_type==='QXKC'?'全校':'方案内'
  const short=slots.map(s=>`周${days[s.day]}${s.start}-${s.end}`).join('、')
  const unknown=!slots.length || slots.length!==(raw.time_place?.match(/(?:星期|周)[一二三四五六日天]/g)||[]).length ||
    (!!examText && !exams.length && !/无考试|不考试/.test(examText))
  return {...raw,id:String(raw.class_id),key:raw.course_number||name,name,credits:+raw.credit||0,
    type,slots,short,unknown,mask,weekly,locks,exams,examText,
    tone:sport?4:type==='通选'?1:type==='全校'?2:raw.teaching_class_type==='TJKC'?3:0}
}
export function conflict(a,b) {
  if (a.key===b.key) return '同课'
  if (a.mask & b.mask) return '撞课'
  if (a.exams.some(x=>b.exams.some(y=>x.date===y.date && x.from<y.to && y.from<x.to))) return '撞考'
  return ''
}
export function issues(list) {
  const problems=[]
  if(sum(list)>22) problems.push('超过 22 学分')
  list.forEach((a,i)=>{
    if(a.unknown) problems.push(a.name+' 时间待核')
    for(const b of list.slice(i+1)) {
      const reason=conflict(a,b)
      if(reason) problems.push(`${a.name} × ${b.name} · ${reason}`)
    }
  })
  return problems
}
export function stats(list) {
  const week=seq(7).map(i=>list.reduce((v,c)=>v|c.weekly[i],0))
  const work=week.slice(0,5)
  const free=work.map((x,i)=>x?'':'周'+days[i]).filter(Boolean)
  // 按周次掩码精确判断单周内是否存在 4 节及以上连堂，避免不同周次课程合并误判
  let long=0
  for(let d=0;d<7;d++) {
    const union=week[d]
    if(!(union&(union>>1)&(union>>2)&(union>>3))) continue
    const perWeek=new Map()
    for(const c of list) {
      for(const sl of c.slots) {
        if(sl.day!==d) continue
        const bits=((1<<(sl.end-sl.start+1))-1)<<(sl.start-1)
        for(const w of sl.weeks) perWeek.set(w,(perWeek.get(w)||0)|bits)
      }
    }
    for(const m of perWeek.values()) {
      if(m&(m>>1)&(m>>2)&(m>>3)) { long++; break }
    }
  }
  return {early:week.filter(x=>x&1).length, late:week.filter(x=>x&3584).length, free,
    half:work.reduce((n,x)=>n+!(x&31)+!(x&480),0),
    long}
}
export const starred=(c,stars)=>stars.includes(c.key)||stars.includes(c.teacher)
export const blocked=(c,list)=>c.teacher.split(/[,，、/]/).some(t=>list.includes(t.trim())) || list.includes(c.teacher)

export function solve(courses, options) {
  const {required=[], fixed=[], sport=false, general=false, onlyOpen=false, locks=0, stars=[], banned=[],
    weights=[90,65,80,50,75], backups=true, limit=3, budget=180000}=options
  const t=performance.now(), top=[], chosen=[...fixed]
  let attempts=0, complete=0
  const pool=courses.filter(c=>!c.unknown && !(c.locks&locks) && !blocked(c,banned) &&
    (!onlyOpen || !(c.is_full || (+c.capacity>0 && +c.selected>=+c.capacity))) &&
    !fixed.some(f=>conflict(f,c))).sort((a,b)=>Number(starred(b,stars))-Number(starred(a,stars)))
  const slots=unique(required).filter(k=>!fixed.some(c=>c.key===k)).map(k=>pool.filter(c=>c.key===k))
  if (sport) slots.push(pool.filter(c=>c.type==='体育'&&!required.includes(c.key)))
  if (general) slots.push(pool.filter(c=>c.type==='通选'&&!required.includes(c.key)))
  slots.sort((a,b)=>a.length-b.length)
  function visit(depth,mask,credits) {
    if(depth===slots.length) {
      complete++
      const s=stats(chosen)
      // half 已包含整天空闲的上下午两半天，不再叠加减去 free.length 避免重复计分超 100
      const costs=[s.early,s.late,Math.max(0,10-s.half)/2,s.long,
        stars.length?chosen.filter(c=>!starred(c,stars)).length:0]
      const score=Math.min(100,100-costs.reduce((v,n,i)=>v+n*weights[i]/20,0))
      if(top.length===limit && score<=top.at(-1).score) return
      top.push({score,list:[...chosen],...s})
      top.sort((a,b)=>b.score-a.score)
      top.splice(limit)
      return
    }
    for(const c of slots[depth]) {
      if(attempts>=budget) return
      attempts++
      if((mask&c.mask) || credits+c.credits>22 || chosen.some(x=>conflict(c,x))) continue
      chosen.push(c)
      visit(depth+1,mask|c.mask,credits+c.credits)
      chosen.pop()
    }
  }
  if(slots.length && !issues(fixed).length && !fixed.some(c=>c.locks&locks)) visit(0,0n,sum(fixed))
  for(const result of top) {
    result.score=Math.min(100,Math.max(0,Math.round(result.score)))
    const occupied=[...result.list]
    result.groups=result.list.slice(fixed.length).map(c=>{
      const group=[c.id]
      if(backups) {
        // 优先不同老师，但不跳过同一老师的其他时段教学班
        const cands=pool.filter(alt=>
          alt.key===c.key && alt.id!==c.id && alt.credits===c.credits &&
          !occupied.some(o=>o.key!==c.key && conflict(o,alt))
        ).sort((a,b)=>Number(a.teacher===c.teacher)-Number(b.teacher===c.teacher))
        for(const alt of cands) {
          if(group.some(id=>{
            const x=pool.find(p=>p.id===id)
            return x && x.teacher===alt.teacher && x.mask===alt.mask
          })) continue
          occupied.push(alt)
          group.push(alt.id)
          if(group.length===3) break
        }
      }
      return group
    })
  }
  return {top,attempts,complete,limited:attempts>=budget,ms:Math.round(performance.now()-t)}
}
